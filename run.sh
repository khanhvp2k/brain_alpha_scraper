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
    "$PY" -c "import streamlit, pandas, qrcode, PIL" 2>/dev/null || { echo "[setup] Cai thu vien GUI ..."; "$PY" -m pip install -q -e ".[qr,gui]"; }
    exec "$PY" -m streamlit run gui_app.py --server.address localhost --browser.gatherUsageStats false
  fi
  if [ "$1" = "dump" ]; then shift; exec "$PY" scripts/dump_raw_alphas.py "$@"; fi
  exec "$PY" -m brain_scraper "$@"
fi
echo "1) Login (consultant quet mat)"
echo "2) Cao alpha da simulate"
echo "3) Cao alpha da submit (ACTIVE)"
echo "4) Cao alpha da submit (ALL)"
echo "5) Dump raw toan bo alpha"
read -rp "Chon: " C
case "$C" in
  1) exec "$PY" -m brain_scraper login ;;
  2) read -rp "Region [USA]: " R; read -rp "Universe [TOP3000]: " U
     read -rp "Tu ngay YYYY-MM-DD [30 ngay truoc]: " F; read -rp "Den ngay [hom nay]: " T
     A=(); [ -n "$R" ] && A+=(--region "$R"); [ -n "$U" ] && A+=(--universe "$U")
     [ -n "$F" ] && A+=(--from "$F"); [ -n "$T" ] && A+=(--to "$T")
     exec "$PY" -m brain_scraper simulated "${A[@]}" ;;
  3) exec "$PY" -m brain_scraper submitted ;;
  4) exec "$PY" -m brain_scraper submitted --status ALL ;;
  5) exec "$PY" scripts/dump_raw_alphas.py ;;
  *) echo "Lua chon khong hop le"; exit 1 ;;
esac
