#!/usr/bin/env bash
# start.sh — one-command launcher for macOS / Linux
# Usage: chmod +x start.sh && ./start.sh
set -e

VENV_DIR=".venv"
MODEL="llama3"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo ""
echo "╔══════════════════════════════════════╗"
echo "║        Event Promoter — Setup        ║"
echo "╚══════════════════════════════════════╝"
echo ""

# ── 1. Python ──────────────────────────────────────────────────────────────
if ! command -v python3 &>/dev/null; then
  echo "❌  python3 not found. Install Python 3.11+ from https://python.org"
  exit 1
fi
PY=$(python3 --version 2>&1)
echo "✅  $PY"

# ── 2. Virtual env ─────────────────────────────────────────────────────────
if [ ! -d "$VENV_DIR" ]; then
  echo "📦  Creating virtual environment…"
  python3 -m venv "$VENV_DIR"
fi
# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"
echo "✅  Virtual environment active"

# ── 3. Dependencies ────────────────────────────────────────────────────────
echo "📥  Installing / updating Python dependencies…"
pip install --quiet --upgrade pip
pip install --quiet -r requirements.txt
echo "✅  Dependencies installed"

# ── 4. .env setup ──────────────────────────────────────────────────────────
if [ ! -f ".env" ]; then
  cp .env.example .env
  echo ""
  echo "⚠️   A fresh .env file was created from .env.example."
  echo "    Open .env and paste your GROUPME_CLIENT_ID before using the app."
  echo "    Callback URL to register at dev.groupme.com:"
  echo "        http://127.0.0.1:4444/callback"
  echo ""
fi

# ── 5. Ollama ──────────────────────────────────────────────────────────────
if ! command -v ollama &>/dev/null; then
  echo ""
  echo "⚠️   Ollama is not installed."
  echo "    Download it from https://ollama.com/download, then re-run this script."
  echo "    The app will launch anyway — you can configure Ollama later in Settings."
  echo ""
else
  echo "✅  Ollama found: $(ollama --version 2>&1 | head -1)"

  # Start ollama serve in background if nothing is listening on 11434
  if ! curl -s --max-time 2 http://localhost:11434 &>/dev/null; then
    echo "🚀  Starting ollama serve in background…"
    nohup ollama serve > /tmp/ollama.log 2>&1 &
    sleep 3
  fi

  # Pull the default model if not already present
  if ollama list 2>/dev/null | grep -q "^${MODEL}"; then
    echo "✅  Model '${MODEL}' already downloaded"
  else
    echo "🧠  Pulling model '${MODEL}' (this only happens once — may take a few minutes)…"
    ollama pull "$MODEL"
    echo "✅  Model '${MODEL}' ready"
  fi
fi

# ── 6. Launch ──────────────────────────────────────────────────────────────
echo ""
echo "🎉  Launching Event Promoter…"
echo ""
python3 main.py
