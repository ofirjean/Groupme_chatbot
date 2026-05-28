"""
groupme_client.py
-----------------
Two responsibilities:

1. OAuth 2.0 flow against dev.groupme.com.
   GroupMe redirects with the access token either as a query string
   (?access_token=...) or as a URL fragment (#access_token=...).
   We spin up a tiny http.server on 127.0.0.1:8080 that:
      - on /callback (query): captures token immediately
      - on /callback (no query): serves an HTML page that reads
        window.location.hash and POSTs the token to /token
   The OAuth helper blocks on a threading.Event until either path returns.

2. Thin REST wrapper over https://api.groupme.com/v3 with:
      - get_groups()
      - get_members(group_id)
      - send_dm(user_id, text)
      - get_dm_replies(user_id, since_id)
   All requests append ?token=... and handle 429 with a 60 s back-off.
"""

from __future__ import annotations

import http.server
import json
import logging
import socket
import socketserver
import threading
import time
import urllib.parse
import uuid
import webbrowser
from typing import Any, Callable, Optional

import requests

import config

log = logging.getLogger(__name__)


# ===========================================================================
# OAuth flow
# ===========================================================================
_CALLBACK_HTML = """<!doctype html>
<html><head><title>GroupMe Auth</title>
<style>
 body {{ font-family: -apple-system, system-ui, sans-serif;
         padding: 40px; text-align: center; background: #f4f6f8; }}
 .card {{ background: white; border-radius: 12px; padding: 32px;
          max-width: 460px; margin: 60px auto; box-shadow: 0 4px 18px #0001; }}
 h1 {{ color: #1c8ad6; margin: 0 0 8px; }}
 p  {{ color: #333; }}
</style></head>
<body><div class="card">
  <h1>{heading}</h1>
  <p>{body}</p>
</div>
<script>
  // If GroupMe used a fragment (#access_token=...), forward it.
  (function () {{
    var hash = window.location.hash || "";
    if (hash.length > 1) {{
      var params = new URLSearchParams(hash.substring(1));
      var token = params.get("access_token");
      if (token) {{
        fetch("/token?access_token=" + encodeURIComponent(token))
          .then(function () {{
            document.querySelector("h1").innerText = "Connected!";
            document.querySelector("p").innerText =
              "You can close this tab and return to the app.";
          }});
      }}
    }}
  }})();
</script>
</body></html>
"""


class _OAuthHandler(http.server.BaseHTTPRequestHandler):
    # Will be replaced before serve_forever
    on_token: Optional[Callable[[str], None]] = None

    def log_message(self, format: str, *args: Any) -> None:  # silence noise
        return

    def _send_html(self, heading: str, body: str, status: int = 200) -> None:
        page = _CALLBACK_HTML.format(heading=heading, body=body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)

    def do_GET(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)

        if parsed.path == config.OAUTH_REDIRECT_PATH:
            token = (params.get("access_token") or [None])[0]
            if token:
                if self.on_token:
                    self.on_token(token)
                self._send_html(
                    "Connected!",
                    "You can close this tab and return to the app.",
                )
                return
            # No query token — serve fragment-extractor page.
            self._send_html(
                "Finishing sign-in…",
                "If this page does not redirect on its own, "
                "return to the app and try again.",
            )
            return

        if parsed.path == "/token":
            token = (params.get("access_token") or [None])[0]
            if token and self.on_token:
                self.on_token(token)
                self._send_html("Connected!", "You can close this tab.")
                return
            self._send_html("Missing token", "No access_token received.", 400)
            return

        self._send_html("Not found", "Unknown path.", 404)


class _ThreadingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def run_oauth_flow(client_id: str, timeout_s: int = 300) -> Optional[str]:
    """Open browser, run local callback server, return access token (or None).

    Blocks the calling thread for up to `timeout_s` seconds. The UI should
    call this from a worker thread so Tk does not freeze.
    """
    if not client_id:
        raise ValueError("GROUPME_CLIENT_ID is not configured.")

    captured: dict[str, str] = {}
    done = threading.Event()

    def _handle(token: str) -> None:
        if token and "token" not in captured:
            captured["token"] = token
            done.set()

    _OAuthHandler.on_token = _handle

    try:
        httpd = _ThreadingServer(
            (config.OAUTH_REDIRECT_HOST, config.OAUTH_REDIRECT_PORT),
            _OAuthHandler,
        )
    except OSError as e:
        raise RuntimeError(
            f"Could not bind to {config.OAUTH_REDIRECT_HOST}:"
            f"{config.OAUTH_REDIRECT_PORT}. Is another process using it? "
            f"({e})"
        ) from e

    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()

    auth_url = (
        f"{config.GROUPME_OAUTH_URL}?client_id="
        f"{urllib.parse.quote(client_id)}"
    )
    log.info("Opening browser for GroupMe OAuth: %s", auth_url)
    webbrowser.open(auth_url, new=2)

    try:
        done.wait(timeout=timeout_s)
    finally:
        # Give the browser a beat to fetch /token before shutting down.
        time.sleep(0.5)
        httpd.shutdown()
        httpd.server_close()
        _OAuthHandler.on_token = None

    return captured.get("token")


