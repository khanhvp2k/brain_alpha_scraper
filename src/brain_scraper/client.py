"""
Brain Client - HTTP client for WorldQuant Brain API.
Read-only client: authentication (incl. consultant Persona face scan),
submitted alphas, recordsets and yearly stats. Extracted from generic_miner.

Session persistence: after a successful login (including Persona), the session
cookies are written to disk at `config.session_path`.  On the next instantiation
the cookies are loaded back so re-authentication is avoided across process
restarts and Streamlit reruns.
"""
import email.utils
import json
import os
import random
import re
import statistics
import tempfile
import time
import logging
import threading
import urllib.parse
from collections import deque
from pathlib import Path
from typing import Any, Dict, Optional

import requests
import urllib3
from requests.auth import HTTPBasicAuth

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .config import BrainConfig

logger = logging.getLogger(__name__)

PERSONA_LINK_RESOLVE_TIMEOUT_SECONDS = 8.0


# Module-level guard so the deprecation warning for `poll_simulation(max_retries=)`
# is emitted at most once per process — callers that loop through many alphas
# would otherwise spam the log.
_POLL_MAX_RETRIES_DEPRECATION_LOGGED = False


class PersonaAuthRequired(RuntimeError):
    """Raised when WorldQuant Brain requires browser/persona authentication."""

    def __init__(
        self,
        persona_url: str,
        *,
        inquiry_id: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
        completion_url: Optional[str] = None,
    ):
        super().__init__(f"Persona authentication required: {persona_url}")
        # Browser/QR URL for the user. This should be a Persona URL, not the
        # Brain callback endpoint used by complete_persona_auth().
        self.persona_url = persona_url
        self.inquiry_id = inquiry_id
        self.payload = payload or {}
        self.completion_url = completion_url or self.payload.get("completion_url")


class BrainReauthenticationRequired(RuntimeError):
    """Raised when a consultant session expires and user-gated auth is required."""

    def __init__(self, message: str = "Brain re-authentication required"):
        super().__init__(message)


class BrainRateLimited(RuntimeError):
    """Raised when Brain returns 429 on POST /authentication.

    Callers (GUI) should surface the message and block further link requests
    for at least `retry_after` seconds instead of retrying silently.
    """

    def __init__(self, message: str, *, retry_after: float = 60.0):
        super().__init__(message)
        self.retry_after = max(float(retry_after), 1.0)


class YearlyStatsNotReady(TimeoutError):
    """Brain's IS yearly-stats recordset has not materialized within the budget.

    Distinct from a hard failure: the alpha may well be valid — the recordset
    simply is not ready yet. Callers should mark such alphas *pending* and
    re-check them later instead of rejecting them permanently. Subclasses
    ``TimeoutError`` so existing ``except TimeoutError`` handlers still catch it.
    """


class RecordsetNotReady(RuntimeError):
    """Brain accepted the request but has not materialized the recordset yet."""

    def __init__(self, alpha_id: str, recordset: str, detail: str = ""):
        self.alpha_id = alpha_id
        self.recordset = recordset
        super().__init__(
            f"recordset {recordset!r} chưa sẵn sàng cho alpha {alpha_id}"
            + (f": {detail}" if detail else "")
        )


_DEPRECATED_POLL_TIMEOUT_WARNED = False


def _parse_retry_after(response: "requests.Response", default: float = 30.0) -> float:
    """Parse `Retry-After` header into seconds.

    Brain may emit either an integer/float (seconds) or an HTTP-date.
    Falls back to `default` when the header is absent or unparsable.
    """
    raw = response.headers.get("Retry-After") if response is not None else None
    if not raw:
        return default
    raw = raw.strip()
    try:
        return max(1.0, float(raw))
    except ValueError:
        try:
            target = email.utils.parsedate_to_datetime(raw)
            if target is None:
                return default
            now = datetime.now(target.tzinfo or timezone.utc)
            delta = (target - now).total_seconds()
            return max(1.0, delta)
        except Exception:
            return default


@dataclass
class SimulationResult:
    """Result of a simulation run."""
    alpha_id: Optional[str] = None
    status: str = "PENDING"  # COMPLETE, FAIL, ERROR
    metrics: Dict[str, float] = field(default_factory=dict)
    error_message: Optional[str] = None


@dataclass(frozen=True)
class CorrelationReading:
    """Measured SuperAlpha correlations and the provenance of each value."""

    self_correlation: Optional[float]
    prod_correlation: Optional[float]
    self_source: str = "unknown"
    prod_source: str = "unknown"
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def source(self) -> str:
        sources = {self.self_source, self.prod_source} - {"unknown"}
        if "endpoint" in sources:
            return "endpoint"
        if "check" in sources:
            return "check"
        return "local_pnl" if "local_pnl" in sources else "unknown"

    @property
    def self_ready(self) -> bool:
        return self.self_correlation is not None and self.self_source in {
            "endpoint",
            "check",
            "local_pnl",
        }

    @property
    def prod_ready(self) -> bool:
        return self.prod_correlation is not None and self.prod_source in {
            "endpoint",
            "check",
        }


@dataclass
class _SharedAuthState:
    """Authentication control-plane shared by clients for one Brain profile.

    HTTP transports deliberately stay client-local so independent jobs (for
    example Ensemble simulation and Auto Submit alpha maintenance) can make
    requests concurrently.  Only the Persona challenge and cookie-file write
    lock are shared: Brain invalidates the previous Persona link whenever a
    second credential login is started for the same account.
    """

    lock: Any = field(default_factory=threading.RLock)
    complete_event: threading.Event = field(default_factory=threading.Event)
    pending_persona_auth: Optional[PersonaAuthRequired] = None
    last_persona_challenge_time: float = 0.0
    session_generation: int = 0


_SHARED_AUTH_STATES_LOCK = threading.Lock()
_SHARED_AUTH_STATES: dict[tuple[str, str, str], _SharedAuthState] = {}


def _shared_auth_state(
    *,
    base_url: str,
    session_path: Path,
    username: Optional[str],
) -> _SharedAuthState:
    key = (
        str(base_url or "").rstrip("/").lower(),
        os.path.normcase(str(session_path)),
        str(username or "").strip().lower(),
    )
    with _SHARED_AUTH_STATES_LOCK:
        state = _SHARED_AUTH_STATES.get(key)
        if state is None:
            state = _SharedAuthState()
            _SHARED_AUTH_STATES[key] = state
        return state


