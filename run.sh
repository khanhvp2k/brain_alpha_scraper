#!/usr/bin/env bash
# brain_scraper launcher (macOS / Linux). Lan dau tu tao .venv va cai thu vien.
#   ./run.sh                -> menu
#   ./run.sh login | simulated ... | submitted ... | dump
set -euo pipefail
cd "$(dirname "$0")"
PY=.venv/bin/python
if [ ! -x "$PY" ]; then
  echo "[setup] Tao .venv ..."
  PYBIN=$(command -v python3 || command -v python) || { echo "Can Python 3.10+"; exit 1; }
  "$PYBIN" -m venv .venv
  "$PY" -m pip install -q --upgrade pip
  "$PY" -m pip install -q -e ".[qr]"
fi
if [ ! -f .env ]; then
  cp .env.example .env
  echo "[setup] Da tao .env - dien username/password vao $(pwd)/.env roi chay lai."
  exit 0
fi
if [ $# -gt 0 ]; then
  if [ "$1" = "gui" ]; then
    "$PY" -c "import streamlit, pandas, qrcode, PIL; v=tuple(int(x) for x in streamlit.__version__.split('.')[:2]); assert v>=(1,46)" 2>/dev/null || { echo "[setup] Cai/cap nhat thu vien GUI ..."; "$PY" -m pip install -q -e ".[qr,gui]"; }
    exec "$PY" -m streamlit run gui_app.py --server.address localhost --browser.gatherUsageStats false
  fi
  if [ "$1" = "dump" ]; then shift; exec "$PY" scripts/dump_raw_alphas.py "$@"; fi
  exec "$PY" -m brain_scraper "$@"
fi
echo "1) Login (consultant quet mat)"
echo "2) Cao N alpha da simulate moi nhat"
echo "3) Cao N alpha da submit moi nhat"
echo "4) Cao TAT CA alpha da submit"
echo "5) Mo GUI"
read -rp "Chon: " C
case "$C" in
  1) exec "$PY" -m brain_scraper login ;;
  2) read -rp "So luong [500]: " N; exec "$PY" -m brain_scraper simulated -n "${N:-500}" ;;
  3) read -rp "So luong [500]: " N; exec "$PY" -m brain_scraper submitted -n "${N:-500}" ;;
  4) exec "$PY" -m brain_scraper submitted --all ;;
  5) exec "$0" gui ;;
  *) echo "Lua chon khong hop le"; exit 1 ;;
esac
