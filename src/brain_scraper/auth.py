"""Login helper cho ca tai khoan thuong va consultant (Persona face scan).

Luong:
1. Thu khoi phuc cookie da luu (.cache/brain_session.json) -> khong POST credentials,
   khong tao Persona inquiry moi.
2. Neu het han: POST /authentication bang username/password.
3. Consultant: Brain tra ve Persona challenge -> in link + QR ra terminal (hoac goi
   on_persona de GUI tu hien), cho user quet mat, roi complete_persona_auth().
Cookie duoc luu lai nen lan sau khong can quet mat cho den khi session het han.
"""

from __future__ import annotations

import logging
from typing import Callable, Optional

from .client import BrainClient, PersonaAuthRequired
from .config import BrainConfig

logger = logging.getLogger(__name__)

PersonaCallback = Callable[[PersonaAuthRequired], None]


def print_qr(url: str) -> None:
    """In QR ASCII ra terminal (can `pip install qrcode`, bo qua neu khong co)."""
    try:
        import qrcode
    except Exception:  # noqa: BLE001
        return
    qr = qrcode.QRCode(border=1)
    qr.add_data(url)
    qr.make(fit=True)
    qr.print_ascii(invert=True)


def _default_on_persona(exc: PersonaAuthRequired) -> None:
    print("\n=== Consultant: can xac thuc khuon mat (Persona) ===", flush=True)
    print(f"Mo link nay tren dien thoai / trinh duyet:\n  {exc.persona_url}\n", flush=True)
    print_qr(exc.persona_url)
    print("Dang cho ban quet mat xong...", flush=True)


def login(
    client: Optional[BrainClient] = None,
    *,
    on_persona: Optional[PersonaCallback] = None,
    persona_timeout_seconds: float = 300,
    poll_interval_seconds: float = 3,
    force: bool = False,
) -> BrainClient:
    """Dang nhap BRAIN va tra ve client da xac thuc.

    force=True: bo qua cookie dang co, dang nhap lai tu dau.
    """
    client = client or BrainClient(BrainConfig.from_env())

    if force:
        client.reset_authenticated_session()
    elif client.restore_authenticated_session(force=True):
        logger.info("Restored saved Brain session from %s", client.session_path)
        return client

    try:
        client.authenticate()
        return client
    except PersonaAuthRequired as exc:
        (on_persona or _default_on_persona)(exc)
        client.complete_persona_auth(
            exc.payload or exc.completion_url or exc.persona_url,
            timeout_seconds=persona_timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )
        return client
