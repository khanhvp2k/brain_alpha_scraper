"""GUI toi gian cho brain_scraper.  Chay: streamlit run gui_app.py"""

from __future__ import annotations

import io
import sys
import threading
from datetime import date, timedelta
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
    AlphaScrapeProfile,
    BrainAlphaScraper,
    BrainClient,
    BrainConfig,
    BrainRateLimited,
    PersonaAuthRequired,
    StopRequested,
    SubmittedAlphaScraper,
)

REGIONS = ["USA", "CHN", "EUR", "ASI", "GLB", "JPN", "KOR", "TWN", "HKG", "AMR", "DEU", "GBR", "IND"]
UNIVERSES = ["TOP3000", "TOP1000", "TOP500", "TOP200", "TOP2000U", "TOP1200", "TOP800", "TOP400",
             "TOP600", "TOPSP500", "TOPDIV3000", "MINVOL1M", "ILLIQUID_MINVOL1M"]
STATUSES = ["ACTIVE", "ALL", "UNSUBMITTED", "DECOMMISSIONED"]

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
# Main: chon loai alpha + thong so
# --------------------------------------------------------------------------- #
st.title("📥 BRAIN Alpha Scraper")

kind = st.radio("Loại alpha", ["Đã simulate", "Đã submit"], horizontal=True)

with st.form("scrape"):
    if kind == "Đã simulate":
        a, b, c, d = st.columns(4)
        region = a.selectbox("Region", REGIONS)
        universe = b.selectbox("Universe", UNIVERSES)
        d_from = c.date_input("Từ ngày", date.today() - timedelta(days=30))
        d_to = d.date_input("Đến ngày", date.today())
        e, f = st.columns(2)
        max_rows = e.number_input("Số lượng tối đa (0 = tất cả)", min_value=0, value=500, step=100)
        yearly = f.checkbox("Lấy thêm yearly stats (chậm, 1 request/alpha)")
    else:
        a, b, c = st.columns(3)
        status = a.selectbox("Status", STATUSES)
        stage = b.selectbox("Metric", ["IS", "OS"])
        max_rows = c.number_input("Số lượng tối đa (0 = tất cả)", min_value=0, value=0, step=100)
    run = st.form_submit_button("🚀 Bắt đầu cào", type="primary", disabled=not is_logged_in())

if not is_logged_in():
    st.caption("Đăng nhập ở thanh bên trái trước.")

if run:
    client = ss.client
    progress = st.progress(0.0, text="Đang bắt đầu...")
    log_box = st.empty()
    logs: list[str] = []

    def log(msg: str) -> None:
        logs.append(msg)
        log_box.code("\n".join(logs[-12:]))

    limit = int(max_rows) or None
    try:
        if kind == "Đã simulate":
            def on_prog(p: dict) -> None:
                total = limit or p.get("total") or 1
                done = min(p.get("fetched", 0), total)
                progress.progress(min(done / total, 1.0), text=f"{done}/{total} alpha")

            scraper = BrainAlphaScraper(client, root_dir=ROOT, log=log, progress=on_prog,
                                        fetch_yearly_stats=yearly, max_rows=limit)
            profile = AlphaScrapeProfile.from_values(region=region, universe=universe,
                                                     date_from=d_from, date_to=d_to)
            m = scraper.scrape_profile(profile, stop_event=threading.Event())
        else:
            def on_prog2(done: int, total: int | None) -> None:
                t = limit or total or max(done, 1)
                progress.progress(min(done / t, 1.0), text=f"{done}/{t} alpha")

            m = SubmittedAlphaScraper(client, root_dir=ROOT, log=log).scrape(
                status=None if status == "ALL" else status, stage=stage,
                max_rows=limit, progress=on_prog2)
        progress.progress(1.0, text=f"Xong: {m['count']} alpha")
        ss.result = m
    except StopRequested:
        st.warning("Đã dừng.")
    except PersonaAuthRequired as exc:
        ss.persona = exc
        st.error("Phiên đăng nhập hết hạn — quét mặt lại ở thanh bên trái.")
    except Exception as exc:  # noqa: BLE001
        st.error(f"Lỗi: {exc}")

# --------------------------------------------------------------------------- #
# Ket qua
# --------------------------------------------------------------------------- #
m = ss.result
if m:
    st.subheader(f"Kết quả: {m['count']} alpha")
    st.caption(f"Đã lưu: `{m['output_csv']}`")
    df = pd.DataFrame(m["rows"])
    st.dataframe(df, use_container_width=True, height=480)
    st.download_button("⬇️ Tải CSV", df.to_csv(index=False).encode("utf-8-sig"),
                       file_name=Path(m["output_csv"]).name, mime="text/csv")
