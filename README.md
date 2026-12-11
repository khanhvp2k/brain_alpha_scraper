# brain_alpha_scraper

đăng nhập WorldQuant BRAIN (kể cả consultant quét mặt Persona) và cào alpha đã simulate / đã submit. Chỉ đọc dữ liệu: không simulate, không submit.

## GUI

Double-click `gui.bat` (Windows) / `gui.command` (macOS) / `./gui.sh` (Linux) → mở trình duyệt tại http://localhost:8501.
Thanh trái: đăng nhập (consultant hiện QR Persona → quét → bấm "Tôi đã quét xong"). Màn chính: chọn alpha đã simulate / đã submit, nhập số alpha mới nhất cần cào (hoặc tick "Cào tất cả" với alpha đã submit) → Bắt đầu cào → xem bảng, tải CSV / JSONL.

## Chạy nhanh (không cần cài tay)

- **Windows**: double-click `run.bat` (hoặc `run.bat login`, `run.bat simulated -n 500`, `run.bat submitted --all`)
- **macOS**: double-click `run.command` (lần đầu: `chmod +x run.command`)
- **Linux / macOS terminal**: `./run.sh` (hoặc `./run.sh simulated -n 500`, `./run.sh submitted --all`)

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

python -m brain_scraper simulated -n 500                 :: 500 alpha simulate mới nhất
python -m brain_scraper submitted -n 100                 :: 100 alpha submit mới nhất
python -m brain_scraper submitted --all                  :: tất cả alpha đã submit (ACTIVE + DECOMMISSIONED)
python -m brain_scraper submitted --all --yearly         :: kèm yearly stats (chậm)

python scripts\dump_raw_alphas.py                       :: dump RAW toàn bộ alpha (JSONL + manifest)
```

Đầu ra (trong `scrap/simulated/` hoặc `scrap/submitted/`):
- `<loại>_latest_<N|all>_<thời gian>.jsonl`: mỗi dòng là payload JSON nguyên vẹn từ API
- `<loại>_latest_<N|all>_<thời gian>.csv`: trải phẳng mọi trường: `settings.*` (decay, truncation, neutralization…), `is.*`, `os.*`, `is.checks.<TÊN>.value/limit/result`, classifications, tags…
- `data/alpha_dump/`: raw dump

Cookie lưu ở `.cache/brain_session.json`; các lần sau tự dùng lại, không phải quét mặt cho tới khi session hết hạn.


