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

# ── 5. Ollama — install if missing ─────────────────────────────────────────
if ! command -v ollama &>/dev/null; then
  echo "🔽  Ollama not found — installing now via the official script…"
  curl -fsSL https://ollama.com/install.sh | sh
  # Reload PATH so ollama is found in this session
  export PATH="$PATH:/usr/local/bin"
  if ! command -v ollama &>/dev/null; then
    echo ""
    echo "⚠️   Ollama install succeeded but 'ollama' is not in PATH yet."
    echo "    Please open a new terminal and re-run ./start.sh"
    echo "    Or install manually: https://ollama.com/download"
    echo ""
    # Launch app anyway — user can configure Ollama URL in Settings later
    echo "🎉  Launching Event Promoter (Ollama can be connected later)…"
    python3 main.py
    exit 0
  fi
  echo "✅  Ollama installed: $(ollama --version 2>&1 | head -1)"
else
  echo "✅  Ollama found: $(ollama --version 2>&1 | head -1)"
fi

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
  echo "🧠  Pulling model '${MODEL}' (one-time download, may take a few minutes)…"
  ollama pull "$MODEL"
  echo "✅  Model '${MODEL}' ready"
fi

# ── 6. Launch ──────────────────────────────────────────────────────────────
echo ""
echo "🎉  Launching Event Promoter…"
echo ""
python3 main.py
