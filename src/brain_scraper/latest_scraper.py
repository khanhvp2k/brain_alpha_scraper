"""Cao N alpha MOI NHAT (da simulate hoac da submit), luu day du thong tin.

- Khong can chon region/universe/ngay: lay tat ca, sap xep moi nhat truoc.
- Luu 2 file:
    <stem>.jsonl : moi dong = payload JSON NGUYEN VEN tu /users/self/alphas
    <stem>.csv   : trai phang moi truong (settings.*, is.*, os.*, check.<NAME>.*,
                   classifications, tags, ...) + cac cot tong hop cua BrainAlphaScraper
- Ghi dan trong luc cao: <stem>.partial.jsonl (moi alpha 1 dong, flush ngay) va
  <stem>.partial.csv (cap nhat moi 200 alpha). Bi ngat -> giu lai file .partial.*;
  xong -> ghi file chinh thuc va xoa file .partial.*.
- Vuot gioi han offset 1000 cua BRAIN bang cach phan trang theo con tro dateCreated.
"""

from __future__ import annotations

import csv
import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from .alpha_scraper import BRAIN_ALPHA_MAX_OFFSET, BrainAlphaScraper
from .client import BrainClient

# Alpha "da submit" tren BRAIN co status khac UNSUBMITTED.
SUBMITTED_STATUSES = ("ACTIVE", "DECOMMISSIONED")
SIMULATED_STATUS = "UNSUBMITTED"

LEAD_COLUMNS = [
    "alpha_id", "status", "date_created", "date_submitted", "expression",
    "region", "universe", "delay", "neutralization",
    "sharpe", "fitness", "turnover", "returns", "drawdown", "margin",
    "long_count", "short_count",
]

ProgressFn = Callable[[int, Optional[int]], None]


