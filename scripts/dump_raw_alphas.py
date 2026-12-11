#!/usr/bin/env python3
"""Dump TOAN BO alpha cua tai khoan Brain ra JSONL *raw*, khong project field.

Muc dich: phuc vu bao cao docs/reports/alpha-generation/2026-08-14-alpha-pool-diagnosis.md.

Vi sao khong dung BrainClient.get_submitted_alphas():
  1. Ham do mac dinh status="ACTIVE" -> loc mat dung nhom alpha can de tra loi
     cau hoi "Signals 211 -> 43" (muc 14.2 cua bao cao).
  2. Ham do chi lay MOT stage (is HOAC os). Phan tich C can ca hai tren cung mot dong.
  3. Ham do project mat: neutralization, decay, truncation, drawdown,
     longCount/shortCount, dateSubmitted, classifications, type, pyramids.

Nguyen tac cua script nay: GHI RAW, KHONG PROJECT. Fetch lai 400+ alpha la dat;
project som la tu khoa minh vao gia dinh hien tai. Project thanh bang lam sau, offline.

Chay:
    python scripts/dump_submitted_alphas.py
    python scripts/dump_submitted_alphas.py --out data/alpha_dump --page-limit 100
    python scripts/dump_submitted_alphas.py --probe-only     # chi dem, khong tai

Dau ra (mac dinh vao data/alpha_dump/):
    alphas_raw.jsonl      1 dong = 1 row JSON nguyen ven tu API
    dump_manifest.json    counts theo status/quarter/pool, schema keys, ket qua probe
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

# gui_app.py goi load_dotenv() luc khoi dong nen chay qua GUI thi credentials co san.
# Chay tu terminal thi phai tu nap .env, khong thi BrainConfig.from_env() se rong.
try:
    from dotenv import load_dotenv

    load_dotenv(REPO_ROOT / ".env", override=False)
except Exception:  # noqa: BLE001 - thieu dotenv van chay duoc neu da co cookie
    pass

from brain_scraper.client import BrainClient  # noqa: E402
from brain_scraper.config import BrainConfig  # noqa: E402

# Cac gia tri status ung vien de probe. Khong biet chac enum cua WQ nen probe rong
# roi doc ket qua; loi 400/404 duoc nuot va ghi lai trong manifest.
CANDIDATE_STATUSES = [
    "ACTIVE",
    "UNSUBMITTED",
    "DECOMMISSIONED",
    "EXPIRED",
    "INACTIVE",
    "ARCHIVED",
    "HIDDEN",
    "IS",
    "OS",
]


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------- #
# Fetch
# --------------------------------------------------------------------------- #


def _get_json(client: BrainClient, url: str) -> tuple[int, Any]:
    resp = client._request_with_retry("GET", url)
    try:
        payload = resp.json()
    except Exception:
        payload = None
    return resp.status_code, payload


def probe_count(client: BrainClient, path: str, status: str | None) -> dict[str, Any]:
    """Goi 1 request limit=1 chi de doc truong `count`. Rat re."""
    query: dict[str, Any] = {"limit": 1, "offset": 0}
    if status:
        query["status"] = status
    url = f"{client.base_url}{path}?{urllib.parse.urlencode(query)}"
    try:
        code, payload = _get_json(client, url)
    except Exception as exc:  # noqa: BLE001 - probe khong duoc lam sap script
        return {"status": status, "http": None, "count": None, "error": repr(exc)[:200]}
    count = payload.get("count") if isinstance(payload, dict) else None
    return {"status": status, "http": code, "count": count, "error": None}


def fetch_all_rows(
    client: BrainClient,
    path: str,
    *,
    page_limit: int,
    status: str | None,
    max_pages: int,
) -> list[dict[str, Any]]:
    """Phan trang toan bo endpoint, tra ve list row JSON NGUYEN VEN."""
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    offset = 0
    expected: int | None = None

    for page in range(max_pages):
        query: dict[str, Any] = {
            "limit": page_limit,
            "offset": offset,
            "order": "-dateCreated",
        }
        if status:
            query["status"] = status
        url = f"{client.base_url}{path}?{urllib.parse.urlencode(query)}"
        code, payload = _get_json(client, url)
        if code >= 400:
            log(f"  ! HTTP {code} tai offset={offset}, dung phan trang")
            break

        raw = payload.get("results") if isinstance(payload, dict) else payload
        if not isinstance(raw, list):
            raw = []
        if expected is None and isinstance(payload, dict):
            expected = payload.get("count")
            if isinstance(expected, int):
                log(f"  API bao count = {expected}")

        new = 0
        for row in raw:
            if not isinstance(row, dict):
                continue
            key = str(row.get("id") or row.get("alphaId") or "")
            if key and key in seen:
                continue  # trang bi lech do order khong on dinh
            if key:
                seen.add(key)
            rows.append(row)
            new += 1

        log(f"  page {page + 1}: nhan {len(raw)} row, moi {new}, tong {len(rows)}")

        if not raw:
            break
        offset += len(raw)
        if isinstance(expected, int) and offset >= expected:
            break
        if len(raw) < page_limit:
            break
    else:
        log(f"  ! Cham tran max_pages={max_pages} — co the con thieu du lieu")

    return rows


# --------------------------------------------------------------------------- #
# Schema discovery + summary
# --------------------------------------------------------------------------- #


def walk_keys(obj: Any, prefix: str = "") -> Iterable[str]:
    """Liet ke duong dan dotted cua moi field co gia tri non-null."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else str(k)
            if v is None:
                continue
            if isinstance(v, dict):
                yield from walk_keys(v, path)
            elif isinstance(v, list):
                yield f"{path}[]"
                for item in v[:1]:
                    yield from walk_keys(item, f"{path}[]")
            else:
                yield path


