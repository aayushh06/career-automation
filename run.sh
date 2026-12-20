#!/usr/bin/env bash
# One-click launcher: bootstraps the environment on first run, then runs main.py.
#   ./run.sh                         daily run (emails + LinkedIn)
#   ./run.sh fetch --limit 25        fetch & verify hiring email addresses (no sending)
#   ./run.sh --only-email --dry-run  preview AI-generated subjects & emails before sending
#   ./run.sh --dry-run               preview full run
#   ./run.sh --linkedin-count 20     override LinkedIn people count
#   ./run.sh ui | login | status | install-shortcut
set -e
cd "$(dirname "$(readlink -f "$0")")"

if [ ! -x .venv/bin/python ] || ! .venv/bin/python -c "import playwright" 2>/dev/null; then
  echo ">> First-time setup (creating virtualenv, installing dependencies)..."
  python3 -m venv --system-site-packages .venv
  .venv/bin/pip install --quiet -r requirements.txt
fi
if ! ls "$HOME"/.cache/ms-playwright/chromium-* >/dev/null 2>&1 && \
   ! ls "$HOME"/.cache/ms-playwright/chromium_headless_shell-* >/dev/null 2>&1; then
  echo ">> Downloading Chromium for Playwright..."
  .venv/bin/playwright install chromium
fi
if [ ! -f .env ]; then
  cp .env.example .env
  echo ">> Created .env - edit it with your Gmail address + App Password before live runs."
fi
exec .venv/bin/python main.py "$@"