def _parse_dt(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _fmt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def flatten_alpha(alpha: dict[str, Any]) -> dict[str, Any]:
    """Trai phang 1 payload alpha thanh dict cot -> gia tri (khong mat truong nao)."""
    out: dict[str, Any] = {}

    def walk(obj: Any, prefix: str) -> None:
        if isinstance(obj, dict):
            if not obj and prefix:
                out[prefix] = ""
            for k, v in obj.items():
                walk(v, f"{prefix}.{k}" if prefix else str(k))
            return
        if isinstance(obj, list):
            if prefix.endswith("checks"):
                for chk in obj:
                    if isinstance(chk, dict) and chk.get("name"):
                        base = f"{prefix}.{chk['name']}"
                        for ck, cv in chk.items():
                            if ck != "name":
                                out[f"{base}.{ck}"] = (
                                    json.dumps(cv, ensure_ascii=False) if isinstance(cv, (dict, list)) else cv
                                )
                return
            if all(not isinstance(x, (dict, list)) for x in obj):
                out[prefix] = "|".join("" if x is None else str(x) for x in obj)
            else:
                out[prefix] = json.dumps(obj, ensure_ascii=False)
            return
        out[prefix] = obj

    walk(alpha, "")
    return out


class LatestAlphaScraper(BrainAlphaScraper):
    """kind = "simulated" | "submitted". max_rows=None -> lay tat ca."""

    def __init__(self, client: BrainClient, *, root_dir: str | Path = ".", **kw: Any):
        super().__init__(client, root_dir=root_dir, **kw)
        # Duong dan file cua lan chay gan nhat (partial=True neu bi ngat).
        self.last_output: dict[str, Any] = {}

    # ------------------------------------------------------------------ #
    def scrape_latest(
        self,
        kind: str,
        max_rows: Optional[int],
        *,
        stop_event: Optional[threading.Event] = None,
        on_progress: Optional[ProgressFn] = None,
    ) -> dict[str, Any]:
        kind = kind.lower()
        if kind not in {"simulated", "submitted"}:
            raise ValueError("kind phai la 'simulated' hoac 'submitted'")
        if not getattr(self.client, "authenticated", False):
            (self.reauth_callback or self.client.authenticate)()

        statuses = (SIMULATED_STATUS,) if kind == "simulated" else SUBMITTED_STATUSES
        totals: dict[str, int] = {}
        collected: dict[str, dict[str, Any]] = {}
        rows: list[dict[str, Any]] = []

        # Duong dan file xac dinh ngay tu dau de ghi dan trong luc cao.
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        label = f"{max_rows}" if max_rows else "all"
        out_dir = self.root_dir / "scrap" / kind
        out_dir.mkdir(parents=True, exist_ok=True)
        stem = f"{kind}_latest_{label}_{stamp}"
        out_jsonl = out_dir / f"{stem}.jsonl"
        out_csv = out_dir / f"{stem}.csv"
        part_jsonl = out_dir / f"{stem}.partial.jsonl"
        part_csv = out_dir / f"{stem}.partial.csv"
        self.last_output = {"jsonl": str(part_jsonl), "csv": str(part_csv), "partial": True}

        def report() -> None:
            if on_progress:
                total = sum(totals.values()) if totals else None
                if max_rows and (total is None or total > max_rows):
                    total = max_rows
                on_progress(min(len(collected), max_rows or len(collected)), total)

        def save_partial_csv() -> None:
            done = {str(r.get("alpha_id")): r for r in rows}
            snap = [done.get(aid) or self._detail_row(a, None) for aid, a in collected.items()]
            self._write_wide_csv(part_csv, snap)

        sort_key = "dateSubmitted" if kind == "submitted" else "dateCreated"
        jf = open(part_jsonl, "a", encoding="utf-8")
        try:
            # 1) Lay danh sach: moi alpha ghi ngay vao .partial.jsonl
            for status in statuses:
                for alpha in self._iter_status(status, max_rows, totals, stop_event):
                    aid = str(alpha.get("id") or "")
                    if aid and aid not in collected:
                        collected[aid] = alpha
                        jf.write(json.dumps(alpha, ensure_ascii=False) + "\n")
                        jf.flush()
                        if len(collected) % self.CHECKPOINT_EVERY == 0:
                            save_partial_csv()
                    report()

            raws = sorted(
                collected.values(),
                key=lambda a: str(a.get(sort_key) or a.get("dateCreated") or ""),
                reverse=True,
            )
            if max_rows:
                raws = raws[:max_rows]

            # 2) Dung bang chi tiet (+ yearly stats neu chon)
            for i, alpha in enumerate(raws):
                self._raise_if_stopped(stop_event)
                yearly = None
                if self.fetch_yearly_stats and alpha.get("id"):
                    yearly = self.client._get_yearly_aggregates(str(alpha["id"]))
                    self.log(f"Yearly stats {i + 1}/{len(raws)}")
                rows.append(self._detail_row(alpha, yearly))
                if self.fetch_yearly_stats and (i + 1) % self.CHECKPOINT_EVERY == 0:
                    save_partial_csv()
        except BaseException:
            # Bi ngat / loi: van luu phan da lay duoc ra .partial.*
            jf.close()
            if collected:
                save_partial_csv()
                self.log(f"Bi ngat - da luu {len(collected)} alpha vao {part_csv} va {part_jsonl}")
            raise
        jf.close()

        # 3) Hoan tat: ghi file chinh thuc (da sap xep), xoa file partial
        self._write_jsonl(out_jsonl, raws)
        self._write_wide_csv(out_csv, rows)
        for f in (part_jsonl, part_csv):
            try:
                f.unlink()
            except OSError:
                pass
        self.last_output = {"jsonl": str(out_jsonl), "csv": str(out_csv), "partial": False}
        self.log(f"Saved {len(rows)} alphas -> {out_csv}")
        return {
            "kind": kind,
            "count": len(rows),
            "output_jsonl": str(out_jsonl),
            "output_csv": str(out_csv),
            "rows": rows,
        }

    CHECKPOINT_EVERY = 200

    def _detail_row(self, alpha: dict[str, Any], yearly: Optional[dict[str, Any]]) -> dict[str, Any]:
        summary = self._row_from_alpha(alpha)
        summary["date_submitted"] = alpha.get("dateSubmitted")
        if yearly:
            summary.update(yearly)
        return {**summary, **flatten_alpha(alpha)}

    # ------------------------------------------------------------------ #
    def _iter_status(
        self,
        status: str,
        max_rows: Optional[int],
        totals: dict[str, int],
        stop_event: Optional[threading.Event],
    ) -> Iterable[dict[str, Any]]:
        """Moi nhat truoc; khi cham tran offset thi doi con tro dateCreated<."""
        seen: set[str] = set()
        cursor: Optional[datetime] = None
        produced = 0
        while True:
            offset = 0
            oldest: Optional[datetime] = None
            new_in_window = 0
            while True:
                self._raise_if_stopped(stop_event)
                params: list[tuple[str, Any]] = [
                    ("limit", self.limit),
                    ("offset", offset),
                    ("status", status),
                    ("order", "-dateCreated"),
                    ("hidden", "false"),
                ]
                if cursor is not None:
                    params.append(("dateCreated<", _fmt(cursor)))
                data = self._get_json("/users/self/alphas", params=params, stop_event=stop_event)
                results = (data or {}).get("results") or []
                if status not in totals:
                    totals[status] = int((data or {}).get("count") or 0)
                for alpha in results:
                    if not isinstance(alpha, dict):
                        continue
                    aid = str(alpha.get("id") or "")
                    created = _parse_dt(alpha.get("dateCreated"))
                    if created and (oldest is None or created < oldest):
                        oldest = created
                    if not aid or aid in seen:
                        continue
                    seen.add(aid)
                    new_in_window += 1
                    produced += 1
                    yield alpha
                    if max_rows and produced >= max_rows:
                        return
                self.log(f"[{status}] lay {produced} alpha (offset={offset})")
                offset += len(results)
                if len(results) < self.limit:
                    return  # het du lieu
                if offset + self.limit > self.max_offset + self.limit:
                    break  # cham tran offset -> doi con tro
            if oldest is None or new_in_window == 0:
                return
            # +1s de khong bo sot alpha cung giay; trung lap da loc bang `seen`.
            cursor = oldest + timedelta(seconds=1)

    # ------------------------------------------------------------------ #
    @staticmethod
    def _write_jsonl(path: Path, raws: list[dict[str, Any]]) -> None:
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            for a in raws:
                f.write(json.dumps(a, ensure_ascii=False) + "\n")
        os.replace(tmp, path)

    @staticmethod
    def _write_wide_csv(path: Path, rows: list[dict[str, Any]]) -> None:
        cols: list[str] = [c for c in LEAD_COLUMNS]
        seen = set(cols)
        for r in rows:
            for k in r:
                if k not in seen:
                    seen.add(k)
                    cols.append(k)
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        os.replace(tmp, path)


__all__ = ["LatestAlphaScraper", "flatten_alpha", "BRAIN_ALPHA_MAX_OFFSET"]