# ===========================================================================
# REST client
# ===========================================================================
class GroupMeError(Exception):
    pass


class GroupMeAuthError(GroupMeError):
    pass


class GroupMeClient:
    """Tiny synchronous wrapper around the GroupMe v3 API."""

    def __init__(self, access_token: Optional[str] = None,
                 timeout: int = 20) -> None:
        self.token = access_token or config.get_access_token()
        self.timeout = timeout
        self._session = requests.Session()

    # ---- low-level ----------------------------------------------------------
    def _url(self, path: str) -> str:
        return f"{config.GROUPME_API_BASE}{path}"

    def _request(
        self, method: str, path: str,
        params: Optional[dict] = None,
        json_body: Optional[dict] = None,
        max_retries: int = 3,
    ) -> dict:
        if not self.token:
            raise GroupMeAuthError("No GroupMe access token configured.")
        params = dict(params or {})
        params["token"] = self.token

        attempt = 0
        while True:
            attempt += 1
            try:
                resp = self._session.request(
                    method, self._url(path),
                    params=params,
                    json=json_body,
                    timeout=self.timeout,
                )
            except requests.RequestException as e:
                if attempt >= max_retries:
                    raise GroupMeError(f"Network error: {e}") from e
                time.sleep(2 ** attempt)
                continue

            if resp.status_code == 429:
                # Rate-limited: sleep 60 s and retry.
                log.warning("GroupMe 429 — backing off 60s")
                time.sleep(60)
                if attempt >= max_retries:
                    raise GroupMeError("Rate-limited (429) after retries.")
                continue

            if resp.status_code in (401, 403):
                raise GroupMeAuthError(
                    f"GroupMe auth failed ({resp.status_code}). "
                    "Reconnect your account."
                )

            if resp.status_code == 404:
                # Caller may treat this as "no thread yet"
                return {"_status": 404}

            if not (200 <= resp.status_code < 300):
                if attempt < max_retries and resp.status_code >= 500:
                    time.sleep(2 ** attempt)
                    continue
                raise GroupMeError(
                    f"GroupMe {method} {path} failed "
                    f"({resp.status_code}): {resp.text[:300]}"
                )

            try:
                payload = resp.json()
            except ValueError:
                return {}
            return payload or {}

    # ---- public methods -----------------------------------------------------
    def me(self) -> dict:
        data = self._request("GET", "/users/me")
        return (data.get("response") or {})

    def get_groups(self) -> list[dict]:
        """List groups the authenticated user belongs to."""
        results: list[dict] = []
        page = 1
        while True:
            data = self._request(
                "GET", "/groups",
                params={"page": page, "per_page": 100, "omit": "memberships"},
            )
            chunk = data.get("response") or []
            if not chunk:
                break
            for g in chunk:
                results.append({
                    "id": str(g.get("id", "")),
                    "name": g.get("name", ""),
                    "members": g.get("members") or [],
                })
            if len(chunk) < 100:
                break
            page += 1
            if page > 50:  # safety
                break
        return results

    def get_members(self, group_id: str) -> list[dict]:
        data = self._request("GET", f"/groups/{group_id}")
        group = data.get("response") or {}
        members = group.get("members") or []
        out: list[dict] = []
        for m in members:
            out.append({
                "user_id": str(m.get("user_id") or m.get("id") or ""),
                "nickname": m.get("nickname") or "",
                "name": m.get("name") or m.get("nickname") or "",
            })
        return [m for m in out if m["user_id"]]

    def send_dm(self, user_id: str, text: str) -> dict:
        """Send a direct message to a user. Returns the created message dict."""
        body = {
            "direct_message": {
                "source_guid": str(uuid.uuid4()),
                "recipient_id": str(user_id),
                "text": text,
            }
        }
        data = self._request("POST", "/direct_messages", json_body=body)
        return (data.get("response") or {}).get("message") or {}

    def get_dm_replies(
        self, user_id: str, since_id: Optional[str] = None,
    ) -> list[dict]:
        """Return new DM messages from `user_id`, newest-first ordering kept.

        If since_id is provided, returns only messages strictly after it.
        """
        params: dict[str, Any] = {"other_user_id": str(user_id)}
        if since_id:
            params["since_id"] = since_id
        data = self._request("GET", "/direct_messages", params=params)
        if data.get("_status") == 404:
            return []
        msgs = (data.get("response") or {}).get("direct_messages") or []
        # GroupMe returns most-recent first; reverse to chronological.
        return list(reversed(msgs))


# ---------------------------------------------------------------------------
# Convenience: quick connection check used by UI status indicator
# ---------------------------------------------------------------------------
def is_token_valid(token: Optional[str] = None) -> bool:
    token = token or config.get_access_token()
    if not token:
        return False
    try:
        client = GroupMeClient(access_token=token)
        client.me()
        return True
    except (GroupMeAuthError, GroupMeError):
        return False
    except Exception:  # noqa: BLE001
        return False


def port_is_free(host: str = config.OAUTH_REDIRECT_HOST,
                 port: int = config.OAUTH_REDIRECT_PORT) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.settimeout(0.5)
        s.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()
