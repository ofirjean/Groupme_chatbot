"""
config.py
---------
Centralised configuration. Reads from a local .env file and exposes typed
helpers for the rest of the app. Also persists/reads runtime UI settings
(send window, daily limit, ollama URL/model) in a small JSON file so the
user's preferences survive restarts.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv, set_key

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
SETTINGS_PATH = BASE_DIR / "settings.json"
DB_PATH = BASE_DIR / "promoter.db"

# Ensure .env exists so set_key works on the very first run.
if not ENV_PATH.exists():
    ENV_PATH.touch()

load_dotenv(ENV_PATH)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
GROUPME_API_BASE = "https://api.groupme.com/v3"
GROUPME_OAUTH_URL = "https://oauth.groupme.com/oauth/authorize"
OAUTH_REDIRECT_HOST = "127.0.0.1"
OAUTH_REDIRECT_PORT = 4444
OAUTH_REDIRECT_PATH = "/callback"

DEFAULT_OLLAMA_URL = "http://localhost:11434"
DEFAULT_OLLAMA_MODEL = "llama3"

# Pacing constraints (also enforced in campaign_manager)
MIN_MINUTES_BETWEEN_SENDS = 8
DEFAULT_DAILY_LIMIT = 8
DEFAULT_SEND_START_HOUR = 9     # 9 AM local
DEFAULT_SEND_END_HOUR = 20      # 8 PM local
NO_REPLY_TIMEOUT_DAYS = 7
SAME_PERSON_COOLDOWN_HOURS = 2


# ---------------------------------------------------------------------------
# .env helpers (GroupMe credentials)
# ---------------------------------------------------------------------------
def get_client_id() -> str:
    return os.getenv("GROUPME_CLIENT_ID", "").strip()


def get_access_token() -> str:
    return os.getenv("GROUPME_ACCESS_TOKEN", "").strip()


def save_access_token(token: str) -> None:
    """Persist the OAuth token to .env (and update the live env)."""
    token = (token or "").strip()
    set_key(str(ENV_PATH), "GROUPME_ACCESS_TOKEN", token)
    os.environ["GROUPME_ACCESS_TOKEN"] = token


def save_client_id(client_id: str) -> None:
    client_id = (client_id or "").strip()
    set_key(str(ENV_PATH), "GROUPME_CLIENT_ID", client_id)
    os.environ["GROUPME_CLIENT_ID"] = client_id


def clear_access_token() -> None:
    save_access_token("")


# ---------------------------------------------------------------------------
# Runtime settings (persisted JSON)
# ---------------------------------------------------------------------------
@dataclass
class AppSettings:
    ollama_url: str = DEFAULT_OLLAMA_URL
    ollama_model: str = DEFAULT_OLLAMA_MODEL
    send_start_hour: int = DEFAULT_SEND_START_HOUR
    send_end_hour: int = DEFAULT_SEND_END_HOUR
    daily_limit: int = DEFAULT_DAILY_LIMIT
    custom_models: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


_settings_lock = threading.Lock()
_cached_settings: Optional[AppSettings] = None


def load_settings() -> AppSettings:
    global _cached_settings
    with _settings_lock:
        if _cached_settings is not None:
            return _cached_settings
        if SETTINGS_PATH.exists():
            try:
                data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
                # Only keep keys that exist on AppSettings.
                allowed = {f for f in AppSettings().to_dict().keys()}
                clean = {k: v for k, v in data.items() if k in allowed}
                _cached_settings = AppSettings(**clean)
            except Exception:
                _cached_settings = AppSettings()
        else:
            _cached_settings = AppSettings()
        return _cached_settings


def save_settings(settings: AppSettings) -> None:
    global _cached_settings
    with _settings_lock:
        _cached_settings = settings
        SETTINGS_PATH.write_text(
            json.dumps(settings.to_dict(), indent=2), encoding="utf-8"
        )


def update_settings(**kwargs) -> AppSettings:
    """Partial update helper."""
    s = load_settings()
    data = s.to_dict()
    data.update({k: v for k, v in kwargs.items() if k in data})
    new = AppSettings(**data)
    save_settings(new)
    return new
