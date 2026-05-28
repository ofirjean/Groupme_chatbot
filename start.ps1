# start.ps1 — one-command launcher for Windows (PowerShell)
# Usage: .\start.ps1
#
# If you get an execution-policy error, run this once first:
#   Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned

$ErrorActionPreference = "Stop"
$MODEL = "llama3"
$VENV = ".venv"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
Set-Location $ScriptDir

Write-Host ""
Write-Host "╔══════════════════════════════════════╗" -ForegroundColor Cyan
Write-Host "║        Event Promoter — Setup        ║" -ForegroundColor Cyan
Write-Host "╚══════════════════════════════════════╝" -ForegroundColor Cyan
Write-Host ""

# ── 1. Python ──────────────────────────────────────────────────────────────
try {
    $pyVersion = python --version 2>&1
    Write-Host "✅  $pyVersion" -ForegroundColor Green
} catch {
    Write-Host "❌  Python not found. Install Python 3.11+ from https://python.org" -ForegroundColor Red
    exit 1
}

# ── 2. Virtual env ─────────────────────────────────────────────────────────
if (-not (Test-Path $VENV)) {
    Write-Host "📦  Creating virtual environment…" -ForegroundColor Yellow
    python -m venv $VENV
}
& "$VENV\Scripts\Activate.ps1"
Write-Host "✅  Virtual environment active" -ForegroundColor Green

# ── 3. Dependencies ────────────────────────────────────────────────────────
Write-Host "📥  Installing / updating Python dependencies…" -ForegroundColor Yellow
python -m pip install --quiet --upgrade pip
python -m pip install --quiet -r requirements.txt
Write-Host "✅  Dependencies installed" -ForegroundColor Green

# ── 4. .env setup ──────────────────────────────────────────────────────────
if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host ""
    Write-Host "⚠️   A fresh .env was created from .env.example." -ForegroundColor Yellow
    Write-Host "    Open .env and paste your GROUPME_CLIENT_ID." -ForegroundColor Yellow
    Write-Host "    Callback URL to register at dev.groupme.com:" -ForegroundColor Yellow
    Write-Host "        http://127.0.0.1:4444/callback" -ForegroundColor Cyan
    Write-Host ""
}

# ── 5. Ollama — install if missing ─────────────────────────────────────────
$ollamaCmd = Get-Command ollama -ErrorAction SilentlyContinue
if (-not $ollamaCmd) {
    Write-Host "🔽  Ollama not found — attempting install via winget…" -ForegroundColor Yellow

    $winget = Get-Command winget -ErrorAction SilentlyContinue
    if ($winget) {
        winget install --id Ollama.Ollama --silent --accept-source-agreements --accept-package-agreements
        # Refresh PATH so ollama is available in this session
        $env:Path = [System.Environment]::GetEnvironmentVariable("Path","Machine") + ";" +
                    [System.Environment]::GetEnvironmentVariable("Path","User")
        $ollamaCmd = Get-Command ollama -ErrorAction SilentlyContinue
    }

    if (-not $ollamaCmd) {
        # Fallback: download the installer manually
        Write-Host "🔽  winget unavailable — downloading Ollama installer…" -ForegroundColor Yellow
        $installer = "$env:TEMP\OllamaSetup.exe"
        Invoke-WebRequest -Uri "https://ollama.com/download/OllamaSetup.exe" `
            -OutFile $installer -UseBasicParsing
        Write-Host "🚀  Running Ollama installer (follow the prompts)…" -ForegroundColor Yellow
        Start-Process -FilePath $installer -Wait
        # Refresh PATH again
        $env:Path = [System.Environment]::GetEnvironmentVariable("Path","Machine") + ";" +
                    [System.Environment]::GetEnvironmentVariable("Path","User")
        $ollamaCmd = Get-Command ollama -ErrorAction SilentlyContinue
    }

    if (-not $ollamaCmd) {
        Write-Host ""
        Write-Host "⚠️   Ollama still not detected after install." -ForegroundColor Yellow
        Write-Host "    Please restart this terminal and re-run .\start.ps1" -ForegroundColor Yellow
        Write-Host "    Launching app anyway — configure Ollama in Settings tab." -ForegroundColor Yellow
        Write-Host ""
        python main.py
        exit 0
    }

    Write-Host "✅  Ollama installed successfully." -ForegroundColor Green
} else {
    $ollamaVersion = ollama --version 2>&1 | Select-Object -First 1
    Write-Host "✅  Ollama: $ollamaVersion" -ForegroundColor Green
}

# Start ollama serve if not already running
$listening = netstat -an 2>$null | Select-String ":11434"
if (-not $listening) {
    Write-Host "🚀  Starting ollama serve in background…" -ForegroundColor Yellow
    Start-Process -FilePath "ollama" -ArgumentList "serve" `
        -WindowStyle Hidden
    Start-Sleep -Seconds 3
}

# Pull model if missing
$modelList = ollama list 2>&1
if ($modelList -match [regex]::Escape($MODEL)) {
    Write-Host "✅  Model '$MODEL' already downloaded" -ForegroundColor Green
} else {
    Write-Host "🧠  Pulling model '$MODEL' (one-time download, may take a few minutes)…" -ForegroundColor Yellow
    ollama pull $MODEL
    Write-Host "✅  Model '$MODEL' ready" -ForegroundColor Green
}

# ── 6. Launch ──────────────────────────────────────────────────────────────
Write-Host ""
Write-Host "🎉  Launching Event Promoter…" -ForegroundColor Green
Write-Host ""
python main.py
