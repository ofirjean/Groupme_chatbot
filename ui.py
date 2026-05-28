"""
ui.py
-----
Tkinter UI with four tabs: Auth, Campaign Setup, Dashboard, Settings.

Threading model:
  * Tk runs on the main thread.
  * Long-running work (OAuth, GroupMe calls, Ollama generation) is dispatched
    to a worker thread; results are funnelled back to the main thread via
    a thread-safe `Tk.after(...)` queue (`_tk_call`).
"""

from __future__ import annotations

import logging
import queue
import threading
import tkinter as tk
import webbrowser
from datetime import datetime
from tkinter import messagebox, scrolledtext, ttk
from typing import Callable, Optional

import campaign_manager
import config
import conversation_engine
import db
import groupme_client
from scheduler import get_scheduler

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Tk-safe call helper
# ---------------------------------------------------------------------------
class _UICalls:
    """Marshals callables from worker threads back onto the Tk main loop."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self._q: "queue.Queue[Callable]" = queue.Queue()
        self.root.after(50, self._drain)

    def post(self, fn: Callable) -> None:
        self._q.put(fn)

    def _drain(self) -> None:
        try:
            while True:
                fn = self._q.get_nowait()
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    log.exception("UI callback failed")
        except queue.Empty:
            pass
        self.root.after(50, self._drain)


# ---------------------------------------------------------------------------
# Main app
# ---------------------------------------------------------------------------
class App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Event Promoter")
        self.root.geometry("980x680")
        self.root.minsize(880, 600)

        self.ui_calls = _UICalls(root)
        self.scheduler = get_scheduler()
        self.scheduler.start()

        # Resume any campaigns that were already running before shutdown.
        self.scheduler.resume_active_campaigns()

        self._groups_cache: list[dict] = []
        self._current_campaign_id: Optional[int] = None
        self._auth_status_var = tk.StringVar(value="Disconnected")

        self._build_styles()
        self._build_layout()

        # Initial state
        self._refresh_auth_status()
        self._load_settings_into_ui()
        self._refresh_dashboard()
        self.root.after(2000, self._tick_dashboard)

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ----------------------------------------------------------------- styles
    def _build_styles(self) -> None:
        style = ttk.Style()
        try:
            # 'clam' renders consistently on Windows + macOS
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TLabel", padding=2)
        style.configure("Header.TLabel",
                        font=("Helvetica", 14, "bold"))
        style.configure("Status.TLabel", font=("Helvetica", 11))
        style.configure("Stat.TLabel",
                        font=("Helvetica", 18, "bold"))

    # ----------------------------------------------------------------- layout
    def _build_layout(self) -> None:
        nb = ttk.Notebook(self.root)
        nb.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        self.tab_auth = ttk.Frame(nb)
        self.tab_setup = ttk.Frame(nb)
        self.tab_dashboard = ttk.Frame(nb)
        self.tab_settings = ttk.Frame(nb)

        nb.add(self.tab_auth, text="Auth")
        nb.add(self.tab_setup, text="Campaign Setup")
        nb.add(self.tab_dashboard, text="Dashboard")
        nb.add(self.tab_settings, text="Settings")

        self._build_auth_tab()
        self._build_setup_tab()
        self._build_dashboard_tab()
        self._build_settings_tab()

    # =====================================================================
    # AUTH TAB
    # =====================================================================
    def _build_auth_tab(self) -> None:
        f = self.tab_auth
        for r in range(8):
            f.rowconfigure(r, pad=4)

        ttk.Label(f, text="GroupMe Connection",
                  style="Header.TLabel").grid(row=0, column=0, columnspan=3,
                                              sticky="w", padx=12, pady=(16, 8))

        ttk.Label(f, text="Status:").grid(row=1, column=0,
                                          sticky="e", padx=(12, 4))
        self.auth_dot = tk.Canvas(f, width=18, height=18,
                                  highlightthickness=0)
        self.auth_dot.grid(row=1, column=1, sticky="w")
        self._dot_id = self.auth_dot.create_oval(2, 2, 16, 16, fill="#cc4444",
                                                  outline="")
        ttk.Label(f, textvariable=self._auth_status_var,
                  style="Status.TLabel").grid(row=1, column=2,
                                              sticky="w", padx=8)

        ttk.Label(f, text="GroupMe Client ID:").grid(
            row=2, column=0, sticky="e", padx=(12, 4), pady=(20, 4))
        self.client_id_var = tk.StringVar(value=config.get_client_id())
        ttk.Entry(f, textvariable=self.client_id_var,
                  width=42).grid(row=2, column=1, columnspan=2,
                                 sticky="w", pady=(20, 4))
        ttk.Label(
            f,
            text=("Register an app at dev.groupme.com. Set the redirect "
                  "URI to:\nhttp://127.0.0.1:8080/callback"),
            foreground="#555",
        ).grid(row=3, column=1, columnspan=2, sticky="w", pady=(0, 8))

        self.btn_connect = ttk.Button(
            f, text="Connect GroupMe",
            command=self._on_connect_clicked,
        )
        self.btn_connect.grid(row=4, column=1, sticky="w", pady=8)

        self.btn_reconnect = ttk.Button(
            f, text="Reconnect (if token expired)",
            command=self._on_connect_clicked,
        )
        self.btn_reconnect.grid(row=4, column=2, sticky="w", padx=8)

        ttk.Button(
            f, text="Open dev.groupme.com",
            command=lambda: webbrowser.open("https://dev.groupme.com/"),
        ).grid(row=5, column=1, sticky="w", pady=(0, 16))

        self.auth_log = scrolledtext.ScrolledText(
            f, width=100, height=14, state="disabled",
        )
        self.auth_log.grid(row=6, column=0, columnspan=3,
                           padx=12, pady=12, sticky="nsew")
        f.rowconfigure(6, weight=1)
        f.columnconfigure(2, weight=1)

    def _auth_log(self, text: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.auth_log.configure(state="normal")
        self.auth_log.insert(tk.END, f"[{ts}] {text}\n")
        self.auth_log.see(tk.END)
        self.auth_log.configure(state="disabled")

    def _set_dot(self, color: str) -> None:
        self.auth_dot.itemconfig(self._dot_id, fill=color)

    def _refresh_auth_status(self) -> None:
        token = config.get_access_token()
        if not token:
            self._set_dot("#cc4444")
            self._auth_status_var.set("Disconnected")
            return

        # Validate in background to avoid blocking UI
        def _check():
            ok = groupme_client.is_token_valid(token)

            def _apply():
                if ok:
                    self._set_dot("#3aa757")
                    self._auth_status_var.set("Connected")
                else:
                    self._set_dot("#e0a722")
                    self._auth_status_var.set("Token invalid — reconnect")

            self.ui_calls.post(_apply)

        threading.Thread(target=_check, daemon=True).start()

    def _on_connect_clicked(self) -> None:
        client_id = self.client_id_var.get().strip()
        if not client_id:
            messagebox.showerror(
                "Missing Client ID",
                "Enter your GroupMe Client ID first.",
            )
            return
        config.save_client_id(client_id)

        if not groupme_client.port_is_free():
            self._auth_log(
                f"Port {config.OAUTH_REDIRECT_PORT} is in use. "
                "Close whatever is using it and try again."
            )
            messagebox.showerror(
                "Port in use",
                f"Port {config.OAUTH_REDIRECT_PORT} is busy. "
                "Close any other app using it (and on macOS, ensure the "
                "firewall allows incoming connections to Python).",
            )
            return

        self._set_dot("#e0a722")
        self._auth_status_var.set("Waiting for browser…")
        self.btn_connect.state(["disabled"])
        self.btn_reconnect.state(["disabled"])
        self._auth_log("Opening browser for GroupMe OAuth…")

        def _run():
            try:
                token = groupme_client.run_oauth_flow(client_id)
            except Exception as e:  # noqa: BLE001
                self.ui_calls.post(lambda: self._auth_log(f"OAuth error: {e}"))
                self.ui_calls.post(self._auth_done_failed)
                return
            if not token:
                self.ui_calls.post(
                    lambda: self._auth_log(
                        "OAuth timed out or no token received."))
                self.ui_calls.post(self._auth_done_failed)
                return
            config.save_access_token(token)
            self.ui_calls.post(
                lambda: self._auth_log("Token captured. Verifying…"))
            ok = groupme_client.is_token_valid(token)
            self.ui_calls.post(lambda: self._auth_done(ok))

        threading.Thread(target=_run, daemon=True).start()

    def _auth_done(self, ok: bool) -> None:
        self.btn_connect.state(["!disabled"])
        self.btn_reconnect.state(["!disabled"])
        if ok:
            self._set_dot("#3aa757")
            self._auth_status_var.set("Connected")
            self._auth_log("Connected successfully.")
            # Refresh groups list in setup tab
            self._refresh_groups_async()
        else:
            self._set_dot("#cc4444")
            self._auth_status_var.set("Token invalid")
            self._auth_log("Token failed validation.")

    def _auth_done_failed(self) -> None:
        self.btn_connect.state(["!disabled"])
        self.btn_reconnect.state(["!disabled"])
        self._set_dot("#cc4444")
        self._auth_status_var.set("Disconnected")

    # =====================================================================
    # CAMPAIGN SETUP TAB
    # =====================================================================
    def _build_setup_tab(self) -> None:
        f = self.tab_setup
        f.columnconfigure(1, weight=1)

        ttk.Label(f, text="New Campaign",
                  style="Header.TLabel").grid(row=0, column=0, columnspan=3,
                                              sticky="w", padx=12, pady=(16, 8))

        # Group dropdown
        ttk.Label(f, text="Group:").grid(row=1, column=0,
                                         sticky="e", padx=(12, 4), pady=4)
        self.group_var = tk.StringVar()
        self.group_combo = ttk.Combobox(f, textvariable=self.group_var,
                                        state="readonly", width=45)
        self.group_combo.grid(row=1, column=1, sticky="we", pady=4)
        ttk.Button(f, text="Refresh",
                   command=self._refresh_groups_async).grid(
            row=1, column=2, sticky="w", padx=8)

        # Form fields
        self.form_vars: dict[str, tk.StringVar] = {}
        labels = [
            ("Event Name:", "event_name"),
            ("Date:", "event_date"),
            ("Location:", "event_location"),
            ("RSVP Link:", "rsvp_link"),
            ("Your Name:", "sender_name"),
        ]
        for i, (lbl, key) in enumerate(labels, start=2):
            ttk.Label(f, text=lbl).grid(row=i, column=0,
                                        sticky="e", padx=(12, 4), pady=2)
            v = tk.StringVar()
            self.form_vars[key] = v
            ttk.Entry(f, textvariable=v,
                      width=58).grid(row=i, column=1,
                                     columnspan=2, sticky="we", pady=2)

        # Description (multi-line)
        ttk.Label(f, text="Description:").grid(
            row=7, column=0, sticky="ne", padx=(12, 4), pady=(4, 2))
        self.description_text = tk.Text(f, height=5, width=58, wrap="word")
        self.description_text.grid(row=7, column=1, columnspan=2,
                                   sticky="we", pady=4)

        # Model dropdown
        ttk.Label(f, text="Ollama Model:").grid(
            row=8, column=0, sticky="e", padx=(12, 4), pady=4)
        self.model_var = tk.StringVar()
        self.model_combo = ttk.Combobox(
            f, textvariable=self.model_var, width=42,
        )
        self.model_combo.grid(row=8, column=1, sticky="w", pady=4)
        ttk.Button(
            f, text="Detect Models",
            command=self._refresh_models_async,
        ).grid(row=8, column=2, sticky="w", padx=8)

        # Daily limit slider
        ttk.Label(f, text="Messages per day:").grid(
            row=9, column=0, sticky="e", padx=(12, 4), pady=4)
        self.daily_limit_var = tk.IntVar(value=config.DEFAULT_DAILY_LIMIT)
        slider_frame = ttk.Frame(f)
        slider_frame.grid(row=9, column=1, sticky="we", pady=4)
        self.daily_slider = ttk.Scale(
            slider_frame, from_=5, to=10, orient="horizontal",
            command=lambda v: self.daily_limit_var.set(int(float(v))),
        )
        self.daily_slider.set(self.daily_limit_var.get())
        self.daily_slider.pack(side=tk.LEFT, fill="x", expand=True)
        ttk.Label(slider_frame, textvariable=self.daily_limit_var,
                  width=3).pack(side=tk.LEFT, padx=8)

        # Buttons
        btn_row = ttk.Frame(f)
        btn_row.grid(row=10, column=1, columnspan=2,
                     sticky="w", pady=(16, 8))
        ttk.Button(btn_row, text="Preview Opener Message",
                   command=self._on_preview_opener).pack(side=tk.LEFT)
        ttk.Button(btn_row, text="Start Campaign",
                   command=self._on_start_campaign).pack(side=tk.LEFT, padx=12)

        # Preview output
        ttk.Label(f, text="Preview:").grid(
            row=11, column=0, sticky="ne", padx=(12, 4), pady=(4, 2))
        self.preview_box = scrolledtext.ScrolledText(
            f, height=8, width=58, state="disabled", wrap="word",
        )
        self.preview_box.grid(row=11, column=1, columnspan=2,
                              sticky="we", pady=4)

    def _refresh_groups_async(self) -> None:
        if not config.get_access_token():
            messagebox.showinfo("Not connected",
                                "Connect GroupMe first (Auth tab).")
            return

        def _run():
            try:
                client = groupme_client.GroupMeClient()
                groups = client.get_groups()
            except Exception as e:  # noqa: BLE001
                self.ui_calls.post(
                    lambda: messagebox.showerror(
                        "GroupMe error", f"Could not fetch groups: {e}"))
                return
            self._groups_cache = groups

            def _apply():
                names = [f"{g['name']}  ({g['id']})" for g in groups]
                self.group_combo["values"] = names
                if names:
                    self.group_combo.current(0)

            self.ui_calls.post(_apply)

        threading.Thread(target=_run, daemon=True).start()

    def _refresh_models_async(self) -> None:
        def _run():
            models = conversation_engine.list_models()
            settings = config.load_settings()
            extras = settings.custom_models or []
            combined = list(dict.fromkeys(
                models + ["llama3", "mistral"] + extras))

            def _apply():
                self.model_combo["values"] = combined
                if not self.model_var.get() and combined:
                    self.model_var.set(combined[0])

            self.ui_calls.post(_apply)

        threading.Thread(target=_run, daemon=True).start()

    def _selected_group(self) -> Optional[dict]:
        idx = self.group_combo.current()
        if idx < 0 or idx >= len(self._groups_cache):
            return None
        return self._groups_cache[idx]

    def _form_payload(self) -> dict:
        return {
            "event_name": self.form_vars["event_name"].get().strip(),
            "event_date": self.form_vars["event_date"].get().strip(),
            "event_location": self.form_vars["event_location"].get().strip(),
            "event_description":
                self.description_text.get("1.0", tk.END).strip(),
            "rsvp_link": self.form_vars["rsvp_link"].get().strip(),
            "sender_name": self.form_vars["sender_name"].get().strip(),
            "model": self.model_var.get().strip()
                or config.DEFAULT_OLLAMA_MODEL,
            "daily_limit": int(self.daily_limit_var.get()),
        }

    def _on_preview_opener(self) -> None:
        if not conversation_engine.is_ollama_up():
            messagebox.showerror(
                "Ollama not running",
                "Ollama not detected at "
                f"{config.load_settings().ollama_url}.\n\n"
                "Start it with `ollama serve` then try again.",
            )
            return
        p = self._form_payload()

        def _run():
            try:
                text = campaign_manager.preview_opener(
                    sender_name=p["sender_name"],
                    event_name=p["event_name"],
                    event_date=p["event_date"],
                    event_location=p["event_location"],
                    event_description=p["event_description"],
                    rsvp_link=p["rsvp_link"],
                    model=p["model"],
                )
            except Exception as e:  # noqa: BLE001
                text = f"[error] {e}"

            def _apply():
                self.preview_box.configure(state="normal")
                self.preview_box.delete("1.0", tk.END)
                self.preview_box.insert(tk.END, text)
                self.preview_box.configure(state="disabled")

            self.ui_calls.post(_apply)

        threading.Thread(target=_run, daemon=True).start()

    def _on_start_campaign(self) -> None:
        if not config.get_access_token():
            messagebox.showinfo("Not connected",
                                "Connect GroupMe first (Auth tab).")
            return
        group = self._selected_group()
        if not group:
            messagebox.showinfo("Pick a group", "Choose a group first.")
            return
        p = self._form_payload()
        if not p["event_name"]:
            messagebox.showinfo("Missing event name",
                                "Give the event a name.")
            return
        if not p["sender_name"]:
            messagebox.showinfo("Missing your name",
                                "Set how you'd like to appear in messages.")
            return
        if not conversation_engine.is_ollama_up():
            messagebox.showerror(
                "Ollama not running",
                "Ollama not detected at "
                f"{config.load_settings().ollama_url}.",
            )
            return

        def _run():
            try:
                client = groupme_client.GroupMeClient()
                cid = campaign_manager.create_campaign_for_group(
                    client=client,
                    group_id=group["id"],
                    group_name=group["name"],
                    event_name=p["event_name"],
                    event_date=p["event_date"],
                    event_location=p["event_location"],
                    event_description=p["event_description"],
                    rsvp_link=p["rsvp_link"],
                    sender_name=p["sender_name"],
                    model=p["model"],
                    daily_limit=p["daily_limit"],
                )
            except Exception as e:  # noqa: BLE001
                self.ui_calls.post(
                    lambda: messagebox.showerror(
                        "Could not start campaign", str(e)))
                return
            self.scheduler.add_campaign(cid)

            def _apply():
                self._current_campaign_id = cid
                messagebox.showinfo(
                    "Campaign started",
                    f"Campaign #{cid} created. The dashboard will populate "
                    "as messages go out.",
                )
                self._refresh_dashboard()

            self.ui_calls.post(_apply)

        threading.Thread(target=_run, daemon=True).start()

    # =====================================================================
    # DASHBOARD TAB
    # =====================================================================
    def _build_dashboard_tab(self) -> None:
        f = self.tab_dashboard
        f.columnconfigure(0, weight=1)
        f.rowconfigure(3, weight=1)

        top = ttk.Frame(f)
        top.grid(row=0, column=0, sticky="we", padx=12, pady=(16, 8))
        top.columnconfigure(1, weight=1)

        ttk.Label(top, text="Campaign:").grid(row=0, column=0, sticky="w")
        self.campaign_var = tk.StringVar()
        self.campaign_combo = ttk.Combobox(
            top, textvariable=self.campaign_var,
            state="readonly", width=60,
        )
        self.campaign_combo.grid(row=0, column=1, sticky="we", padx=8)
        self.campaign_combo.bind(
            "<<ComboboxSelected>>",
            lambda _e: self._on_campaign_chosen(),
        )

        ttk.Button(top, text="Reload",
                   command=self._refresh_dashboard).grid(
            row=0, column=2, sticky="e")

        # Stats row
        stats = ttk.Frame(f)
        stats.grid(row=1, column=0, sticky="we", padx=12, pady=8)
        for c in range(5):
            stats.columnconfigure(c, weight=1)

        self.stat_vars = {
            "sent": tk.StringVar(value="0"),
            "replied": tk.StringVar(value="0"),
            "interested": tk.StringVar(value="0"),
            "done": tk.StringVar(value="0"),
            "pending": tk.StringVar(value="0"),
        }
        for col, (key, label) in enumerate([
            ("sent", "Sent"), ("replied", "Replied"),
            ("interested", "Interested"), ("done", "Done"),
            ("pending", "Pending"),
        ]):
            cell = ttk.Frame(stats, relief="ridge", borderwidth=1, padding=8)
            cell.grid(row=0, column=col, sticky="we", padx=4)
            ttk.Label(cell, text=label).pack()
            ttk.Label(cell, textvariable=self.stat_vars[key],
                      style="Stat.TLabel").pack()

        # Controls
        controls = ttk.Frame(f)
        controls.grid(row=2, column=0, sticky="we", padx=12, pady=4)
        self.pause_btn = ttk.Button(
            controls, text="Pause", command=self._on_pause_resume)
        self.pause_btn.pack(side=tk.LEFT)
        ttk.Button(controls, text="Send Now",
                   command=self._on_send_now).pack(side=tk.LEFT, padx=8)
        ttk.Button(controls, text="View Conversation",
                   command=self._on_view_conversation).pack(side=tk.LEFT)

        # Activity log
        log_frame = ttk.LabelFrame(f, text="Recent Activity")
        log_frame.grid(row=3, column=0, sticky="nsew", padx=12, pady=8)
        self.activity_log = scrolledtext.ScrolledText(
            log_frame, height=14, state="disabled", wrap="word",
        )
        self.activity_log.pack(fill=tk.BOTH, expand=True)

    def _refresh_dashboard(self) -> None:
        rows = db.list_campaigns()
        self._campaign_rows = rows
        labels = [
            f"#{r['id']} — {r['name']} ({r['group_name']}) [{r['status']}]"
            for r in rows
        ]
        self.campaign_combo["values"] = labels
        if rows and not self.campaign_var.get():
            # Pick the most recent active one if available
            for i, r in enumerate(rows):
                if r["status"] == "active":
                    self.campaign_combo.current(i)
                    self._current_campaign_id = int(r["id"])
                    break
            else:
                self.campaign_combo.current(0)
                self._current_campaign_id = int(rows[0]["id"])
        self._update_stats()
        self._update_activity_log()
        self._sync_pause_button()

    def _on_campaign_chosen(self) -> None:
        idx = self.campaign_combo.current()
        if 0 <= idx < len(self._campaign_rows):
            self._current_campaign_id = int(self._campaign_rows[idx]["id"])
            self._update_stats()
            self._sync_pause_button()

    def _sync_pause_button(self) -> None:
        if self._current_campaign_id is None:
            self.pause_btn.configure(text="Pause", state="disabled")
            return
        camp = db.get_campaign(self._current_campaign_id)
        if camp is None:
            return
        if camp["status"] == "paused":
            self.pause_btn.configure(text="Resume", state="normal")
        elif camp["status"] == "finished":
            self.pause_btn.configure(text="Finished", state="disabled")
        else:
            self.pause_btn.configure(text="Pause", state="normal")

    def _on_pause_resume(self) -> None:
        cid = self._current_campaign_id
        if cid is None:
            return
        camp = db.get_campaign(cid)
        if camp is None:
            return
        if camp["status"] == "paused":
            campaign_manager.resume(cid)
            self.scheduler.add_campaign(cid)
        else:
            campaign_manager.pause(cid)
        self._refresh_dashboard()

    def _on_send_now(self) -> None:
        cid = self._current_campaign_id
        if cid is None:
            return
        camp = db.get_campaign(cid)
        if camp is None or camp["status"] != "active":
            messagebox.showinfo(
                "Not active", "Campaign isn't active. Resume it first.",
            )
            return
        self.scheduler.kick_now(cid)
        db.log_activity("ui", "Manual 'Send Now' triggered.")

    def _update_stats(self) -> None:
        if self._current_campaign_id is None:
            for v in self.stat_vars.values():
                v.set("0")
            return
        counts = db.status_counts(self._current_campaign_id)
        self.stat_vars["sent"].set(
            str(counts.get("sent", 0)
                + counts.get("replied", 0)
                + counts.get("interested", 0)
                + counts.get("done", 0))
        )
        self.stat_vars["replied"].set(str(counts.get("replied", 0)))
        self.stat_vars["interested"].set(str(counts.get("interested", 0)))
        self.stat_vars["done"].set(str(counts.get("done", 0)))
        self.stat_vars["pending"].set(str(counts.get("pending", 0)))

    def _update_activity_log(self) -> None:
        rows = db.recent_activity(limit=120)
        self.activity_log.configure(state="normal")
        self.activity_log.delete("1.0", tk.END)
        for r in reversed(rows):
            ts = r["ts"][:19].replace("T", " ")
            kind = r["kind"]
            self.activity_log.insert(
                tk.END, f"[{ts}] [{kind}] {r['text']}\n"
            )
        self.activity_log.see(tk.END)
        self.activity_log.configure(state="disabled")

    def _tick_dashboard(self) -> None:
        try:
            self._update_stats()
            self._update_activity_log()
        except Exception:  # noqa: BLE001
            log.exception("dashboard tick failed")
        self.root.after(3000, self._tick_dashboard)

    def _on_view_conversation(self) -> None:
        cid = self._current_campaign_id
        if cid is None:
            messagebox.showinfo("Pick a campaign",
                                "Select a campaign first.")
            return
        ConversationPicker(self.root, cid)

    # =====================================================================
    # SETTINGS TAB
    # =====================================================================
    def _build_settings_tab(self) -> None:
        f = self.tab_settings
        f.columnconfigure(1, weight=1)

        ttk.Label(f, text="Settings",
                  style="Header.TLabel").grid(row=0, column=0, columnspan=3,
                                              sticky="w", padx=12, pady=(16, 8))

        ttk.Label(f, text="Ollama Base URL:").grid(
            row=1, column=0, sticky="e", padx=(12, 4), pady=4)
        self.ollama_url_var = tk.StringVar()
        ttk.Entry(f, textvariable=self.ollama_url_var,
                  width=42).grid(row=1, column=1, sticky="w")

        ttk.Label(f, text="Send Window:").grid(
            row=2, column=0, sticky="e", padx=(12, 4), pady=4)
        send_row = ttk.Frame(f)
        send_row.grid(row=2, column=1, sticky="w")
        self.start_hour_var = tk.IntVar()
        self.end_hour_var = tk.IntVar()
        ttk.Spinbox(send_row, from_=0, to=23, width=4,
                    textvariable=self.start_hour_var).pack(side=tk.LEFT)
        ttk.Label(send_row, text=" to ").pack(side=tk.LEFT)
        ttk.Spinbox(send_row, from_=0, to=24, width=4,
                    textvariable=self.end_hour_var).pack(side=tk.LEFT)
        ttk.Label(send_row, text="  (24-hour, local time)",
                  foreground="#666").pack(side=tk.LEFT)

        ttk.Label(f, text="Daily Limit:").grid(
            row=3, column=0, sticky="e", padx=(12, 4), pady=4)
        self.settings_daily_var = tk.IntVar()
        slider_row = ttk.Frame(f)
        slider_row.grid(row=3, column=1, sticky="we")
        slider = ttk.Scale(
            slider_row, from_=5, to=10, orient="horizontal",
            command=lambda v: self.settings_daily_var.set(int(float(v))),
        )
        slider.pack(side=tk.LEFT, fill="x", expand=True)
        ttk.Label(slider_row, textvariable=self.settings_daily_var,
                  width=3).pack(side=tk.LEFT, padx=8)
        self._daily_slider_settings = slider

        ttk.Label(f, text="Default Model:").grid(
            row=4, column=0, sticky="e", padx=(12, 4), pady=4)
        self.settings_model_var = tk.StringVar()
        ttk.Entry(f, textvariable=self.settings_model_var,
                  width=42).grid(row=4, column=1, sticky="w")

        ttk.Button(f, text="Save Settings",
                   command=self._save_settings_clicked).grid(
            row=5, column=1, sticky="w", pady=12)

        ttk.Label(
            f,
            text=("All Ollama inference is local — no message content leaves "
                  "your machine except direct GroupMe API calls."),
            foreground="#555", wraplength=520, justify="left",
        ).grid(row=6, column=0, columnspan=3, sticky="w", padx=12, pady=8)

    def _load_settings_into_ui(self) -> None:
        s = config.load_settings()
        self.ollama_url_var.set(s.ollama_url)
        self.start_hour_var.set(s.send_start_hour)
        self.end_hour_var.set(s.send_end_hour)
        self.settings_daily_var.set(s.daily_limit)
        self._daily_slider_settings.set(s.daily_limit)
        self.settings_model_var.set(s.ollama_model)
        # Pre-populate the model dropdown in the setup tab
        self.model_var.set(s.ollama_model)
        self._refresh_models_async()
        # Try to load groups if we already have a token
        if config.get_access_token():
            self._refresh_groups_async()

    def _save_settings_clicked(self) -> None:
        try:
            start_h = int(self.start_hour_var.get())
            end_h = int(self.end_hour_var.get())
        except (tk.TclError, ValueError):
            messagebox.showerror("Invalid hours",
                                 "Send window hours must be integers.")
            return
        if not (0 <= start_h < 24) or not (0 < end_h <= 24) \
                or end_h <= start_h:
            messagebox.showerror(
                "Invalid send window",
                "Need 0 <= start < end <= 24.")
            return
        config.update_settings(
            ollama_url=self.ollama_url_var.get().strip()
                or config.DEFAULT_OLLAMA_URL,
            ollama_model=self.settings_model_var.get().strip()
                or config.DEFAULT_OLLAMA_MODEL,
            send_start_hour=start_h,
            send_end_hour=end_h,
            daily_limit=int(self.settings_daily_var.get()),
        )
        messagebox.showinfo("Saved", "Settings saved.")

    # =====================================================================
    # Lifecycle
    # =====================================================================
    def _on_close(self) -> None:
        try:
            self.scheduler.shutdown()
        except Exception:
            pass
        try:
            db.close()
        except Exception:
            pass
        self.root.destroy()


# ---------------------------------------------------------------------------
# Conversation viewer
# ---------------------------------------------------------------------------
class ConversationPicker(tk.Toplevel):
    """Pop-up listing all outreaches in a campaign; double-click to view."""

    def __init__(self, parent: tk.Misc, campaign_id: int) -> None:
        super().__init__(parent)
        self.title(f"Conversations — Campaign #{campaign_id}")
        self.geometry("520x460")
        self.campaign_id = campaign_id

        ttk.Label(self, text="Double-click a contact to view conversation:",
                  padding=8).pack(anchor="w")

        cols = ("nickname", "status", "last_contact")
        self.tree = ttk.Treeview(self, columns=cols, show="headings")
        for c, w in zip(cols, (200, 100, 180)):
            self.tree.heading(c, text=c.replace("_", " ").title())
            self.tree.column(c, width=w, anchor="w")
        self.tree.pack(fill=tk.BOTH, expand=True, padx=8, pady=4)
        self.tree.bind("<Double-1>", self._open)

        self._populate()

    def _populate(self) -> None:
        rows = db.list_outreach(self.campaign_id)
        for r in rows:
            self.tree.insert(
                "", tk.END, iid=str(r["id"]),
                values=(r["nickname"] or "(unknown)",
                        r["status"], r["last_contact"] or "—"),
            )

    def _open(self, _event) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        outreach_id = int(sel[0])
        ConversationWindow(self, outreach_id)


class ConversationWindow(tk.Toplevel):
    def __init__(self, parent: tk.Misc, outreach_id: int) -> None:
        super().__init__(parent)
        outreach = db.get_outreach(outreach_id)
        title = outreach["nickname"] if outreach else "Conversation"
        self.title(f"Conversation — {title}")
        self.geometry("560x520")

        text = scrolledtext.ScrolledText(self, wrap="word",
                                         state="normal", padx=8, pady=8)
        text.pack(fill=tk.BOTH, expand=True)

        text.tag_configure("you", foreground="#1c8ad6",
                           font=("Helvetica", 10, "bold"))
        text.tag_configure("them", foreground="#3aa757",
                           font=("Helvetica", 10, "bold"))
        text.tag_configure("ts", foreground="#888",
                           font=("Helvetica", 8))

        for r in db.get_messages(outreach_id):
            ts = r["timestamp"][:19].replace("T", " ")
            tag = "you" if r["role"] == "sent" else "them"
            label = "You" if r["role"] == "sent" else (title or "Them")
            text.insert(tk.END, f"{label}  ", tag)
            text.insert(tk.END, f"{ts}\n", "ts")
            text.insert(tk.END, f"{r['content']}\n\n")

        text.configure(state="disabled")


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------
def run() -> None:
    root = tk.Tk()
    App(root)
    root.mainloop()
