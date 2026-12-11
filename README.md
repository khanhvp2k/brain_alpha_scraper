# brain_alpha_scraper

Tách ra từ `generic_miner`: đăng nhập WorldQuant BRAIN (kể cả consultant quét mặt Persona) và cào alpha đã simulate / đã submit. Chỉ đọc dữ liệu: không simulate, không submit.

## GUI

Double-click `gui.bat` (Windows) / `gui.command` (macOS) / `./gui.sh` (Linux) → mở trình duyệt tại http://localhost:8501.
Thanh trái: đăng nhập (consultant hiện QR Persona → quét → bấm "Tôi đã quét xong"). Màn chính: chọn alpha đã simulate / đã submit, region, universe, khoảng ngày, status, số lượng tối đa → Bắt đầu cào → xem bảng, tải CSV.

## Chạy nhanh (không cần cài tay)

- **Windows**: double-click `run.bat` (hoặc `run.bat login`, `run.bat submitted --status ALL`, `run.bat dump`)
- **macOS**: double-click `run.command` (lần đầu: `chmod +x run.command`)
- **Linux / macOS terminal**: `./run.sh` (hoặc `./run.sh simulated --region USA ...`)

Lần đầu script tự tạo `.venv`, cài thư viện, tạo `.env` từ `.env.example`. Không đối số → hiện menu.

## Cài đặt thủ công

```bat
cd D:\project\brain_alpha_scraper
pip install -e .[qr,dev]
copy .env.example .env   & rem điền username/password
```

## Dùng

```bat
python -m brain_scraper login                 :: consultant: in link + QR, quét mặt xong là lưu cookie
python -m brain_scraper login --force         :: bỏ cookie cũ, đăng nhập lại

python -m brain_scraper simulated --region USA --universe TOP3000 --from 2026-11-01 --to 2026-12-07
python -m brain_scraper simulated --region CHN --universe TOP2000U --from 2026-11-01 --to 2026-12-07 --yearly

python -m brain_scraper submitted                       :: status ACTIVE, metric IS
python -m brain_scraper submitted --status ALL --stage OS

python scripts\dump_raw_alphas.py                       :: dump RAW toàn bộ alpha (JSONL + manifest)
```

Đầu ra:
- `scrap/alphas/<REGION>/<UNIVERSE>/<from>_<to>.json|.csv` — alpha đã simulate (cùng định dạng cũ của generic_miner)
- `scrap/submitted/submitted_<STATUS>_<STAGE>.json|.csv` — alpha đã submit
- `data/alpha_dump/` — raw dump

Cookie lưu ở `.cache/brain_session.json`; các lần sau tự dùng lại, không phải quét mặt cho tới khi session hết hạn. Muốn dùng chung một lần login với generic_miner thì đặt `BRAIN_SESSION_PATH=D:\project\generic_miner\.cache\brain_session.json`.

## Dùng như thư viện

```python
from brain_scraper import login, BrainAlphaScraper, AlphaScrapeProfile, SubmittedAlphaScraper

client = login()   # tự restore cookie / Persona nếu cần
profile = AlphaScrapeProfile.from_values(region="USA", universe="TOP3000",
                                         date_from="2026-11-01", date_to="2026-12-07")
rows = BrainAlphaScraper(client, root_dir=".").scrape_profile(profile)["rows"]
submitted = SubmittedAlphaScraper(client).scrape(status="ACTIVE")["rows"]
```

## Cấu trúc

| File | Nguồn trong generic_miner |
|---|---|
| `src/brain_scraper/client.py` | `src/brain_client/client.py` — chỉ giữ auth/Persona/cookie, retry/429, `get_submitted_alphas`, recordsets, yearly stats. Bỏ simulate/super alpha/check/submit. |
| `src/brain_scraper/alpha_scraper.py` | `src/brain_client/alpha_scraper.py` (nguyên vẹn) |
| `src/brain_scraper/config.py` | `src/brain_client/config.py` (bỏ `ExecutorConfig`) |
| `src/brain_scraper/auth.py` | mới — luồng login CLI (thay panel Streamlit) |
| `src/brain_scraper/submitted_scraper.py` | mới — ghi JSON/CSV từ `get_submitted_alphas` |
| `scripts/dump_raw_alphas.py` | `scripts/dump_submitted_alphas.py` |
| `tests/` | `test_alpha_scraper.py`, `test_brain_client_auth.py` (+ test submitted mới) |
