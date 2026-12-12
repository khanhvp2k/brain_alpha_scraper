"""GUI toi gian cho brain_scraper.  Chay: streamlit run gui_app.py"""

from __future__ import annotations

import io
import sys
import threading

from pathlib import Path

import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env", override=False)
except Exception:  # noqa: BLE001
    pass

from brain_scraper import (  # noqa: E402
    BrainClient,
    BrainConfig,
    BrainRateLimited,
    PersonaAuthRequired,
    LatestAlphaScraper,
    StopRequested,
)


st.set_page_config(page_title="BRAIN Alpha Scraper", page_icon="📥", layout="wide")


# --------------------------------------------------------------------------- #
# Client (1 per Streamlit session, re-created when credentials change)
# --------------------------------------------------------------------------- #
def make_client(username: str, password: str, mode: str) -> BrainClient:
    cfg = BrainConfig.from_env()
    cfg.username = username or cfg.username
    cfg.password = password or cfg.password
    cfg.account_mode = mode
    if not Path(cfg.session_path).is_absolute():
        cfg.session_path = str(ROOT / cfg.session_path)
    return BrainClient(cfg)


ss = st.session_state
ss.setdefault("client", None)
ss.setdefault("persona", None)   # PersonaAuthRequired dang cho quet mat
ss.setdefault("result", None)
ss.setdefault("logs", [])


def qr_png(url: str) -> bytes | None:
    try:
        import qrcode
    except Exception:  # noqa: BLE001
        return None
    buf = io.BytesIO()
    qrcode.make(url).save(buf, format="PNG")
    return buf.getvalue()


def is_logged_in() -> bool:
    c = ss.client
    return bool(c is not None and c.restore_authenticated_session(force=True))


# --------------------------------------------------------------------------- #
# Sidebar: login
# --------------------------------------------------------------------------- #
with st.sidebar:
    st.header("🔐 Đăng nhập")
    env_cfg = BrainConfig.from_env()
    username = st.text_input("Email", value=env_cfg.username or "")
    password = st.text_input("Mật khẩu", value=env_cfg.password or "", type="password")
    mode = st.radio("Loại tài khoản", ["consultant", "non_consultant"],
                    index=0 if env_cfg.account_mode == "consultant" else 1, horizontal=True)

    if ss.client is None and username:
        ss.client = make_client(username, password, mode)

    logged = is_logged_in()
    if logged:
        st.success("Đã đăng nhập")
    elif ss.persona is None:
        st.info("Chưa đăng nhập")

    c1, c2 = st.columns(2)
    if c1.button("Đăng nhập", type="primary", use_container_width=True, disabled=logged):
        ss.client = make_client(username, password, mode)
        try:
            ss.client.authenticate()
            ss.persona = None
            st.rerun()
        except PersonaAuthRequired as exc:
            ss.persona = exc
        except BrainRateLimited as exc:
            st.error(str(exc))
        except Exception as exc:  # noqa: BLE001
            st.error(f"Lỗi đăng nhập: {exc}")
    if c2.button("Đăng xuất", use_container_width=True, disabled=ss.client is None):
        if ss.client is not None:
            ss.client.reset_authenticated_session()
        ss.persona = None
        st.rerun()

    if ss.persona is not None and not logged:
        exc: PersonaAuthRequired = ss.persona
        st.warning("Consultant: quét khuôn mặt (Persona)")
        png = qr_png(exc.persona_url)
        if png:
            st.image(png, caption="Quét bằng điện thoại", use_container_width=True)
        st.markdown(f"[Mở link xác thực]({exc.persona_url})")
        if st.button("✅ Tôi đã quét xong", use_container_width=True):
            with st.spinner("Đang xác nhận với BRAIN..."):
                try:
                    ss.client.complete_persona_auth(
                        exc.payload or exc.completion_url or exc.persona_url,
                        timeout_seconds=60, poll_interval_seconds=3)
                    ss.persona = None
                    st.rerun()
                except Exception as e:  # noqa: BLE001
                    st.error(str(e))

# --------------------------------------------------------------------------- #
# Main: chon loai alpha + so luong
# --------------------------------------------------------------------------- #
st.title("📥 BRAIN Alpha Scraper")

with st.form("scrape"):
    kind_label = st.radio("Loại alpha", ["Đã simulate", "Đã submit"], horizontal=True)
    a, b = st.columns([2, 1])
    count = a.number_input("Số alpha mới nhất cần cào", min_value=1, value=500, step=100)
    take_all = b.checkbox("Cào tất cả (chỉ áp dụng cho đã submit)")
    yearly = st.checkbox("Lấy thêm yearly stats (chậm, thêm 1 request/alpha)")
    run = st.form_submit_button("🚀 Bắt đầu cào", type="primary", disabled=not is_logged_in())

if not is_logged_in():
    st.caption("Đăng nhập ở thanh bên trái trước.")

if run:
    kind = "simulated" if kind_label == "Đã simulate" else "submitted"
    limit = None if (kind == "submitted" and take_all) else int(count)
    progress = st.progress(0.0, text="Đang bắt đầu...")
    log_box = st.empty()
    logs: list[str] = []

    def log(msg: str) -> None:
        logs.append(msg)
        log_box.code("\n".join(logs[-12:]))

    def on_prog(done: int, total: int | None) -> None:
        t = total or limit or max(done, 1)
        progress.progress(min(done / max(t, 1), 1.0), text=f"{done}/{t} alpha")

    scraper = LatestAlphaScraper(ss.client, root_dir=ROOT, log=log, fetch_yearly_stats=yearly)

    def show_partial() -> None:
        out = scraper.last_output
        if out.get("partial") and Path(out["csv"]).exists():
            st.info(f"Đã lưu phần cào được trước khi ngắt:\n\n`{out['csv']}`\n\n`{out['jsonl']}`")

    try:
        m = scraper.scrape_latest(kind, limit, stop_event=threading.Event(), on_progress=on_prog)
        progress.progress(1.0, text=f"Xong: {m['count']} alpha")
        ss.result = m
    except StopRequested:
        st.warning("Đã dừng.")
        show_partial()
    except PersonaAuthRequired as exc:
        ss.persona = exc
        st.error("Phiên đăng nhập hết hạn — quét mặt lại ở thanh bên trái.")
        show_partial()
    except Exception as exc:  # noqa: BLE001
        st.error(f"Lỗi: {exc}")
        show_partial()

# --------------------------------------------------------------------------- #
# Ket qua
# --------------------------------------------------------------------------- #
m = ss.result
if m:
    st.subheader(f"Kết quả: {m['count']} alpha")
    st.caption(f"Đã lưu: `{m['output_csv']}`  ·  raw: `{m['output_jsonl']}`")
    df = pd.DataFrame(m["rows"])
    st.dataframe(df, use_container_width=True, height=480)
    c1, c2 = st.columns(2)
    c1.download_button("⬇️ Tải CSV (đầy đủ cột)", df.to_csv(index=False).encode("utf-8-sig"),
                       file_name=Path(m["output_csv"]).name, mime="text/csv")
    c2.download_button("⬇️ Tải JSONL (raw)", Path(m["output_jsonl"]).read_bytes(),
                       file_name=Path(m["output_jsonl"]).name, mime="application/json")
