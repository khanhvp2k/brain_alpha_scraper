from __future__ import annotations

import csv
import json

from brain_scraper.alpha_scraper import AlphaScrapeProfile, BrainAlphaScraper


class _Response:
    def __init__(self, status_code=200, data=None, headers=None):
        self.status_code = status_code
        self._data = data
        self.headers = headers or {}
        self.text = json.dumps(data)

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _Session:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def get(self, url, params=None, timeout=None):
        params_list = list(params or [])
        self.calls.append((url, params_list, timeout))
        return self.handler(url, dict(params_list))


class _Client:
    base_url = "https://api.test"

    def __init__(self, handler):
        self.authenticated = True
        self.session = _Session(handler)
        self.auth_calls = 0

    def authenticate(self):
        self.auth_calls += 1
        self.authenticated = True


def _alpha(alpha_id: str, expression: str, sharpe: float) -> dict:
    return {
        "id": alpha_id,
        "dateCreated": "2026-06-01T12:00:00-04:00",
        "settings": {
            "region": "USA",
            "universe": "TOP3000",
            "delay": 1,
            "neutralization": "SUBINDUSTRY",
        },
        "regular": {"code": expression},
        "is": {
            "sharpe": sharpe,
            "fitness": 0.9,
            "turnover": 0.15,
            "returns": 0.2,
            "drawdown": 0.08,
            "margin": 0.001,
            "checks": [
                {
                    "name": "CONCENTRATED_WEIGHT",
                    "result": "PASS",
                    "value": 0.03,
                },
                {
                    "name": "LOW_SUB_UNIVERSE_SHARPE",
                    "result": "PASS",
                    "value": 0.85,
                },
            ],
        },
        "status": "UNSUBMITTED",
    }


def test_alpha_scraper_paginates_and_writes_json_csv(tmp_path):
    pages = {
        0: [_alpha("a1", "rank(close)", 1.2), _alpha("a2", "rank(open)", 0.8)],
        2: [_alpha("a3", "rank(volume)", 1.5)],
    }

    def handler(url, params):
        assert url == "https://api.test/users/self/alphas"
        assert params["settings.region"] == "USA"
        assert params["settings.universe"] == "TOP3000"
        assert params["dateCreated>"] == "2026-06-01T00:00:00Z"
        assert params["dateCreated<"] == "2026-06-07T23:59:59Z"
        assert params["hidden"] == "false"
        offset = params.get("offset", 0)
        return _Response(data={"count": 3, "results": pages.get(offset, [])})

    client = _Client(handler)
    scraper = BrainAlphaScraper(client, root_dir=tmp_path, limit=2, sleeper=lambda _seconds: None)
    profile = AlphaScrapeProfile.from_values(
        region="usa",
        universe="top3000",
        date_from="2026-06-01",
        date_to="2026-06-07",
    )

    manifest = scraper.scrape_profile(profile)

    assert manifest["count"] == 3
    assert manifest["reported_total"] == 3
    output_json = tmp_path / "scrap" / "alphas" / "USA" / "TOP3000" / "2026-06-01_2026-06-07.json"
    output_csv = output_json.with_suffix(".csv")
    assert manifest["output_json"] == str(output_json)
    assert manifest["output_csv"] == str(output_csv)
    assert output_json.exists()
    assert output_csv.exists()

    payload = json.loads(output_json.read_text(encoding="utf-8"))
    assert payload["count"] == 3
    assert payload["rows"][0]["expression"] == "rank(close)"
    assert payload["rows"][0]["concentrated_weight"] == 0.03
    assert payload["rows"][0]["sub_universe_sharpe"] == 0.85
    assert payload["rows"][0]["has_is"] == 1

    with output_csv.open("r", encoding="utf-8", newline="") as f:
        csv_rows = list(csv.DictReader(f))
    assert len(csv_rows) == 3
    assert csv_rows[1]["alpha_id"] == "a2"

    offsets = [
        dict(params)["offset"]
        for url, params, _timeout in client.session.calls
        if url.endswith("/users/self/alphas")
    ]
    assert offsets == [0, 2]


def test_alpha_scraper_splits_dense_date_range_before_offset_limit(tmp_path):
    left_rows = [
        _alpha("a1", "rank(close)", 1.2),
        _alpha("a2", "rank(open)", 0.8),
        _alpha("a3", "rank(volume)", 1.5),
    ]
    right_rows = [
        _alpha("a3", "rank(volume)", 1.5),
        _alpha("a4", "rank(high)", 1.1),
        _alpha("a5", "rank(low)", 1.0),
    ]
    original_from = "2026-06-01T00:00:00Z"
    original_to = "2026-06-02T23:59:59Z"

    def handler(url, params):
        assert url == "https://api.test/users/self/alphas"
        offset = params["offset"]
        if params["dateCreated>"] == original_from and params["dateCreated<"] == original_to:
            assert offset == 0
            return _Response(data={"count": 5, "results": left_rows[:2]})
        page = left_rows if params["dateCreated>"] == original_from else right_rows
        return _Response(data={"count": len(page), "results": page[offset : offset + 2]})

    client = _Client(handler)
    scraper = BrainAlphaScraper(
        client,
        root_dir=tmp_path,
        limit=2,
        max_offset=2,
        sleeper=lambda _seconds: None,
    )
    profile = AlphaScrapeProfile.from_values(
        region="USA",
        universe="TOP3000",
        date_from="2026-06-01",
        date_to="2026-06-02",
    )

    manifest = scraper.scrape_profile(profile)

    assert manifest["count"] == 5
    assert manifest["reported_total"] == 5
    assert {row["alpha_id"] for row in manifest["rows"]} == {"a1", "a2", "a3", "a4", "a5"}
    offsets = [
        dict(params)["offset"]
        for url, params, _timeout in client.session.calls
        if url.endswith("/users/self/alphas")
    ]
    assert max(offsets) == 2


def test_alpha_scraper_marks_missing_is_stats(tmp_path):
    def handler(url, params):
        return _Response(
            data={
                "count": 1,
                "results": [
                    {
                        "id": "a1",
                        "settings": {"region": "USA", "universe": "TOP3000"},
                        "regular": {"code": "rank(close)"},
                        "is": None,
                    }
                ],
            }
        )

    client = _Client(handler)
    scraper = BrainAlphaScraper(client, root_dir=tmp_path, limit=50, sleeper=lambda _seconds: None)
    profile = AlphaScrapeProfile.from_values(
        region="USA",
        universe="TOP3000",
        date_from="2026-06-01",
        date_to="2026-06-01",
    )

    manifest = scraper.scrape_profile(profile)

    assert manifest["rows"][0]["has_is"] == 0
    assert manifest["rows"][0]["sharpe"] == 0.0


def test_alpha_scraper_respects_max_rows(tmp_path):
    rows = [_alpha(f"A{i}", f"rank(x{i})", 1.0) for i in range(5)]
    client = _Client(lambda url, params: _Response(data={"count": 5, "results": rows}))
    m = BrainAlphaScraper(client, root_dir=tmp_path, limit=50, max_rows=2).scrape_profile(
        AlphaScrapeProfile.from_values(region="USA", universe="TOP3000",
                                       date_from="2026-01-01", date_to="2026-01-31"))
    assert m["count"] == 2
