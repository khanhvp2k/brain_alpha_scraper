import csv
import json
from datetime import datetime, timedelta, timezone

from brain_scraper.latest_scraper import LatestAlphaScraper, flatten_alpha


class _Resp:
    status_code = 200
    headers: dict = {}

    def __init__(self, data):
        self._d = data

    def json(self):
        return self._d

    def raise_for_status(self):
        pass


def _alpha(i, status, base):
    t = base - timedelta(minutes=i)
    return {
        "id": f"{status[0]}{i}", "status": status,
        "dateCreated": t.isoformat(), "dateSubmitted": t.isoformat() if status != "UNSUBMITTED" else None,
        "settings": {"region": "USA", "universe": "TOP3000", "delay": 1, "decay": 4, "truncation": 0.08},
        "regular": {"code": f"rank(x{i})"},
        "is": {"sharpe": 1.0 + i / 100, "fitness": 1.0, "checks": [
            {"name": "LOW_SHARPE", "result": "PASS", "limit": 1.25, "value": 1.5}]},
        "os": {"sharpe": 0.9},
        "classifications": [{"id": "A", "name": "Single"}],
    }


class _Session:
    """Mo phong /users/self/alphas: sap xep moi nhat, ho tro dateCreated< va offset."""

    def __init__(self, data):
        self.data = data
        self.calls = []

    def get(self, url, params=None, timeout=None):
        p = dict(params)
        self.calls.append(p)
        rows = [a for a in self.data if a["status"] == p["status"]]
        if "dateCreated<" in p:
            cur = datetime.strptime(p["dateCreated<"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            rows = [a for a in rows if datetime.fromisoformat(a["dateCreated"]) < cur]
        rows.sort(key=lambda a: a["dateCreated"], reverse=True)
        off, lim = int(p["offset"]), int(p["limit"])
        return _Resp({"count": len(rows), "results": rows[off:off + lim]})


class _Client:
    base_url = "https://api.test"
    authenticated = True

    def __init__(self, data):
        self.session = _Session(data)


BASE = datetime(2026, 12, 1, tzinfo=timezone.utc)


def test_simulated_latest_n_beyond_offset_limit(tmp_path):
    data = [_alpha(i, "UNSUBMITTED", BASE) for i in range(30)]
    client = _Client(data)
    # limit=5, max_offset=10 -> phai doi con tro dateCreated de lay du 22
    s = LatestAlphaScraper(client, root_dir=tmp_path, limit=5, max_offset=10)
    m = s.scrape_latest("simulated", 22)
    assert m["count"] == 22
    ids = [r["alpha_id"] for r in m["rows"]]
    assert ids == [f"U{i}" for i in range(22)]  # moi nhat truoc, khong trung
    assert any("dateCreated<" in c for c in client.session.calls)
    raw = [json.loads(l) for l in open(m["output_jsonl"], encoding="utf-8")]
    assert raw[0]["settings"]["decay"] == 4
    hdr = next(csv.reader(open(m["output_csv"], encoding="utf-8-sig")))
    for col in ["settings.decay", "settings.truncation", "is.checks.LOW_SHARPE.value", "os.sharpe", "classifications"]:
        assert col in hdr


def test_submitted_all_merges_statuses(tmp_path):
    data = [_alpha(i, "ACTIVE", BASE) for i in range(4)] + \
           [_alpha(i, "DECOMMISSIONED", BASE - timedelta(seconds=30)) for i in range(3)] + \
           [_alpha(i, "UNSUBMITTED", BASE) for i in range(5)]
    m = LatestAlphaScraper(_Client(data), root_dir=tmp_path, limit=50).scrape_latest("submitted", None)
    assert m["count"] == 7
    assert {r["status"] for r in m["rows"]} == {"ACTIVE", "DECOMMISSIONED"}


def test_flatten_keeps_nested_fields():
    f = flatten_alpha(_alpha(1, "ACTIVE", BASE))
    assert f["settings.universe"] == "TOP3000" and f["is.checks.LOW_SHARPE.limit"] == 1.25


def test_interrupted_scrape_keeps_partial_files(tmp_path):
    data = [_alpha(i, "UNSUBMITTED", BASE) for i in range(30)]
    client = _Client(data)
    orig = client.session.get
    calls = {"n": 0}

    def flaky(url, params=None, timeout=None):
        calls["n"] += 1
        if calls["n"] == 3:
            raise KeyboardInterrupt  # mo phong bi ngat giua chung
        return orig(url, params=params, timeout=timeout)

    client.session.get = flaky
    s = LatestAlphaScraper(client, root_dir=tmp_path, limit=5)
    try:
        s.scrape_latest("simulated", 30)
    except KeyboardInterrupt:
        pass
    out = s.last_output
    assert out["partial"] is True
    lines = open(out["jsonl"], encoding="utf-8").read().splitlines()
    assert len(lines) == 10
    rows = list(csv.DictReader(open(out["csv"], encoding="utf-8-sig")))
    assert len(rows) == 10 and "settings.decay" in rows[0]


def test_success_removes_partial_files(tmp_path):
    data = [_alpha(i, "UNSUBMITTED", BASE) for i in range(7)]
    s = LatestAlphaScraper(_Client(data), root_dir=tmp_path, limit=5)
    m = s.scrape_latest("simulated", 7)
    files = sorted(p.name for p in (tmp_path / "scrap" / "simulated").iterdir())
    assert not any(".partial." in f for f in files)
    assert m["count"] == 7 and s.last_output["partial"] is False
