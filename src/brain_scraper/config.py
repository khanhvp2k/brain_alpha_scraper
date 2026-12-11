"""
Brain scraper configuration - via env vars (.env) or direct init.
"""
import os
from dataclasses import dataclass
from typing import Optional


@dataclass
class BrainConfig:
    """Configuration for WorldQuant Brain API connection."""
    api_base_url: str = "https://api.worldquantbrain.com"
    username: Optional[str] = None
    password: Optional[str] = None
    account_mode: str = "non_consultant"
    session_path: str = ".cache/brain_session.json"
    auth_expiry_seconds: int = 14400
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    @classmethod
    def from_env(cls) -> "BrainConfig":
        """Load config from environment variables."""
        return cls(
            api_base_url=os.getenv("BRAIN_API_BASE_URL", "https://api.worldquantbrain.com"),
            username=os.getenv("BRAIN_API_USERNAME"),
            password=os.getenv("BRAIN_API_PASSWORD"),
            account_mode=os.getenv("BRAIN_ACCOUNT_MODE", "non_consultant"),
            session_path=os.getenv("BRAIN_SESSION_PATH", ".cache/brain_session.json"),
            auth_expiry_seconds=int(os.getenv("BRAIN_AUTH_EXPIRY_SECONDS", "14400")),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", ""),
        )
