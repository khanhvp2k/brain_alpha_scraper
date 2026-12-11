"""Cao danh sach alpha da submit cua tai khoan BRAIN ra JSON + CSV."""

from __future__ import annotations

import csv
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from .client import BrainClient

SUBMITTED_ROW_FIELDS = [
    "alpha_id",
    "expression",
    "region",
    "universe",
    "delay",
    "status",
    "date_submitted",
    "sharpe",
    "fitness",
    "turnover",
    "returns",
    "margin",
]


class SubmittedAlphaScraper:
    """Wrap BrainClient.get_submitted_alphas() va ghi file.

    status:
      "ACTIVE" (mac dinh)  -> alpha dang active tren BRAIN
      None                 -> khong loc status
    stage: "IS" hoac "OS" -> lay metric tu nhanh nao.
    """

    def __init__(
        self,
        client: BrainClient,
        *,
        root_dir: str | Path = ".",
        log: Optional[Callable[[str], None]] = None,
    ):
        self.client = client
        self.root_dir = Path(root_dir)
        self.log = log or (lambda _m: None)

    def output_dir(self) -> Path:
        return self.root_dir / "scrap" / "submitted"

    def scrape(
        self,
        *,
        status: Optional[str] = "ACTIVE",
        stage: str = "IS",
        page_limit: int = 100,
        max_rows: Optional[int] = None,
        progress: Optional[Callable[[int, Optional[int]], None]] = None,
    ) -> dict[str, Any]:
        label = (status or "ALL").upper()
        self.log(f"Fetching submitted alphas status={label} stage={stage.upper()}")
        rows = self.client.get_submitted_alphas(
            limit=page_limit, status=status, stage=stage,
            max_rows=max_rows, progress=progress,
        )
        out_dir = self.output_dir()
        out_dir.mkdir(parents=True, exist_ok=True)
        stem = f"submitted_{label}_{stage.upper()}"
        out_json = out_dir / f"{stem}.json"
        out_csv = out_dir / f"{stem}.csv"

        payload = {
            "status": status,
            "stage": stage.upper(),
            "count": len(rows),
            "scraped_at": datetime.now(timezone.utc).isoformat(),
            "rows": rows,
        }
        _write_atomic(out_json, lambda f: json.dump(payload, f, ensure_ascii=False, indent=2))

        def write_csv(f):
            w = csv.DictWriter(f, fieldnames=SUBMITTED_ROW_FIELDS, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)

        _write_atomic(out_csv, write_csv, newline="")
        self.log(f"Wrote {len(rows)} rows -> {out_json} / {out_csv}")
        return {"count": len(rows), "output_json": str(out_json), "output_csv": str(out_csv), "rows": rows}


def _write_atomic(path: Path, writer: Callable[[Any], None], newline: Optional[str] = None) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline=newline) as f:
        writer(f)
    os.replace(tmp, path)
