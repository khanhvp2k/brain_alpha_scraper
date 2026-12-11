"""CLI: python -m brain_scraper <login|simulated|submitted> ...

Vi du:
  python -m brain_scraper login
  python -m brain_scraper login --force
  python -m brain_scraper simulated --region USA --universe TOP3000 --from 2026-11-01 --to 2026-12-07
  python -m brain_scraper simulated --region CHN --universe TOP2000U --from 2026-11-01 --to 2026-12-07 --yearly
  python -m brain_scraper submitted                 # status ACTIVE
  python -m brain_scraper submitted --status ALL --stage OS
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, timedelta
from pathlib import Path

from .alpha_scraper import AlphaScrapeProfile, BrainAlphaScraper, StopRequested
from .auth import login
from .client import BrainClient
from .config import BrainConfig
from .submitted_scraper import SubmittedAlphaScraper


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

    today = date.today()
    p_sim = sub.add_parser("simulated", help="cao alpha da simulate")
    p_sim.add_argument("--region", default="USA")
    p_sim.add_argument("--universe", default="TOP3000")
    p_sim.add_argument("--from", dest="date_from", default=(today - timedelta(days=30)).isoformat())
    p_sim.add_argument("--to", dest="date_to", default=today.isoformat())
    p_sim.add_argument("--max", type=int, default=0, help="so luong toi da (0 = tat ca)")
    p_sim.add_argument("--yearly", action="store_true", help="lay them yearly stats (cham hon)")

    p_sub = sub.add_parser("submitted", help="cao alpha da submit")
    p_sub.add_argument("--status", default="ACTIVE", help="ACTIVE | ALL | status khac")
    p_sub.add_argument("--stage", default="IS", choices=["IS", "OS", "is", "os"])
    p_sub.add_argument("--page-limit", type=int, default=100)
    p_sub.add_argument("--max", type=int, default=0, help="so luong toi da (0 = tat ca)")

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

    if args.cmd == "simulated":
        profile = AlphaScrapeProfile.from_values(
            region=args.region, universe=args.universe,
            date_from=args.date_from, date_to=args.date_to,
        )
        scraper = BrainAlphaScraper(client, root_dir=root, log=_log,
                                    reauth_callback=lambda: login(client),
                                    fetch_yearly_stats=args.yearly, max_rows=args.max or None)
        try:
            m = scraper.scrape_profile(profile)
        except (KeyboardInterrupt, StopRequested):
            _log("Da dung.")
            return 130
        _log(f"Xong: {m['count']} alpha -> {m['output_csv']}")
        return 0

    if args.cmd == "submitted":
        status = None if str(args.status).upper() == "ALL" else args.status.upper()
        m = SubmittedAlphaScraper(client, root_dir=root, log=_log).scrape(
            status=status, stage=args.stage, page_limit=args.page_limit, max_rows=args.max or None)
        _log(f"Xong: {m['count']} alpha -> {m['output_csv']}")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
