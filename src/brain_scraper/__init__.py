"""brain_scraper - WorldQuant BRAIN login (incl. consultant Persona) + alpha scraping.

Tach ra tu generic_miner. Chi doc du lieu, khong simulate / submit.
"""

from .config import BrainConfig
from .client import (
    BrainClient,
    BrainRateLimited,
    BrainReauthenticationRequired,
    PersonaAuthRequired,
    RecordsetNotReady,
    YearlyStatsNotReady,
)
from .auth import login
from .alpha_scraper import AlphaScrapeProfile, BrainAlphaScraper, StopRequested
from .submitted_scraper import SubmittedAlphaScraper
from .latest_scraper import LatestAlphaScraper, flatten_alpha

__all__ = [
    "BrainConfig",
    "BrainClient",
    "BrainRateLimited",
    "BrainReauthenticationRequired",
    "PersonaAuthRequired",
    "RecordsetNotReady",
    "YearlyStatsNotReady",
    "login",
    "AlphaScrapeProfile",
    "BrainAlphaScraper",
    "StopRequested",
    "SubmittedAlphaScraper",
    "LatestAlphaScraper",
    "flatten_alpha",
]
