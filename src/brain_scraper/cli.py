"""CLI: python -m brain_scraper <login|simulated|submitted> ...

Vi du:
  python -m brain_scraper login
  python -m brain_scraper login --force
  python -m brain_scraper simulated -n 500          # 500 alpha simulate moi nhat
  python -m brain_scraper submitted -n 100          # 100 alpha submit moi nhat
  python -m brain_scraper submitted --all           # tat ca alpha da submit
  python -m brain_scraper submitted --all --yearly
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from .alpha_scraper import StopRequested
from .auth import login
from .client import BrainClient
from .config import BrainConfig
from .latest_scraper import LatestAlphaScraper


def _load_env(root: Path) -> None:
    try:
        from dotenv import load_dotenv

        load_dotenv(root / ".env", override=False)
    except Exception:  # noqa: BLE001
        pass


def _log(msg: str) -> None:
    print(msg, flush=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="brain_scraper", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=".", help="thu muc goc (.env, .cache, scrap/)")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_login = sub.add_parser("login", help="dang nhap (consultant: quet mat Persona)")
    p_login.add_argument("--force", action="store_true", help="bo cookie cu, dang nhap lai")
    p_login.add_argument("--timeout", type=float, default=300, help="giay cho quet mat")

    for name, hlp in (("simulated", "cao N alpha da simulate moi nhat"),
                      ("submitted", "cao N alpha da submit moi nhat")):
        p = sub.add_parser(name, help=hlp)
        p.add_argument("-n", "--count", type=int, default=500, help="so alpha moi nhat")
        if name == "submitted":
            p.add_argument("--all", action="store_true", help="cao tat ca alpha da submit")
        p.add_argument("--yearly", action="store_true", help="lay them yearly stats (cham)")

    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    root = Path(args.root).resolve()
    _load_env(root)
    config = BrainConfig.from_env()
    if not Path(config.session_path).is_absolute():
        config.session_path = str(root / config.session_path)
    client = BrainClient(config)

    if args.cmd == "login":
        login(client, force=args.force, persona_timeout_seconds=args.timeout)
        me = client.probe_self()
        _log(f"Login OK: {me.get('id') or me.get('username') or me}")
        _log(f"Cookie luu tai: {client.session_path}")
        return 0

    login(client)

    limit = None if getattr(args, "all", False) else args.count
    scraper = LatestAlphaScraper(client, root_dir=root, log=_log,
                                 reauth_callback=lambda: login(client),
                                 fetch_yearly_stats=args.yearly)
    try:
        m = scraper.scrape_latest(args.cmd, limit)
    except (KeyboardInterrupt, StopRequested):
        _log("Da dung.")
        if scraper.last_output.get("partial"):
            _log(f"Phan da cao: {scraper.last_output['csv']}")
        return 130
    _log(f"Xong: {m['count']} alpha -> {m['output_csv']}")
    _log(f"Raw JSONL: {m['output_jsonl']}")
    return 0
