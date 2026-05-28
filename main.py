"""
main.py
-------
Entry point. Configures logging, ensures the SQLite schema exists,
auto-pulls the configured Ollama model if needed, then launches the UI.

Usage:
    python main.py
    # or via the one-command launchers:
    #   Mac:     ./start.sh
    #   Windows: .\start.ps1
"""

from __future__ import annotations

import logging
import subprocess
import sys
import threading

import db
import ui


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def _ensure_model_pulled() -> None:
    """If Ollama is reachable but the configured model is not yet downloaded,
    pull it in the background so it is ready before the first campaign runs.
    Silently skips if Ollama is not running (the UI shows its own warning)."""
    try:
        import requests
        from config import load_settings
        from conversation_engine import is_ollama_up, list_models

        settings = load_settings()
        if not is_ollama_up(settings.ollama_url):
            return

        available = list_models(settings.ollama_url)
        model = settings.ollama_model
        # ollama list returns names like "llama3:latest" — check prefix too
        already = any(
            m == model or m.startswith(model + ":")
            for m in available
        )
        if already:
            logging.getLogger(__name__).info(
                "Model '%s' already present.", model
            )
            return

        logging.getLogger(__name__).info(
            "Model '%s' not found locally — pulling now "
            "(this only happens once)…", model
        )
        db.log_activity(
            "setup",
            f"Auto-pulling Ollama model '{model}' — "
            "this happens once and may take a few minutes.",
        )
        result = subprocess.run(
            ["ollama", "pull", model],
            capture_output=True, text=True
        )
        if result.returncode == 0:
            logging.getLogger(__name__).info(
                "Model '%s' pulled successfully.", model
            )
            db.log_activity("setup", f"Model '{model}' ready.")
        else:
            logging.getLogger(__name__).warning(
                "ollama pull returned %d: %s",
                result.returncode, result.stderr[:200],
            )
            db.log_activity(
                "error",
                f"Could not auto-pull model '{model}': {result.stderr[:200]}",
            )
    except Exception as e:  # noqa: BLE001
        logging.getLogger(__name__).warning(
            "Model pre-pull skipped: %s", e
        )


def main() -> int:
    _configure_logging()
    db.get_conn()  # creates schema before anything else touches it

    # Fire the model-pull check in a daemon thread so the UI opens
    # immediately and the pull runs in the background.
    threading.Thread(target=_ensure_model_pulled, daemon=True).start()

    try:
        ui.run()
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