def quarter_of(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return "UNKNOWN"
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return "UNKNOWN"
    return f"{dt.year}Q{(dt.month - 1) // 3 + 1}"


def pool_tags(row: dict[str, Any]) -> list[str]:
    """classifications co the la list[str] hoac list[dict]. Xu ly ca hai."""
    raw = row.get("classifications")
    if not isinstance(raw, list):
        return ["NONE"]
    out: list[str] = []
    for item in raw:
        if isinstance(item, dict):
            out.append(str(item.get("id") or item.get("name") or item))
        else:
            out.append(str(item))
    return out or ["NONE"]


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_status: Counter[str] = Counter()
    by_quarter_status: dict[str, Counter[str]] = defaultdict(Counter)
    by_pool: Counter[str] = Counter()
    by_region: Counter[str] = Counter()
    by_type: Counter[str] = Counter()
    schema: Counter[str] = Counter()
    has_os = 0
    has_is = 0

    for row in rows:
        status = str(row.get("status") or "UNKNOWN")
        created = row.get("dateCreated") or row.get("dateSubmitted")
        by_status[status] += 1
        by_quarter_status[quarter_of(created)][status] += 1
        by_type[str(row.get("type") or "UNKNOWN")] += 1
        settings = row.get("settings") if isinstance(row.get("settings"), dict) else {}
        by_region[str(settings.get("region") or "UNKNOWN")] += 1
        for tag in pool_tags(row):
            by_pool[tag] += 1
        is_blk = row.get("is") if isinstance(row.get("is"), dict) else {}
        os_blk = row.get("os") if isinstance(row.get("os"), dict) else {}
        if is_blk.get("sharpe") is not None:
            has_is += 1
        if os_blk.get("sharpe") is not None:
            has_os += 1
        for key in set(walk_keys(row)):
            schema[key] += 1

    return {
        "n_rows": len(rows),
        "n_with_is_sharpe": has_is,
        "n_with_os_sharpe": has_os,
        "by_status": dict(by_status.most_common()),
        "by_type": dict(by_type.most_common()),
        "by_region": dict(by_region.most_common()),
        "by_classification": dict(by_pool.most_common()),
        "by_quarter_status": {
            q: dict(c.most_common()) for q, c in sorted(by_quarter_status.items())
        },
        "schema_keys": dict(sorted(schema.items())),
    }


def print_summary(s: dict[str, Any]) -> None:
    log("")
    log("=" * 68)
    log(f"TONG: {s['n_rows']} alpha")
    log(f"  co is.sharpe : {s['n_with_is_sharpe']}")
    log(f"  co os.sharpe : {s['n_with_os_sharpe']}   <- co nay quyet dinh Phan tich C")
    log("")
    log("--- Theo status (tra loi truc tiep cau hoi Signals 211 -> 43) ---")
    for k, v in s["by_status"].items():
        log(f"  {k:<20} {v:>6}")
    log("")
    log("--- Theo type (REGULAR vs SUPER, muc 14.5) ---")
    for k, v in s["by_type"].items():
        log(f"  {k:<20} {v:>6}")
    log("")
    log("--- Theo classification / pool (muc 14.3, Phan tich E) ---")
    for k, v in list(s["by_classification"].items())[:20]:
        log(f"  {k:<28} {v:>6}")
    log("")
    log("--- Theo quy x status ---")
    for q, counts in s["by_quarter_status"].items():
        parts = ", ".join(f"{k}={v}" for k, v in counts.items())
        log(f"  {q:<10} {parts}")
    log("=" * 68)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="data/alpha_dump", help="thu muc dau ra")
    ap.add_argument("--page-limit", type=int, default=100, help="so row moi trang")
    ap.add_argument("--max-pages", type=int, default=500, help="chan an toan")
    ap.add_argument("--status", default=None, help="loc theo status (mac dinh: KHONG loc)")
    ap.add_argument("--probe-only", action="store_true", help="chi dem count, khong tai row")
    ap.add_argument("--skip-superalpha", action="store_true")
    args = ap.parse_args()

    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = REPO_ROOT / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    # Uu tien cookie da luu (.cache/brain_session.json) — khong POST credentials,
    # nen khong tao Persona inquiry moi. Chi fallback sang authenticate() khi
    # cookie het han VA co san username/password.
    client = BrainClient(BrainConfig.from_env())
    log("Thu khoi phuc session tu cookie da luu...")
    client.restore_authenticated_session(force=True)
    if not client.authenticated:
        if client.username and client.password:
            log("Cookie het han. Dang dang nhap bang credentials...")
            client.authenticate()
        else:
            log("")
            log("CHUA AUTH va khong co credentials.")
            log(f"  session_path = {client.session_path}")
            log("  Cach 1: chay `python -m brain_scraper login` -> chay lai script.")
            log("  Cach 2: dat BRAIN_API_USERNAME / BRAIN_API_PASSWORD trong .env o repo root.")
            return 1
    log(f"Auth OK. base_url = {client.base_url}")

    manifest: dict[str, Any] = {
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "base_url": client.base_url,
        "args": vars(args),
    }

    # --- Probe: dem theo tung status, va dem khong loc -----------------------
    log("")
    log("Probe count theo tung status (moi cai 1 request):")
    probes = [probe_count(client, "/users/self/alphas", None)]
    log(f"  (khong loc status)   count = {probes[0]['count']}   http={probes[0]['http']}")
    for st in CANDIDATE_STATUSES:
        p = probe_count(client, "/users/self/alphas", st)
        probes.append(p)
        note = f"http={p['http']}" if p["error"] is None else "LOI"
        log(f"  status={st:<16} count = {p['count']}   {note}")
    manifest["status_probes"] = probes

    unfiltered = probes[0]["count"]
    per_status = sum(p["count"] for p in probes[1:] if isinstance(p["count"], int))
    if isinstance(unfiltered, int):
        log("")
        log(f"  KIEM TRA: khong-loc={unfiltered} vs tong-cac-status={per_status}")
        if per_status > unfiltered:
            log("  => Endpoint KHONG loc van co default an. Phai fetch tung status rieng.")
        elif per_status < unfiltered:
            log("  => Con status ngoai danh sach probe. Xem by_status trong ket qua dump.")

    # --- Probe SuperAlpha ---------------------------------------------------
    if not args.skip_superalpha:
        log("")
        log("Probe endpoint SuperAlpha (muc 14.5 cua bao cao):")
        for path in ("/users/self/superalphas", "/users/self/super-alphas"):
            p = probe_count(client, path, None)
            p["path"] = path
            manifest.setdefault("superalpha_probes", []).append(p)
            log(f"  {path:<30} http={p['http']} count={p['count']}")

    if args.probe_only:
        (out_dir / "dump_manifest.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        log(f"\nProbe-only. Da ghi {out_dir / 'dump_manifest.json'}")
        return 0

    # --- Fetch that ---------------------------------------------------------
    log("")
    log("Tai toan bo alpha (raw, khong project)...")
    rows = fetch_all_rows(
        client,
        "/users/self/alphas",
        page_limit=args.page_limit,
        status=args.status,
        max_pages=args.max_pages,
    )

    # Neu endpoint khong-loc bi thieu so voi tong per-status, quet bu tung status.
    if args.status is None and isinstance(unfiltered, int) and per_status > unfiltered:
        seen = {str(r.get("id") or "") for r in rows}
        for p in probes[1:]:
            st = p["status"]
            if not isinstance(p["count"], int) or p["count"] == 0:
                continue
            log(f"  quet bu status={st}...")
            extra = fetch_all_rows(
                client,
                "/users/self/alphas",
                page_limit=args.page_limit,
                status=st,
                max_pages=args.max_pages,
            )
            added = 0
            for r in extra:
                rid = str(r.get("id") or "")
                if rid and rid in seen:
                    continue
                if rid:
                    seen.add(rid)
                rows.append(r)
                added += 1
            log(f"    them {added} row moi (tong {len(rows)})")

    jsonl_path = out_dir / "alphas_raw.jsonl"
    with jsonl_path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    log(f"\nDa ghi {len(rows)} row -> {jsonl_path}")

    summary = summarize(rows)
    manifest["summary"] = summary
    if rows:
        manifest["sample_row"] = rows[0]
    (out_dir / "dump_manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    log(f"Da ghi manifest -> {out_dir / 'dump_manifest.json'}")

    print_summary(summary)
    log("")
    log("Buoc tiep: gui minh dump_manifest.json (nho, vai chuc KB).")
    log("KHONG can gui alphas_raw.jsonl.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