class BrainClient:
    """
    Thread-safe HTTP client for WorldQuant Brain API.

    Session cookies are persisted to disk so that a successful login
    (including after Persona face-scan) survives process restarts and
    Streamlit page reruns — no need to authenticate again until the
    server-side session expires.

    Usage:
        config = BrainConfig(username="...", password="...")
        client = BrainClient(config)
        client.authenticate()          # skipped automatically if a valid
                                       # cookie already exists on disk

        submitted = client.get_submitted_alphas(status="ACTIVE")
    """
    # Kept as a class attribute for backwards-compatible introspection only.
    # Every instance shadows it in __init__; sharing a thread-local transport
    # between two BrainClient objects couples otherwise independent jobs.
    _thread_local = threading.local()

    def __init__(self, config: Optional[BrainConfig] = None):
        if config is None:
            config = BrainConfig.from_env()

        self.base_url = config.api_base_url
        self.username = config.username
        self.password = config.password
        self.account_mode = config.account_mode
        self.session_path = Path(config.session_path).expanduser().resolve()
        self.auth_expiry_seconds = int(getattr(config, "auth_expiry_seconds", 14400))

        self._thread_local = threading.local()
        self._shared_auth = _shared_auth_state(
            base_url=self.base_url,
            session_path=self.session_path,
            username=self.username,
        )
        self._authenticated_threads: set = set()
        self._session_generation = self._shared_auth.session_generation
        self._persona_challenge_cooldown_seconds: float = float(
            os.getenv("BRAIN_PERSONA_CHALLENGE_COOLDOWN", "5.0")
        )
        # Throttle: prevent burst POST /simulations triggering 429
        self._submit_lock = threading.Lock()
        self._last_submit_time: float = 0.0
        self._submit_baseline_interval: float = float(os.getenv("BRAIN_SUBMIT_MIN_INTERVAL", "1.5"))
        self._submit_min_interval: float = self._submit_baseline_interval
        # Adaptive throttling: count 429s in a rolling window and back off.
        self._submit_max_interval: float = float(os.getenv("BRAIN_SUBMIT_MAX_INTERVAL", "30.0"))
        self._throttle_window_seconds: float = float(os.getenv("BRAIN_THROTTLE_WINDOW", "60.0"))
        self._throttle_429_threshold: int = int(os.getenv("BRAIN_THROTTLE_429_THRESHOLD", "3"))
        self._throttle_relax_idle_seconds: float = float(os.getenv("BRAIN_THROTTLE_RELAX_IDLE", "600.0"))
        # P4: hard cooldown floor applied on EVERY 429, even isolated ones.
        # Brain's rate-limit window is ~60s, so any 429 means the next submit
        # within that window will likely 429 again. Force all workers to wait.
        self._submit_429_cooldown_floor: float = float(os.getenv("BRAIN_429_COOLDOWN_FLOOR", "30.0"))
        self._throttle_lock = threading.Lock()
        self._recent_429_times: deque = deque()
        self._last_429_time: float = 0.0
        # Global cooldown: when a 429 lands, all submits wait until this monotonic time.
        self._next_allowed_submit_time: float = 0.0
        if not self.username or not self.password:
            logger.warning("Brain API credentials not found. Client will not work.")

        # Eagerly try to restore a previously-saved session so that
        # authenticate() can detect it is already authenticated.
        self._load_session_from_disk_if_changed()

    @property
    def _auth_lock(self):
        return self._shared_auth.lock

    @property
    def _auth_complete_event(self) -> threading.Event:
        return self._shared_auth.complete_event

    @property
    def _pending_persona_auth(self) -> Optional[PersonaAuthRequired]:
        return self._shared_auth.pending_persona_auth

    @_pending_persona_auth.setter
    def _pending_persona_auth(self, value: Optional[PersonaAuthRequired]) -> None:
        self._shared_auth.pending_persona_auth = value

    @property
    def _last_persona_challenge_time(self) -> float:
        return self._shared_auth.last_persona_challenge_time

    @_last_persona_challenge_time.setter
    def _last_persona_challenge_time(self, value: float) -> None:
        self._shared_auth.last_persona_challenge_time = float(value)

    def _log_auth_event(self, message: str) -> None:
        """Append sanitized auth diagnostics to a local debug log."""
        try:
            log_path = self.session_path.parent / "brain_auth_events.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
            log_path.open("a", encoding="utf-8").write(f"{timestamp} {message}\n")
        except OSError:
            pass

    # ------------------------------------------------------------------
    # Adaptive throttling (P2)
    # ------------------------------------------------------------------

    def _record_429(self, retry_after: Optional[float] = None) -> float:
        """Record a 429 hit, adapt submit interval and global cooldown.

        Returns the cooldown wait time (seconds) callers should respect.
        """
        now = time.monotonic()
        with self._throttle_lock:
            self._last_429_time = now
            self._recent_429_times.append(now)
            cutoff = now - self._throttle_window_seconds
            while self._recent_429_times and self._recent_429_times[0] < cutoff:
                self._recent_429_times.popleft()

            count = len(self._recent_429_times)
            if count > self._throttle_429_threshold:
                old_interval = self._submit_min_interval
                self._submit_min_interval = min(
                    self._submit_min_interval * 2.0,
                    self._submit_max_interval,
                )
                if self._submit_min_interval != old_interval:
                    logger.warning(
                        "[Throttle] %d 429s in %.0fs → submit interval %.2fs → %.2fs",
                        count, self._throttle_window_seconds,
                        old_interval, self._submit_min_interval,
                    )

            # P4: floor the cooldown so every 429 forces all workers to back off
            # for at least `_submit_429_cooldown_floor` seconds, even if it's a
            # single isolated 429 that doesn't trip the burst threshold above.
            if retry_after and retry_after > 0:
                cooldown = max(retry_after, self._submit_429_cooldown_floor)
            else:
                cooldown = max(self._submit_min_interval, self._submit_429_cooldown_floor)
            self._next_allowed_submit_time = max(
                self._next_allowed_submit_time, now + cooldown
            )
            logger.warning(
                "[Throttle] 429 hit → global cooldown %.1fs (recent 429s in %.0fs: %d)",
                cooldown, self._throttle_window_seconds, count,
            )
            return cooldown

    def _maybe_relax_throttle(self) -> None:
        """If no 429 for `_throttle_relax_idle_seconds`, halve interval back to baseline."""
        if self._submit_min_interval <= self._submit_baseline_interval:
            return
        now = time.monotonic()
        with self._throttle_lock:
            if self._last_429_time <= 0:
                return
            if now - self._last_429_time < self._throttle_relax_idle_seconds:
                return
            old_interval = self._submit_min_interval
            self._submit_min_interval = max(
                self._submit_baseline_interval,
                self._submit_min_interval / 2.0,
            )
            self._last_429_time = now  # restart idle window after each relaxation step
            if self._submit_min_interval != old_interval:
                logger.info(
                    "[Throttle] No 429 for %.0fs → relaxing submit interval %.2fs → %.2fs",
                    self._throttle_relax_idle_seconds,
                    old_interval, self._submit_min_interval,
                )

    # ------------------------------------------------------------------
    # Session / cookie management
    # ------------------------------------------------------------------

    @property
    def session(self) -> requests.Session:
        self._sync_session_generation()
        if not hasattr(self._thread_local, "session"):
            self._thread_local.session = requests.Session()
            self._thread_local.session.verify = False
            # Reload cookies into the new thread-local session.
            self._restore_cookies_to_session(self._thread_local.session)
        return self._thread_local.session

    def _sync_session_generation(self) -> None:
        """Drop client-local cookies after a process-wide session reset."""
        generation = int(self._shared_auth.session_generation)
        if self._session_generation == generation:
            return
        self._authenticated_threads.clear()
        self._close_current_thread_session()
        self._session_generation = generation

    def _close_current_thread_session(self) -> None:
        """Drop only this client's transport for the calling worker thread."""
        sess = getattr(self._thread_local, "session", None)
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass
            try:
                del self._thread_local.session
            except AttributeError:
                pass
        if hasattr(self._thread_local, "loaded_session_signature"):
            del self._thread_local.loaded_session_signature

    @staticmethod
    def _is_cookie_expired(cookie_data: dict) -> bool:
        """Return True if the cookie's expires timestamp is in the past."""
        expires = cookie_data.get("expires")
        if expires is None:
            return False  # session cookie — no expiry
        try:
            return int(expires) < int(time.time())
        except (TypeError, ValueError):
            return False

    def _restore_cookies_to_session(self, sess: requests.Session) -> None:
        """Copy non-expired cookies from the shared session file into a session object."""
        if not self.session_path.exists():
            return
        try:
            payload = json.loads(self.session_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return
        if payload.get("base_url", "").rstrip("/") != self.base_url.rstrip("/"):
            return
        for cookie in payload.get("cookies", []):
            if self._is_cookie_expired(cookie):
                logger.debug("Skipping expired cookie '%s'", cookie.get("name"))
                continue
            sess.cookies.set(
                cookie["name"],
                cookie["value"],
                domain=cookie.get("domain"),
                path=cookie.get("path", "/"),
            )

    def _session_file_signature(self) -> Optional[tuple]:
        if not self.session_path.exists():
            return None
        st = self.session_path.stat()
        return (int(st.st_mtime_ns), int(st.st_size))

    def _load_session_from_disk_if_changed(self, *, force: bool = False) -> bool:
        """
        Load cookies from disk into the current thread-local session if the
        file has changed since last load.  Returns True when cookies were
        actually reloaded.
        """
        signature = self._session_file_signature()
        if signature is None:
            if force:
                self._thread_local.loaded_session_signature = None
            return False
        loaded_signature = getattr(
            self._thread_local,
            "loaded_session_signature",
            None,
        )
        if not force and signature == loaded_signature:
            return False
        try:
            payload = json.loads(self.session_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            # Do not memoize a failed/partial read. Another BrainClient may be
            # atomically replacing the shared cookie file at this instant.
            return False
        if payload.get("base_url", "").rstrip("/") != self.base_url.rstrip("/"):
            self._thread_local.loaded_session_signature = signature
            return False

        # A changed cookie file means another task completed authentication.
        # Recreate this worker's connection pool so sockets established under
        # the old auth epoch cannot linger in CLOSE_WAIT or keep stale cookies.
        if loaded_signature is not None and signature != loaded_signature:
            self._close_current_thread_session()

        # Apply non-expired cookies to this client's thread-local session.
        sess = self._thread_local.session if hasattr(self._thread_local, "session") else None
        if sess is None:
            sess = requests.Session()
            sess.verify = False
            self._thread_local.session = sess
        sess.cookies.clear()
        loaded_any = False
        for cookie in payload.get("cookies", []):
            if self._is_cookie_expired(cookie):
                logger.info(
                    "Skipping expired cookie '%s' (expired at %s)",
                    cookie.get("name"),
                    cookie.get("expires"),
                )
                continue
            sess.cookies.set(
                cookie["name"],
                cookie["value"],
                domain=cookie.get("domain"),
                path=cookie.get("path", "/"),
            )
            loaded_any = True
        self._thread_local.loaded_session_signature = signature
        if loaded_any:
            logger.debug("Session cookies restored from %s", self.session_path)
        else:
            logger.info("All cookies in %s are expired — full re-authentication required.", self.session_path)
        return loaded_any

    def _save_session_to_disk(self) -> None:
        """Persist session cookies to disk for reuse across restarts."""
        self.session_path.parent.mkdir(parents=True, exist_ok=True)
        cookies = [
            {
                "name": c.name,
                "value": c.value,
                "domain": c.domain,
                "path": c.path,
                "secure": c.secure,
                "expires": c.expires,
            }
            for c in self.session.cookies
        ]
        if not cookies:
            logger.warning(
                "Brain session authenticated but no cookies were present; "
                "not overwriting %s with an empty session cache.",
                self.session_path,
            )
            self._log_auth_event("skip_save_empty_cookie_cache")
            return
        payload = {
            "base_url": self.base_url,
            "cookies": cookies,
        }
        # Multiple independent jobs share the cookie cache but not transports.
        # Replace the file atomically so a concurrent reader never sees half
        # of another client's JSON write.
        temp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.session_path.parent,
                prefix=f".{self.session_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                json.dump(payload, handle, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
                temp_path = Path(handle.name)
            os.replace(temp_path, self.session_path)
            temp_path = None
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass
        self._thread_local.loaded_session_signature = self._session_file_signature()
        logger.info("Session saved to %s", self.session_path)
        self._log_auth_event(f"session_saved cookies={len(cookies)}")

    def reset_authenticated_session(self) -> bool:
        """Forget persisted and in-memory auth so the next login starts fresh.

        Returns ``True`` when a persisted cookie file was removed.  The shared
        generation invalidates cookies held by other BrainClient instances in
        this Python process the next time they are used.
        """
        with self._auth_lock:
            existed = self.session_path.is_file()
            self.session_path.unlink(missing_ok=True)
            self._pending_persona_auth = None
            self._last_persona_challenge_time = 0.0
            self._shared_auth.session_generation += 1
            self._auth_complete_event.set()
            self._sync_session_generation()
            self._log_auth_event(
                "session_reset removed_persisted_cookie=" + str(existed).lower()
            )
            return existed

    def _is_session_authenticated(self) -> bool:
        """
        Quick check: does the server consider our current cookies valid?
        GET /authentication returns 200 (with user payload) when authenticated,
        204 when not authenticated.
        """
        try:
            previous_auth = getattr(self.session, "auth", None)
            self.session.auth = None
            resp = self.session.get(
                f"{self.base_url}/authentication", timeout=15
            )
            return resp.status_code == 200
        except requests.RequestException:
            return False
        finally:
            self.session.auth = previous_auth

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    @property
    def authenticated(self) -> bool:
        self._sync_session_generation()
        return threading.current_thread().ident in self._authenticated_threads

    def _restore_authenticated_session_locked(self, *, force: bool = False) -> bool:
        """Restore and probe existing cookies without POSTing credentials."""
        thread_id = threading.current_thread().ident
        self._load_session_from_disk_if_changed(force=force)
        if self._is_session_authenticated():
            self._authenticated_threads.add(thread_id)
            logger.info(
                "[Thread-%s] Session already valid (restored from disk).", thread_id
            )
            return True
        self._authenticated_threads.discard(thread_id)
        return False

    def restore_authenticated_session(self, *, force: bool = True) -> bool:
        """
        Check existing Brain cookies without starting a full login.

        This never POSTs credentials, so it cannot create a new Persona inquiry
        or face-scan link.
        """
        with self._auth_lock:
            return self._restore_authenticated_session_locked(force=force)

    def authenticate_or_raise_pending_persona(self):
        """Authenticate without waiting behind an existing Persona challenge.

        Interactive callers (the Streamlit Auth panel and its worker gate)
        need to attach to the challenge that already exists.  Calling the
        regular :meth:`authenticate` method here can wait up to 200 seconds
        for that challenge to finish, hiding its URL from the caller and
        making the UI incorrectly report that the link request stalled.

        Holding the shared re-entrant auth lock makes the check and possible
        credential POST atomic across every ``BrainClient`` for this account.
        """
        with self._auth_lock:
            if self._restore_authenticated_session_locked():
                return
            pending = self._pending_persona_auth
            if pending is not None:
                raise pending
            self.authenticate()

    def authenticate(self):
        """
        Authenticate with WorldQuant Brain API (thread-safe).

        Strategy:
        1. If the current thread already authenticated this session → return.
        2. Reload cookies from disk in case another process saved a fresh cookie.
        3. Probe GET /authentication — if the server accepts our cookies → mark
           authenticated and return (no password round-trip needed).
        4. Otherwise POST /authentication with Basic credentials.
        5. If the server returns 401 + WWW-Authenticate: persona → raise
           PersonaAuthRequired so the caller can show the UI flow.
        """
        self._sync_session_generation()
        if not self.username or not self.password:
            raise ValueError("Missing Brain API credentials")

        thread_id = threading.current_thread().ident

        # Step 1: already done in this thread?
        if thread_id in self._authenticated_threads:
            return

        while True:
            # Check if session is already authenticated or if we need to wait
            with self._auth_lock:
                if self._restore_authenticated_session_locked():
                    return

                if self._pending_persona_auth is not None:
                    waiting = True
                else:
                    waiting = False
                    self._auth_complete_event.clear()

            if waiting:
                logger.info("[Thread-%s] Persona authentication already in progress. Waiting...", thread_id)
                self._auth_complete_event.wait(timeout=200)
                with self._auth_lock:
                    if self._restore_authenticated_session_locked():
                        return
                    if self._pending_persona_auth is None:
                        # The challenge we were waiting on is gone (cleared on
                        # expiry) and the session is still not valid. NEVER
                        # re-raise the stale PersonaAuthRequired here: its
                        # inquiry is dead and re-rendering its QR would make
                        # the user scan a link Brain no longer accepts.
                        raise BrainReauthenticationRequired(
                            "Brain consultant session expired; user confirmation is required."
                        )
                continue

            # Perform full credential login under lock
            with self._auth_lock:
                # Double-check under lock
                if self._restore_authenticated_session_locked():
                    return
                if self._pending_persona_auth is not None:
                    continue
                if (
                    self._last_persona_challenge_time > 0
                    and time.monotonic() - self._last_persona_challenge_time
                    < self._persona_challenge_cooldown_seconds
                ):
                    raise BrainReauthenticationRequired(
                        "Brain consultant session expired; user confirmation is required."
                    )

                auth_url = f"{self.base_url}/authentication"
                logger.info("[Thread-%s] Authenticating as %s...", thread_id, self.username)

                try:
                    self.session.verify = False
                    self.session.auth = None
                    auth = HTTPBasicAuth(self.username, self.password)
                    response = self.session.post(
                        auth_url,
                        auth=auth,
                        json={"expiry": self.auth_expiry_seconds},
                        timeout=30,
                    )
                    self.session.auth = None
                    response_data = self._safe_json(response)

                    # Step 5: Persona challenge
                    if "inquiry" in response_data:
                        inquiry_id = str(response_data.get("inquiry") or "")
                        location = response.headers.get("Location", "")
                        self._log_auth_event(f"persona_challenge inquiry={inquiry_id} mode=json")
                        persona_url = self._resolve_persona_browser_url(inquiry_id)
                        completion_url = (
                            urllib.parse.urljoin(getattr(response, "url", auth_url), location)
                            if location
                            else f"{self.base_url}/persona"
                        )
                        completion_payload = dict(response_data)
                        logger.warning(
                            "Action Required: Complete biometric authentication at %s",
                            persona_url,
                        )
                        self._log_auth_event(f"persona_required inquiry={inquiry_id} mode=json")
                        exc = PersonaAuthRequired(
                            persona_url,
                            inquiry_id=inquiry_id,
                            payload={
                                "inquiry": inquiry_id,
                                "persona_url": persona_url,
                                "completion_url": completion_url,
                                "completion_payload": completion_payload if not location else None,
                            },
                            completion_url=completion_url,
                        )
                        self._last_persona_challenge_time = time.monotonic()
                        self._pending_persona_auth = exc
                        raise exc

                    if (
                        response.status_code == 401
                        and "persona" in response.headers.get("WWW-Authenticate", "").lower()
                    ):
                        location = response.headers.get("Location", "")
                        if location:
                            completion_url = urllib.parse.urljoin(getattr(response, "url", auth_url), location)
                            inquiry_id = self._persona_inquiry_from_url(completion_url)
                            self._log_auth_event(
                                f"persona_challenge inquiry={inquiry_id or '-'} mode=location"
                            )
                            persona_url = (
                                self._resolve_persona_browser_url(inquiry_id)
                                if inquiry_id
                                else completion_url
                            )
                            payload = dict(response_data)
                            payload["persona_url"] = persona_url
                            payload["completion_url"] = completion_url
                            if inquiry_id:
                                payload["inquiry"] = inquiry_id
                            logger.warning(
                                "Action Required: Complete biometric authentication at %s",
                                persona_url,
                            )
                            self._log_auth_event(
                                f"persona_required inquiry={inquiry_id or '-'} mode=location"
                            )
                            exc = PersonaAuthRequired(
                                persona_url,
                                inquiry_id=inquiry_id,
                                payload=payload,
                                completion_url=completion_url,
                            )
                            self._last_persona_challenge_time = time.monotonic()
                            self._pending_persona_auth = exc
                            raise exc

                    if response.status_code == 429:
                        try:
                            retry_after = float(response.headers.get("Retry-After", "") or 60.0)
                        except (TypeError, ValueError):
                            retry_after = 60.0
                        self._log_auth_event(f"auth_rate_limited retry_after={retry_after}")
                        raise BrainRateLimited(
                            "Brain is rate-limiting authentication (429). "
                            f"Wait ~{int(retry_after)}s before requesting a new face scan link.",
                            retry_after=retry_after,
                        )

                    response.raise_for_status()
                    self._mark_authenticated()
                    logger.info("[Thread-%s] Authentication successful.", thread_id)
                    return

                except requests.RequestException as e:
                    logger.error("[Thread-%s] Authentication failed: %s", thread_id, e)
                    raise

    @staticmethod
    def _safe_json(response: requests.Response) -> Dict[str, Any]:
        try:
            data = response.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _find_url(value: Any) -> Optional[str]:
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value
        if isinstance(value, dict):
            for key in (
                "one_time_link",
                "oneTimeLink",
                "one-time-link",
                "url",
                "link",
                "href",
            ):
                found = BrainClient._find_url(value.get(key))
                if found:
                    return found
            for nested in value.values():
                found = BrainClient._find_url(nested)
                if found:
                    return found
        if isinstance(value, list):
            for item in value:
                found = BrainClient._find_url(item)
                if found:
                    return found
        return None

    @staticmethod
    def _extract_csrf_token(html: str, session: requests.Session) -> Optional[str]:
        csrf_match = re.search(
            r'<meta\s+name=["\']csrf-token["\']\s+content=["\']([^"\']+)["\']',
            html or "",
            re.IGNORECASE,
        )
        if csrf_match:
            return csrf_match.group(1)
        return session.cookies.get("csrf-token") or session.cookies.get("XSRF-TOKEN")

    @staticmethod
    def _persona_verify_url(inquiry_id: str) -> str:
        return (
            "https://withpersona.com/verify?"
            f"inquiry-id={urllib.parse.quote(str(inquiry_id), safe='')}"
        )

    @staticmethod
    def _persona_link_url(inquiry_id: str) -> str:
        quoted_id = urllib.parse.quote(str(inquiry_id), safe="")
        return (
            "https://withpersona.com/api/internal/verify/v1/inquiries/"
            f"{quoted_id}/generate-one-time-link"
        )

    @staticmethod
    def _persona_inquiry_from_url(url: str) -> Optional[str]:
        try:
            parsed = urllib.parse.urlparse(url)
        except ValueError:
            return None
        query = urllib.parse.parse_qs(parsed.query)
        for key in ("inquiry", "inquiry_id", "inquiry-id"):
            value = query.get(key)
            if value:
                return str(value[0])
        return None

    def _resolve_persona_browser_url(self, inquiry_id: str) -> str:
        """
        Build the URL users should open for the face scan.

        Brain returns an inquiry id, but opening the Brain callback URL in a
        browser produces 404.  The browser/QR target is a Persona verify URL or
        a one-time Persona link generated from that inquiry.
        """
        verify_url = self._persona_verify_url(inquiry_id)
        persona_session = requests.Session()
        persona_session.verify = False
        persona_session.headers.update({
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "User-Agent": "Mozilla/5.0",
        })

        try:
            verify_response = persona_session.get(
                verify_url,
                timeout=PERSONA_LINK_RESOLVE_TIMEOUT_SECONDS,
            )
            if verify_response.status_code >= 400:
                return verify_url
            csrf_token = self._extract_csrf_token(verify_response.text, persona_session)

            headers = {
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "Origin": "https://withpersona.com",
                "Referer": verify_url,
                "User-Agent": "Mozilla/5.0",
            }
            persona_cookie = os.getenv("PERSONA_COOKIE")
            persona_auth = os.getenv("PERSONA_AUTHORIZATION")
            persona_csrf = os.getenv("PERSONA_CSRF_TOKEN")
            if persona_cookie:
                headers["Cookie"] = persona_cookie
            if persona_auth:
                headers["Authorization"] = persona_auth
            if persona_csrf:
                headers["X-CSRF-Token"] = persona_csrf
            elif csrf_token:
                headers["X-CSRF-Token"] = csrf_token

            response = persona_session.post(
                self._persona_link_url(inquiry_id),
                headers=headers,
                json={},
                timeout=PERSONA_LINK_RESOLVE_TIMEOUT_SECONDS,
            )
            if response.status_code >= 400:
                logger.info(
                    "Persona one-time-link endpoint returned %s; using verify URL.",
                    response.status_code,
                )
                return verify_url
            data = self._safe_json(response) or {"raw": response.text}
            return self._find_url(data) or verify_url
        except requests.RequestException as exc:
            logger.info("Could not generate Persona one-time link: %s", exc)
            return verify_url

    def _persona_callback_url(self, persona_auth: str | Dict[str, Any]) -> str:
        if isinstance(persona_auth, str):
            return persona_auth
        persona_url = (
            persona_auth.get("completion_url")
            or persona_auth.get("callback_url")
            or persona_auth.get("persona_url")
            or persona_auth.get("url")
        )
        if persona_url:
            return str(persona_url)
        inquiry_id = str(persona_auth.get("inquiry") or persona_auth.get("inquiry_id") or "").strip()
        if not inquiry_id:
            raise ValueError("Missing Persona inquiry id")
        return f"{self.base_url}/persona"

    def _persona_completion_payload(self, persona_auth: str | Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(persona_auth, dict):
            return None
        if "completion_payload" in persona_auth and persona_auth.get("completion_payload") is None:
            return None
        payload = persona_auth.get("completion_payload")
        if isinstance(payload, dict):
            return payload
        if "inquiry" in persona_auth:
            return {"inquiry": persona_auth["inquiry"]}
        return None

    def _complete_persona_by_reauth(self) -> bool:
        """After Persona is completed, Brain may accept a fresh credential POST."""
        if not self.username or not self.password:
            return False
        auth_url = f"{self.base_url}/authentication"
        try:
            self.session.auth = None
            response = self.session.post(
                auth_url,
                auth=HTTPBasicAuth(self.username, self.password),
                json={"expiry": self.auth_expiry_seconds},
                timeout=30,
            )
            self.session.auth = None
        except requests.RequestException as exc:
            self._log_auth_event(f"persona_reauth_request_error type={exc.__class__.__name__}")
            return False

        data = self._safe_json(response)
        self._log_auth_event(
            "persona_reauth "
            f"status={response.status_code} "
            f"has_user={bool(data.get('user'))} "
            f"has_inquiry={bool(data.get('inquiry'))}"
        )
        if response.status_code >= 400 or data.get("inquiry"):
            return False
        if self._is_session_authenticated():
            self._mark_authenticated()
            return True
        return False

    def _mark_authenticated(self) -> None:
        thread_id = threading.current_thread().ident
        self._authenticated_threads.add(thread_id)
        self._save_session_to_disk()
        self._pending_persona_auth = None
        self._last_persona_challenge_time = 0.0
        self._auth_complete_event.set()

    def _clear_pending_persona_auth(self) -> None:
        """Clear the pending persona challenge and signal any waiting threads."""
        with self._auth_lock:
            self._pending_persona_auth = None
            self._auth_complete_event.set()

    def _complete_persona_callback(self, persona_auth: str | Dict[str, Any]) -> bool:
        persona_url = self._persona_callback_url(persona_auth)
        completion_payload = self._persona_completion_payload(persona_auth)
        try:
            if completion_payload is None:
                response = self.session.post(persona_url, timeout=30)
            else:
                response = self.session.post(persona_url, json=completion_payload, timeout=30)
        except requests.RequestException:
            return False

        responses = [response]
        self._log_auth_event(f"persona_callback status={response.status_code} url={persona_url}")
        if response.status_code not in {200, 201, 204} and isinstance(persona_auth, dict):
            inquiry_id = str(persona_auth.get("inquiry") or persona_auth.get("inquiry_id") or "").strip()
            if inquiry_id and "?" not in persona_url:
                fallback_url = f"{self.base_url}/persona?inquiry={urllib.parse.quote(inquiry_id)}"
                try:
                    fallback_response = self.session.post(fallback_url, timeout=30)
                    responses.append(fallback_response)
                    self._log_auth_event(
                        f"persona_callback_fallback status={fallback_response.status_code} url={fallback_url}"
                    )
                except requests.RequestException:
                    self._log_auth_event("persona_callback_fallback request_error")
                    pass
            # NOTE: do NOT post to the withpersona.com page (persona_url/display_url).
            # It is a plain web page that always returns 200, which previously
            # masked callback failures as success and triggered a credential
            # re-auth that created a NEW inquiry every poll cycle — invalidating
            # the QR code the user was scanning.

        # Only Brain API callback responses count as success. Re-auth with
        # credentials is allowed only AFTER the callback succeeded; calling it
        # on failure makes Brain issue a fresh inquiry and kills the active scan.
        if any(resp.status_code in {200, 201, 204} for resp in responses):
            if self._is_session_authenticated():
                self._mark_authenticated()
                return True
            if self._complete_persona_by_reauth():
                return True
        return False

    def complete_persona_auth(
        self,
        persona_auth: str | Dict[str, Any],
        *,
        timeout_seconds: float = 180,
        poll_interval_seconds: float = 3,
    ):
        """
        Complete a pending Persona biometric authentication challenge.

        Called after the user finishes the face-scan in the browser. For JSON
        inquiry challenges this posts the original inquiry payload back to
        POST /persona; for Location-based challenges it posts the callback URL
        Brain provided. A query-string fallback is kept for older flows.
        """
        if not persona_auth:
            raise ValueError("Missing Persona authentication data")

        with self._auth_lock:
            deadline = time.monotonic() + max(float(timeout_seconds), 0.0)
            while True:
                if self._complete_persona_callback(persona_auth):
                    logger.info("[Thread-%s] Persona authentication successful.", threading.current_thread().ident)
                    return
                if time.monotonic() >= deadline:
                    break
                sleep_for = min(float(poll_interval_seconds), max(deadline - time.monotonic(), 0.0))
                if sleep_for > 0:
                    time.sleep(sleep_for)
            
            # If we timed out and failed: keep _pending_persona_auth intact.
            # Clearing it here broke authenticate()'s dedupe — every failed
            # 5s poll wiped the pending challenge, so concurrent worker
            # threads each POSTed credentials and Brain minted a NEW face-scan
            # link per call (rate-limit spiral). The pending challenge is only
            # cleared on success (_mark_authenticated) or via the explicit
            # _clear_pending_persona_auth() when the link expires.
            raise RuntimeError(
                "Persona authentication was not accepted by Brain yet. "
                "Finish the face scan in the browser, then click Complete face auth again."
            )

    def probe_self(self) -> Dict[str, Any]:
        """Probe the authenticated Brain session with GET /users/self."""
        response = self.session.get(f"{self.base_url}/users/self", timeout=30)
        response.raise_for_status()
        return response.json()

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------

    def _request_with_retry(
        self,
        method: str,
        url: str,
        max_backoff_retries: int = 4,
        *,
        stop_event: Optional[threading.Event] = None,
        max_elapsed_seconds: Optional[float] = None,
        **kwargs,
    ) -> requests.Response:
        """Handle transient HTTP errors while remaining cooperatively cancellable."""
        last_exception = None
        started_at = time.monotonic()
        deadline = (
            started_at + max(float(max_elapsed_seconds), 0.0)
            if max_elapsed_seconds is not None
            else None
        )

        def remaining_seconds() -> Optional[float]:
            if deadline is None:
                return None
            return deadline - time.monotonic()

        def raise_deadline_timeout() -> None:
            raise requests.exceptions.Timeout(
                f"{method} {url} exceeded its {float(max_elapsed_seconds):.1f}s deadline"
            )

        def raise_if_deadline_exhausted() -> None:
            remaining = remaining_seconds()
            if remaining is not None and remaining <= 0:
                raise_deadline_timeout()

        def bounded_sleep(seconds: float, context: str) -> None:
            remaining = remaining_seconds()
            wait = max(float(seconds), 0.0)
            deadline_limited = False
            if remaining is not None:
                if remaining <= 0:
                    raise_if_deadline_exhausted()
                if wait >= remaining:
                    wait = remaining
                    deadline_limited = True
            self._sleep_interruptibly(wait, stop_event, context)
            # Windows may wake a short sleep slightly before its deadline. If
            # the requested backoff was clipped to the remaining budget, the
            # operation is finished regardless of that clock-resolution noise;
            # do not send another HTTP request in the leftover fraction.
            if deadline_limited:
                raise_deadline_timeout()
            raise_if_deadline_exhausted()

        if "timeout" not in kwargs:
            if stop_event is None:
                kwargs["timeout"] = 60
            else:
                # requests cannot abort an in-flight socket from another
                # thread. A bounded connect/read timeout gives Stop a firm
                # upper bound before this loop checks the event again.
                cancel_timeout = max(
                    1.0,
                    float(os.getenv("BRAIN_CANCEL_REQUEST_TIMEOUT", "10.0")),
                )
                kwargs["timeout"] = (cancel_timeout, cancel_timeout)

        for attempt in range(max_backoff_retries):
            self._raise_if_stop_requested(stop_event, f"{method} {url}")
            raise_if_deadline_exhausted()
            request_kwargs = dict(kwargs)
            remaining = remaining_seconds()
            if remaining is not None:
                timeout = request_kwargs.get("timeout")
                if isinstance(timeout, tuple):
                    request_kwargs["timeout"] = tuple(
                        min(float(part), max(remaining, 0.001))
                        for part in timeout
                    )
                elif timeout is not None:
                    request_kwargs["timeout"] = min(
                        float(timeout), max(remaining, 0.001)
                    )
            try:
                response = self.session.request(method, url, **request_kwargs)
            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                requests.exceptions.ChunkedEncodingError,
                requests.exceptions.SSLError,
            ) as e:
                wait_time = min(5 * (attempt + 1), 15)
                logger.warning(
                    "Network Error (%s). Sleeping %ss (Attempt %s/%s)...",
                    e.__class__.__name__,
                    wait_time,
                    attempt + 1,
                    max_backoff_retries,
                )
                bounded_sleep(
                    wait_time,
                    f"{method} {url} network retry",
                )
                last_exception = e
                self._close_current_thread_session()
                continue

            # 401 → try to reload session from disk first, then re-authenticate
            if response.status_code == 401:
                logger.info("401 received. Checking for fresh session on disk...")
                thread_id = threading.current_thread().ident
                self._authenticated_threads.discard(thread_id)
                if self.restore_authenticated_session(force=True):
                    logger.info("Session refreshed from disk — retrying request.")
                else:
                    if str(self.account_mode).strip().lower() == "consultant":
                        raise BrainReauthenticationRequired(
                            "Brain consultant session expired; user confirmation is required."
                        )
                    self.authenticate()
                continue

            # 429 / 5xx → honor Retry-After when present, else exponential
            # back-off with jitter. Phase 3: do NOT cap by min(15*attempt, 60)
            # when Brain explicitly tells us how long to wait — that cap was
            # the reason we kept hitting 429 after the cooldown supposedly ended.
            if response.status_code == 429 or response.status_code >= 500:
                retry_after = _parse_retry_after(response, default=0.0)

                if response.status_code == 429:
                    # _record_429 already enforces a cooldown floor and adapts
                    # _submit_min_interval. Use whichever wait is longer.
                    cooldown = self._record_429(
                        retry_after=retry_after if retry_after > 0 else None
                    )
                    base_wait = max(cooldown, retry_after, 15.0 * (attempt + 1))
                else:
                    # 5xx: respect Retry-After if server sent one; else short backoff.
                    base_wait = (
                        retry_after if retry_after > 0
                        else min(15.0 * (attempt + 1), 60.0)
                    )

                wait_time = base_wait + random.uniform(0, 0.5 * base_wait)
                logger.warning(
                    "HTTP %s on %s. Sleeping %.1fs (Attempt %s/%s)...",
                    response.status_code,
                    url,
                    wait_time,
                    attempt + 1,
                    max_backoff_retries,
                )
                bounded_sleep(
                    wait_time,
                    f"{method} {url} HTTP retry",
                )
                continue

            return response

        if last_exception:
            raise last_exception

        response.raise_for_status()
        return response

    # ------------------------------------------------------------------
    # Read-only alpha API (simulated / submitted / recordsets)
    # ------------------------------------------------------------------

    @staticmethod
    def _response_json_or_empty(response: requests.Response) -> Dict[str, Any]:
        try:
            payload = response.json()
        except (TypeError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}

    @staticmethod
    def _raise_if_stop_requested(
        stop_event: Optional[threading.Event],
        context: str,
    ) -> None:
        if stop_event is not None and stop_event.is_set():
            raise KeyboardInterrupt(f"{context}: stop_event set")

    def _sleep_interruptibly(
        self,
        seconds: float,
        stop_event: Optional[threading.Event],
        context: str,
    ) -> None:
        remaining = max(float(seconds), 0.0)
        while remaining > 0:
            self._raise_if_stop_requested(stop_event, context)
            chunk = min(remaining, 1.0)
            time.sleep(chunk)
            remaining -= chunk
        self._raise_if_stop_requested(stop_event, context)

    def get_submitted_alphas(
        self,
        limit: int = 100,
        offset: int = 0,
        status: Optional[str] = "ACTIVE",
        stage: str = "IS",
        max_rows: Optional[int] = None,
        progress: Optional[Any] = None,
    ) -> list[dict]:
        """Fetch submitted alphas for the authenticated Brain account.

        max_rows: dung khi du so luong (None = lay het). progress(fetched, total).
        """
        if not self.authenticated:
            self.authenticate()

        page_limit = max(1, int(limit or 100))
        page_offset = max(0, int(offset or 0))
        submitted: list[dict] = []
        stage_key = str(stage or "IS").strip().lower()

        def pick(payload: Dict[str, Any], *paths: str) -> Any:
            for path in paths:
                current: Any = payload
                for part in path.split("."):
                    if not isinstance(current, dict) or part not in current:
                        current = None
                        break
                    current = current.get(part)
                if current is not None:
                    return current
            return None

        def number_or_none(value: Any) -> Optional[float]:
            if value in (None, ""):
                return None
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        while True:
            query = {
                "limit": page_limit,
                "offset": page_offset,
                "order": "-dateCreated",
            }
            if status:
                query["status"] = str(status)
            url = f"{self.base_url}/users/self/alphas?{urllib.parse.urlencode(query)}"
            response = self._request_with_retry("GET", url)
            response.raise_for_status()
            payload = response.json()

            raw_rows = payload.get("results") if isinstance(payload, dict) else payload
            if not isinstance(raw_rows, list):
                raw_rows = []

            for row in raw_rows:
                if not isinstance(row, dict):
                    continue
                # Verified against /users/self/alphas: metrics live under is/os, expression under regular.code.
                stats_prefix = stage_key if isinstance(row.get(stage_key), dict) else "is"
                submitted.append(
                    {
                        "alpha_id": pick(row, "id", "alphaId"),
                        "expression": pick(row, "regular.code", "regular", "expression"),
                        "region": pick(row, "settings.region"),
                        "universe": pick(row, "settings.universe"),
                        "delay": pick(row, "settings.delay"),
                        "sharpe": number_or_none(pick(row, f"{stats_prefix}.sharpe", "is.sharpe", "os.sharpe")),
                        "fitness": number_or_none(pick(row, f"{stats_prefix}.fitness", "is.fitness", "os.fitness")),
                        "turnover": number_or_none(pick(row, f"{stats_prefix}.turnover", "is.turnover", "os.turnover")),
                        "returns": number_or_none(pick(row, f"{stats_prefix}.returns", "is.returns", "os.returns")),
                        "margin": number_or_none(pick(row, f"{stats_prefix}.margin", "is.margin", "os.margin")),
                        "status": pick(row, "status"),
                        "date_submitted": pick(row, "dateSubmitted", "dateCreated", "created"),
                    }
                )

            count = payload.get("count") if isinstance(payload, dict) else None
            next_url = payload.get("next") if isinstance(payload, dict) else None
            page_offset += len(raw_rows)
            if max_rows and len(submitted) >= max_rows:
                del submitted[max_rows:]
                break
            if progress is not None:
                progress(len(submitted), count if isinstance(count, int) else None)
            if not raw_rows:
                break
            if isinstance(count, int) and page_offset >= count:
                break
            if next_url is None and len(raw_rows) < page_limit:
                break

        return submitted

    def list_alpha_recordsets(
        self,
        alpha_id: str,
        *,
        stop_event: Optional[threading.Event] = None,
        max_attempts: int = 4,
        poll_interval: float = 2.0,
    ) -> Dict[str, Any]:
        """List time-series recordsets available for a Brain alpha.

        Measured 2026-08-28: the first call answers `200` with an EMPTY
        `text/html` body and `Retry-After: 1.0` while Brain materializes the
        index; the second call returns the JSON listing. Passing that empty
        first answer back verbatim is what made callers conclude "this alpha
        has no recordsets", so poll here instead of reporting an empty index.
        """
        self._raise_if_stop_requested(stop_event, "list_alpha_recordsets")
        if not self.authenticated:
            self.authenticate()

        safe_alpha_id = urllib.parse.quote(str(alpha_id or "").strip(), safe="")
        url = f"{self.base_url}/alphas/{safe_alpha_id}/recordsets"
        attempts = max(1, int(max_attempts or 1))

        for attempt in range(attempts):
            self._raise_if_stop_requested(stop_event, "list_alpha_recordsets")
            response = self._request_with_retry("GET", url, stop_event=stop_event)
            response.raise_for_status()
            payload = self._response_json_or_empty(response)
            if payload.get("results"):
                return payload
            if attempt + 1 >= attempts:
                break
            self._sleep_interruptibly(
                _parse_retry_after(response, default=poll_interval),
                stop_event,
                "list_alpha_recordsets",
            )
        return {}

    def get_alpha_recordset(
        self,
        alpha_id: str,
        recordset_name: str,
        *,
        stop_event: Optional[threading.Event] = None,
        max_attempts: int = 6,
        poll_interval: float = 5.0,
        max_wait_seconds: float = 120.0,
    ) -> Dict[str, Any]:
        """Fetch a named recordset, polling while Brain materializes it."""
        self._raise_if_stop_requested(stop_event, "get_alpha_recordset")
        if not self.authenticated:
            self.authenticate()

        safe_alpha_id = urllib.parse.quote(str(alpha_id or "").strip(), safe="")
        safe_recordset = urllib.parse.quote(str(recordset_name or "").strip(), safe="")
        if not safe_alpha_id or not safe_recordset:
            raise ValueError("get_alpha_recordset needs alpha_id and recordset_name")

        url = f"{self.base_url}/alphas/{safe_alpha_id}/recordsets/{safe_recordset}"
        attempts = max(1, int(max_attempts or 1))
        deadline = time.monotonic() + max(float(max_wait_seconds), 0.0)
        last_problem = "no response"

        for attempt in range(attempts):
            self._raise_if_stop_requested(stop_event, "get_alpha_recordset")
            if time.monotonic() >= deadline:
                last_problem = "hết ngân sách thời gian chờ"
                break

            # _request_with_retry already handles auth, 429, 5xx, and network errors.
            response = self._request_with_retry("GET", url, stop_event=stop_event)
            if response.status_code == 404:
                last_problem = "HTTP 404 khi recordset đang được sinh"
            else:
                response.raise_for_status()
                payload = self._response_json_or_empty(response)
                if isinstance(payload, dict) and payload.get("records"):
                    return payload
                last_problem = (
                    f"HTTP {response.status_code} trả {len(response.content)} byte, "
                    "chưa có records"
                )

            if attempt + 1 >= attempts:
                break
            wait = _parse_retry_after(response, default=poll_interval)
            wait = min(wait, max(deadline - time.monotonic(), 0.0))
            if wait <= 0:
                break
            self._sleep_interruptibly(wait, stop_event, "get_alpha_recordset")

        raise RecordsetNotReady(str(alpha_id), str(recordset_name), last_problem)

    def get_alpha_yearly_stats(
        self,
        alpha_id: str,
        *,
        max_attempts: int = 20,
        poll_interval: float = 3.0,
        max_wait_seconds: Optional[float] = None,
        stop_event: Optional[threading.Event] = None,
    ) -> list[Dict[str, Any]]:
        """Fetch normalized IS yearly statistics once Brain has materialized them.

        ``max_wait_seconds`` bounds the *total* wall-clock time spent polling so a
        single not-yet-materialized recordset (or a 429 storm) can never block the
        caller indefinitely. When it elapses (or ``max_attempts`` is exhausted)
        without rows, ``YearlyStatsNotReady`` is raised so callers can treat the
        alpha as *pending* and re-check it later rather than failing it.
        """
        if not self.authenticated:
            self.authenticate()

        safe_alpha_id = urllib.parse.quote(str(alpha_id or "").strip(), safe="")
        if not safe_alpha_id:
            raise ValueError("Missing alpha_id")
        url = f"{self.base_url}/alphas/{safe_alpha_id}/recordsets/yearly-stats"
        attempts = max(1, int(max_attempts or 1))
        retry_delay = max(float(poll_interval), 1.0)
        last_problem = "no response"
        deadline = (
            time.monotonic() + max(float(max_wait_seconds), 0.0)
            if max_wait_seconds and float(max_wait_seconds) > 0
            else None
        )

        def _gate_sleep(seconds: float) -> None:
            # Never sleep past the overall budget — cap each wait to the time left.
            wait = max(float(seconds), 0.0)
            if deadline is not None:
                wait = min(wait, max(deadline - time.monotonic(), 0.0))
            if wait > 0:
                self._sleep_interruptibly(wait, stop_event, "get_alpha_yearly_stats")

        for attempt in range(attempts):
            self._raise_if_stop_requested(stop_event, "get_alpha_yearly_stats")
            if deadline is not None and time.monotonic() >= deadline:
                break
            request_timeout = 60.0
            if deadline is not None:
                remaining = max(deadline - time.monotonic(), 0.0)
                if remaining <= 0:
                    break
                request_timeout = max(min(request_timeout, remaining), 0.001)
            try:
                response = self.session.request("GET", url, timeout=request_timeout)
            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                requests.exceptions.ChunkedEncodingError,
                requests.exceptions.SSLError,
            ):
                _gate_sleep(min(5.0 * (attempt + 1), 30.0))
                continue

            if response.status_code == 429:
                retry_after = _parse_retry_after(response, default=60.0)
                cooldown = self._record_429(retry_after=retry_after)
                _gate_sleep(max(retry_after, cooldown))
                continue
            if response.status_code == 401:
                self._authenticated_threads.discard(threading.current_thread().ident)
                self.authenticate()
                continue
            if response.status_code == 404:
                last_problem = "HTTP 404 while yearly-stats was still materializing"
                if attempt + 1 < attempts:
                    _gate_sleep(_parse_retry_after(response, default=retry_delay))
                continue
            if response.status_code >= 500:
                last_problem = f"HTTP {response.status_code}"
                _gate_sleep(
                    _parse_retry_after(
                        response,
                        default=min(15.0 * (attempt + 1), 60.0),
                    )
                )
                continue

            response.raise_for_status()
            rows = self._parse_yearly_recordset(self._response_json_or_empty(response))
            if rows:
                return rows

            last_problem = (
                f"HTTP {response.status_code} returned no parseable IS yearly rows"
            )
            if attempt + 1 < attempts:
                _gate_sleep(_parse_retry_after(response, default=retry_delay))

        raise YearlyStatsNotReady(
            f"yearly stats not ready for alpha {alpha_id}: {last_problem}"
        )

    def _get_yearly_aggregates(
        self,
        alpha_id: str,
        *,
        stop_event: Optional[threading.Event] = None,
    ) -> Dict[str, float]:
        """Fetch yearly-stats recordset and aggregate all-weather metrics."""
        sentinel = {
            "min_yearly_sharpe": 999.0,
            "max_yearly_drawdown": 0.0,
            "yearly_sharpe_std": 0.0,
            "num_negative_years": 0.0,
        }
        url = f"{self.base_url}/alphas/{alpha_id}/recordsets/yearly-stats"

        try:
            response = self._request_with_retry(
                "GET",
                url,
                stop_event=stop_event,
            )
            if response.status_code == 404:
                logger.debug("Yearly stats recordset not found for alpha %s", alpha_id)
                return sentinel
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:
            logger.debug(
                "Unable to fetch yearly stats for alpha %s: %s",
                alpha_id,
                exc,
            )
            return sentinel

        try:
            return self._aggregate_yearly_recordset(payload)
        except Exception as exc:
            logger.debug(
                "Unable to parse yearly stats for alpha %s: %s",
                alpha_id,
                exc,
            )
            return sentinel

    @staticmethod
    def _aggregate_yearly_recordset(payload: Dict[str, Any]) -> Dict[str, float]:
        """Aggregate Brain yearly-stats schema/records payload."""
        sentinel = {
            "min_yearly_sharpe": 999.0,
            "max_yearly_drawdown": 0.0,
            "yearly_sharpe_std": 0.0,
            "num_negative_years": 0.0,
        }
        yearly_rows = BrainClient._parse_yearly_recordset(payload)
        yearly_sharpes = [
            float(row["sharpe"])
            for row in yearly_rows
            if row.get("sharpe") is not None
        ]
        yearly_drawdowns = [
            float(row["drawdown"])
            for row in yearly_rows
            if row.get("drawdown") is not None
        ]

        min_years_for_stats = 3
        if len(yearly_sharpes) < min_years_for_stats:
            return sentinel

        aggregates = {
            "min_yearly_sharpe": min(yearly_sharpes),
            "yearly_sharpe_std": (
                statistics.stdev(yearly_sharpes)
                if len(yearly_sharpes) > 1
                else 0.0
            ),
            "num_negative_years": float(sum(1 for s in yearly_sharpes if s < 0)),
        }
        if len(yearly_drawdowns) >= min_years_for_stats:
            aggregates["max_yearly_drawdown"] = max(yearly_drawdowns)
        else:
            aggregates["max_yearly_drawdown"] = 0.0
        return aggregates

    @staticmethod
    def _parse_yearly_recordset(payload: Dict[str, Any]) -> list[Dict[str, Any]]:
        """Normalize yearly-stats records and return sorted IS rows."""
        if not isinstance(payload, dict):
            return []
        properties = payload.get("schema", {}).get("properties", [])
        records = payload.get("records", [])
        if not isinstance(properties, list) or not isinstance(records, list):
            return []

        column_indexes = {
            str(prop.get("name") or "").strip().lower(): idx
            for idx, prop in enumerate(properties)
            if isinstance(prop, dict) and prop.get("name")
        }
        year_idx = column_indexes.get("year")
        sharpe_idx = column_indexes.get("sharpe")
        fitness_idx = column_indexes.get("fitness")
        drawdown_idx = column_indexes.get("drawdown")
        stage_idx = column_indexes.get("stage")
        if year_idx is None:
            return []

        def value_at(record: list[Any], index: Optional[int]) -> Any:
            if index is None or index >= len(record):
                return None
            return record[index]

        def float_or_none(value: Any) -> Optional[float]:
            if value in (None, ""):
                return None
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        by_year: Dict[int, Dict[str, Any]] = {}
        for record in records:
            if not isinstance(record, list):
                continue
            stage = str(value_at(record, stage_idx) or "IS").strip().upper()
            if stage != "IS":
                continue
            try:
                year = int(float(value_at(record, year_idx)))
            except (TypeError, ValueError):
                continue
            by_year[year] = {
                "year": year,
                "stage": "IS",
                "sharpe": float_or_none(value_at(record, sharpe_idx)),
                "fitness": float_or_none(value_at(record, fitness_idx)),
                "drawdown": float_or_none(value_at(record, drawdown_idx)),
            }
        return [by_year[year] for year in sorted(by_year)]
