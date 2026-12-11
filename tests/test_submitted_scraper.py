import csv
import json

from brain_scraper.submitted_scraper import SubmittedAlphaScraper


class _Client:
    def __init__(self):
        self.calls = []

    def get_submitted_alphas(self, *, limit, status, stage, max_rows=None, progress=None):
        self.calls.append((limit, status, stage))
        return [
            {"alpha_id": "A1", "expression": "rank(close)", "region": "USA", "universe": "TOP3000",
             "delay": 1, "sharpe": 1.5, "fitness": 1.1, "turnover": 0.2, "returns": 0.1,
             "margin": 0.001, "status": "ACTIVE", "date_submitted": "2026-12-01T00:00:00Z"},
        ]


def test_submitted_scraper_writes_json_and_csv(tmp_path):
    client = _Client()
    m = SubmittedAlphaScraper(client, root_dir=tmp_path).scrape(status=None, stage="os")
    assert client.calls == [(100, None, "os")]
    assert m["count"] == 1
    data = json.loads(open(m["output_json"], encoding="utf-8").read())
    assert data["stage"] == "OS" and data["rows"][0]["alpha_id"] == "A1"
    assert m["output_csv"].endswith("submitted_ALL_OS.csv")
    rows = list(csv.DictReader(open(m["output_csv"], encoding="utf-8")))
    assert rows[0]["expression"] == "rank(close)"
