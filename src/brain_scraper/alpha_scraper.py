"""Profile-aware WorldQuant Brain simulated-alpha scraper."""

from __future__ import annotations

import csv
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable

import requests

from .client import BrainClient


LogCallback = Callable[[str], None]
ProgressCallback = Callable[[dict[str, Any]], None]


# Brain accepts offset=1000 for /users/self/alphas but rejects the next page
# (offset=1050 with the default page size). Split dense date ranges before the
# result window is exhausted instead of losing the entire scrape at the end.
BRAIN_ALPHA_MAX_OFFSET = 1000


class StopRequested(RuntimeError):
    """Raised when the caller requests scraper shutdown."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_path_part(value: object) -> str:
    text = str(value or "").strip()
    text = re.sub(r"[^A-Za-z0-9_-]+", "_", text)
    return text.strip("_") or "UNKNOWN"


def _as_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


ALPHA_ROW_FIELDS = [
    "alpha_id",
    "expression",
    "region",
    "universe",
    "delay",
    "neutralization",
    "date_created",
    "status",
    "has_is",
    "sharpe",
    "fitness",
    "turnover",
    "returns",
    "drawdown",
    "margin",
    "long_count",
    "short_count",
    "concentrated_weight",
    "concentrated_weight_failed",
    "sub_universe_sharpe",
    "min_yearly_sharpe",
    "max_yearly_drawdown",
    "yearly_sharpe_std",
    "num_negative_years",
    "num_negative_yearly_fitness_years",
    "num_negative_yearly_metric_years",
    "recent_years_count",
    "recent_years_min_sharpe",
    "recent_years_min_fitness",
]


YEARLY_SENTINELS = {
    "min_yearly_sharpe": 999.0,
    "max_yearly_drawdown": 0.0,
    "yearly_sharpe_std": 0.0,
    "num_negative_years": 0.0,
    "num_negative_yearly_fitness_years": 0.0,
    "num_negative_yearly_metric_years": 0.0,
    "recent_years_count": 0.0,
    "recent_years_min_sharpe": 999.0,
    "recent_years_min_fitness": 999.0,
}


@dataclass(frozen=True)
class AlphaScrapeProfile:
    region: str
    universe: str
    date_from: str
    date_to: str

    @classmethod
    def from_values(
        cls,
        *,
        region: object,
        universe: object,
        date_from: object,
        date_to: object,
    ) -> "AlphaScrapeProfile":
        return cls(
            region=str(region or "USA").strip().upper(),
            universe=str(universe or "TOP3000").strip().upper(),
            date_from=_normalize_date(date_from),
            date_to=_normalize_date(date_to),
        )

    def iso_from(self) -> str:
        return f"{self.date_from}T00:00:00Z"

    def iso_to(self) -> str:
        return f"{self.date_to}T23:59:59Z"

    def output_dir(self, root_dir: str | Path) -> Path:
        return (
            Path(root_dir)
            / "scrap"
            / "alphas"
            / _safe_path_part(self.region)
            / _safe_path_part(self.universe)
        )

    def file_stem(self) -> str:
        return f"{self.date_from}_{self.date_to}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "region": self.region,
            "universe": self.universe,
            "date_from": self.date_from,
            "date_to": self.date_to,
        }

    def label(self) -> str:
        return f"{self.region}/{self.universe}/{self.date_from}..{self.date_to}"


def _normalize_date(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("Missing alpha scrape date")
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date().isoformat()
    except ValueError as exc:
        raise ValueError(f"Invalid alpha scrape date: {text!r}") from exc


def _format_brain_datetime(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class BrainAlphaScraper:
    """Scrape the authenticated user's simulated alphas into local files."""

    def __init__(
        self,
        client: BrainClient,
        *,
        root_dir: str | Path | None = None,
        timeout: int = 30,
        limit: int = 50,
        max_transient_retries: int = 3,
        sleeper: Callable[[float], None] = time.sleep,
        log: LogCallback | None = None,
        progress: ProgressCallback | None = None,
        reauth_callback: Callable[[], None] | None = None,
        fetch_yearly_stats: bool = False,
        max_offset: int = BRAIN_ALPHA_MAX_OFFSET,
        max_rows: int | None = None,
    ):
        self.client = client
        self.root_dir = Path(root_dir) if root_dir else Path(__file__).resolve().parents[2]
        self.timeout = timeout
        self.limit = limit
        self.max_transient_retries = max_transient_retries
        self.sleeper = sleeper
        self.log = log or (lambda _msg: None)
        self.progress = progress or (lambda _payload: None)
        self.reauth_callback = reauth_callback
        self.fetch_yearly_stats = fetch_yearly_stats
        self.max_offset = max(0, int(max_offset))
        # Gioi han so alpha cao (None/0 = khong gioi han). Lay moi nhat truoc.
        self.max_rows = int(max_rows) if max_rows else None

    def scrape(self, profile: AlphaScrapeProfile, *, stop_event: threading.Event | None = None) -> dict[str, Any]:
        return self.scrape_profile(profile, stop_event=stop_event)

    def scrape_profile(
        self,
        profile: AlphaScrapeProfile,
        *,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Paginate /users/self/alphas, write JSON and CSV, and return a manifest."""
        if not getattr(self.client, "authenticated", False):
            if self.reauth_callback:
                self.reauth_callback()
            else:
                self.client.authenticate()

        started_at = utc_now_iso()
        output_dir = profile.output_dir(self.root_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        output_json = output_dir / f"{profile.file_stem()}.json"
        output_csv = output_dir / f"{profile.file_stem()}.csv"

        self.log(f"Starting alpha scrape for {profile.label()}")
        self.log(f"Output JSON: {output_json}")
        self.log(f"Output CSV: {output_csv}")

        rows_by_id: dict[str, dict[str, Any]] = {}
        range_start = datetime.strptime(profile.iso_from(), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
        range_end = datetime.strptime(profile.iso_to(), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
        total = self._scrape_window(
            profile,
            range_start,
            range_end,
            rows_by_id,
            output_json,
            output_csv,
            stop_event=stop_event,
        )
        rows = sorted(
            rows_by_id.values(),
            key=lambda row: str(row.get("date_created") or ""),
            reverse=True,
        )
        if self.max_rows is not None:
            rows = rows[: self.max_rows]

        payload = {
            "profile": profile.to_dict(),
            "count": len(rows),
            "reported_total": total if total is not None else len(rows),
            "scraped_at": utc_now_iso(),
            "started_at": started_at,
            "rows": rows,
        }
        self._write_json_atomic(output_json, payload)
        self._write_csv_atomic(output_csv, rows)

        manifest = {
            "profile": profile.to_dict(),
            "output_json": str(output_json),
            "output_csv": str(output_csv),
            "count": len(rows),
            "reported_total": total if total is not None else len(rows),
            "status": "completed",
            "rows": rows,
        }
        self.log(f"Finished alpha scrape for {profile.label()}: {len(rows)} rows")
        return manifest

    def _scrape_window(
        self,
        profile: AlphaScrapeProfile,
        date_from: datetime,
        date_to: datetime,
        rows_by_id: dict[str, dict[str, Any]],
        output_json: Path,
        output_csv: Path,
        *,
        stop_event: threading.Event | None,
        reported_total: int | None = None,
    ) -> int:
        """Fetch one time window, recursively splitting windows too large for Brain."""
        offset = 0
        window_total: int | None = None
        progress_total = reported_total

        while True:
            self._raise_if_stopped(stop_event)
            if self._limit_reached(rows_by_id):
                break
            params = [
                ("limit", self.limit),
                ("offset", offset),
                ("settings.region", profile.region),
                ("settings.universe", profile.universe),
                ("dateCreated>", _format_brain_datetime(date_from)),
                ("dateCreated<", _format_brain_datetime(date_to)),
                ("hidden", "false"),
                ("order", "-dateCreated"),
            ]
            data = self._get_json("/users/self/alphas", params=params, stop_event=stop_event)
            if not isinstance(data, dict):
                raise RuntimeError("Unexpected /users/self/alphas response shape")

            raw_results = data.get("results") or []
            if not isinstance(raw_results, list):
                raise RuntimeError("Unexpected /users/self/alphas results shape")
            if window_total is None:
                window_total = _as_int(data.get("count"), default=0)
                progress_total = progress_total if progress_total is not None else window_total
                max_results = self.max_offset + self.limit
                if window_total > max_results:
                    if not self._can_split_window(date_from, date_to):
                        raise RuntimeError(
                            "Brain alpha result window exceeded for the smallest supported "
                            f"time range ({window_total} results)"
                        )
                    midpoint = date_from + (date_to - date_from) / 2
                    overlap = timedelta(seconds=1)
                    left_to = min(date_to, midpoint + overlap)
                    right_from = max(date_from, midpoint - overlap)
                    self.log(
                        "Brain result window too large "
                        f"({window_total} > {max_results}); splitting "
                        f"{_format_brain_datetime(date_from)}..{_format_brain_datetime(date_to)}"
                    )
                    self._scrape_window(
                        profile,
                        right_from,
                        date_to,
                        rows_by_id,
                        output_json,
                        output_csv,
                        stop_event=stop_event,
                        reported_total=progress_total,
                    )
                    self._scrape_window(
                        profile,
                        date_from,
                        left_to,
                        rows_by_id,
                        output_json,
                        output_csv,
                        stop_event=stop_event,
                        reported_total=progress_total,
                    )
                    return window_total

            if not raw_results:
                self._emit_progress(
                    profile, output_json, output_csv, list(rows_by_id.values()), progress_total or 0
                )
                break

            for alpha in raw_results:
                if not isinstance(alpha, dict):
                    continue
                row = self._row_from_alpha(alpha)
                if self.fetch_yearly_stats and row.get("alpha_id"):
                    row.update(self.client._get_yearly_aggregates(str(row["alpha_id"])))
                alpha_id = str(row.get("alpha_id") or "").strip()
                dedupe_key = alpha_id or json.dumps(row, sort_keys=True, default=str)
                rows_by_id[dedupe_key] = row
                if self._limit_reached(rows_by_id):
                    break

            self.log(
                f"Fetched {len(raw_results)} alphas from /users/self/alphas offset={offset} "
                f"window={_format_brain_datetime(date_from)}..{_format_brain_datetime(date_to)}"
            )
            self._emit_progress(
                profile, output_json, output_csv, list(rows_by_id.values()), progress_total or len(rows_by_id)
            )

            offset += len(raw_results)
            if len(raw_results) < self.limit:
                break
            if window_total is not None and offset >= window_total:
                break

        return window_total if window_total is not None else len(rows_by_id)

    def _limit_reached(self, rows_by_id: dict[str, Any]) -> bool:
        return self.max_rows is not None and len(rows_by_id) >= self.max_rows

    @staticmethod
    def _can_split_window(date_from: datetime, date_to: datetime) -> bool:
        return date_to - date_from > timedelta(seconds=2)

    def _row_from_alpha(self, alpha: dict[str, Any]) -> dict[str, Any]:
        """Extract a flat metric row from one Brain alpha payload."""
        settings = alpha.get("settings") or {}
        is_payload = alpha.get("is")
        is_stats = is_payload if isinstance(is_payload, dict) else {}
        regular = alpha.get("regular") or {}
        row = {
            "alpha_id": alpha.get("id"),
            "expression": regular.get("code") or "",
            "region": settings.get("region", ""),
            "universe": settings.get("universe", ""),
            "delay": settings.get("delay"),
            "neutralization": settings.get("neutralization"),
            "date_created": alpha.get("dateCreated"),
            "status": alpha.get("status"),
            "has_is": int(bool(is_stats)),
            "sharpe": _as_float(is_stats.get("sharpe")),
            "fitness": _as_float(is_stats.get("fitness")),
            "turnover": _as_float(is_stats.get("turnover")),
            "returns": _as_float(is_stats.get("returns")),
            "drawdown": _as_float(is_stats.get("drawdown")),
            "margin": _as_float(is_stats.get("margin")),
            "long_count": _as_int(is_stats.get("longCount")),
            "short_count": _as_int(is_stats.get("shortCount")),
            "concentrated_weight": 0.0,
            "concentrated_weight_failed": 0,
            "sub_universe_sharpe": 0.0,
            "robust_universe_sharpe": -999.0,
            **YEARLY_SENTINELS,
        }
        checks = (is_stats.get("checks") or []) + (alpha.get("checks") or [])
        for check in checks:
            if not isinstance(check, dict):
                continue
            name = (check.get("name") or "").upper()
            value = check.get("value")
            result = (check.get("result") or "").upper()
            if name == "CONCENTRATED_WEIGHT":
                if result in {"FAIL", "ERROR"}:
                    row["concentrated_weight_failed"] = 1
                if value is not None:
                    row["concentrated_weight"] = _as_float(value)
            elif name == "LOW_SUB_UNIVERSE_SHARPE" and value is not None:
                row["sub_universe_sharpe"] = _as_float(value)
            elif "ROBUST" in name and "UNIVERSE" in name and "SHARPE" in name and value is not None:
                # name is already upper-cased above; match robust-universe Sharpe
                # defensively regardless of the exact Brain label.
                row["robust_universe_sharpe"] = _as_float(value)
        return row

    def _emit_progress(
        self,
        profile: AlphaScrapeProfile,
        output_json: Path,
        output_csv: Path,
        rows: list[dict[str, Any]],
        total: int,
    ) -> None:
        self.progress(
            {
                "profile": profile.to_dict(),
                "output_json": str(output_json),
                "output_csv": str(output_csv),
                "fetched": len(rows),
                "total": total,
                "rows": list(rows),
            }
        )

    def _get_json(
        self,
        path: str,
        *,
        params: list[tuple[str, Any]] | dict[str, Any] | None = None,
        stop_event: threading.Event | None = None,
    ) -> Any:
        url = self._url(path)
        transient_attempt = 0
        while True:
            self._raise_if_stopped(stop_event)
            try:
                response = self.client.session.get(url, params=params, timeout=self.timeout)
            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                requests.exceptions.ChunkedEncodingError,
                requests.exceptions.SSLError,
            ) as exc:
                transient_attempt += 1
                if transient_attempt > self.max_transient_retries:
                    raise
                wait = min(5 * transient_attempt, 15)
                self.log(
                    f"Network error {exc.__class__.__name__}; retrying in {wait}s "
                    f"({transient_attempt}/{self.max_transient_retries})"
                )
                self._sleep(wait, stop_event)
                continue

            if response.status_code == 429:
                wait = self._retry_after_seconds(response) or 45
                self.log(f"429 rate limit from {path}; sleeping {wait}s")
                self._sleep(wait, stop_event)
                continue

            if response.status_code == 401:
                self.log("401 Unauthorized; re-authenticating Brain session")
                authenticated_threads = getattr(self.client, "_authenticated_threads", None)
                if authenticated_threads is not None:
                    authenticated_threads.discard(threading.current_thread().ident)
                if self.reauth_callback:
                    self.reauth_callback()
                else:
                    self.client.authenticate()
                continue

            if response.status_code >= 500:
                transient_attempt += 1
                if transient_attempt > self.max_transient_retries:
                    response.raise_for_status()
                wait = min(5 * transient_attempt, 15)
                self.log(
                    f"HTTP {response.status_code} from {path}; retrying in {wait}s "
                    f"({transient_attempt}/{self.max_transient_retries})"
                )
                self._sleep(wait, stop_event)
                continue

            response.raise_for_status()
            return response.json()

    def _url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return f"{self.client.base_url.rstrip('/')}/{path.lstrip('/')}"

    def _sleep(self, seconds: float, stop_event: threading.Event | None) -> None:
        remaining = max(float(seconds), 0.0)
        while remaining > 0:
            self._raise_if_stopped(stop_event)
            chunk = min(remaining, 1.0)
            self.sleeper(chunk)
            remaining -= chunk
        self._raise_if_stopped(stop_event)

    @staticmethod
    def _raise_if_stopped(stop_event: threading.Event | None) -> None:
        if stop_event is not None and stop_event.is_set():
            raise StopRequested("Alpha scrape stopped by user")

    @staticmethod
    def _retry_after_seconds(response: requests.Response) -> float | None:
        header = response.headers.get("Retry-After")
        if not header:
            return None
        try:
            return max(float(header), 0.0)
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(header)
            except (TypeError, ValueError):
                return None
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return max((retry_at - datetime.now(timezone.utc)).total_seconds(), 0.0)

    @staticmethod
    def _write_json_atomic(path: Path, payload: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(f"{path.name}.tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)

    @staticmethod
    def _write_csv_atomic(path: Path, rows: list[dict[str, Any]]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fieldnames = list(ALPHA_ROW_FIELDS)
        tmp_path = path.with_name(f"{path.name}.tmp")
        with open(tmp_path, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        os.replace(tmp_path, path)


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
