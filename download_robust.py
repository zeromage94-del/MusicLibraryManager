"""Robust byte-level download helpers for the streaming engines.

These functions work on top of whatever streaming URL an *authenticated* engine
already produced (TIDAL via the user's own OAuth session, yt-dlp, etc.). They do
not authenticate, sign, or circumvent anything — they only make the transfer of
already-authorized bytes reliable:

- transient network failures are retried with exponential backoff + jitter;
- a partial transfer is resumed with an HTTP Range request when the CDN allows
  it, instead of restarting from zero;
- the finished payload is checked for a plausible size and container signature,
  so a truncated or empty response can never be saved as a "successful" file.

Pure enough to unit-test with a fake session (see test_download_robust.py).
"""

from __future__ import annotations

import random
import time
from typing import Callable, Optional

# requests is optional at import time so the module can be imported in minimal
# test environments; the exception types fall back to OSError.
try:  # pragma: no cover - trivial import guard
    import requests
    _TRANSIENT_EXC: tuple[type[BaseException], ...] = (
        requests.exceptions.ConnectionError,
        requests.exceptions.Timeout,
        requests.exceptions.ChunkedEncodingError,
        requests.exceptions.ContentDecodingError,
    )
except Exception:  # pragma: no cover
    requests = None  # type: ignore
    _TRANSIENT_EXC = (OSError,)


class DownloadError(Exception):
    """Raised when a transfer cannot be completed after all retries."""


class TruncatedDownloadError(DownloadError):
    """Raised when the downloaded payload is shorter than the server promised."""


# HTTP status codes worth retrying (transient server / rate-limit conditions).
_RETRY_STATUS = frozenset({408, 423, 425, 429, 500, 502, 503, 504})

# Minimum plausible size (bytes) for a real audio payload. Anything smaller is an
# error page, an empty body, or a truncated segment — never a track.
_MIN_AUDIO_BYTES = 2048

# Container magic signatures, checked only when we know the extension.
_MAGIC = {
    '.flac': (b'fLaC',),
    '.mp3': (b'ID3', b'\xff\xfb', b'\xff\xf3', b'\xff\xf2'),
    '.m4a': (b'ftyp',),   # appears at offset 4
    '.mp4': (b'ftyp',),
    '.ogg': (b'OggS',),
    '.opus': (b'OggS',),
    '.wav': (b'RIFF',),
}


def is_transient_error(exc: BaseException) -> bool:
    """True when an exception represents a retryable network condition."""
    if isinstance(exc, _TRANSIENT_EXC):
        return True
    if requests is not None and isinstance(exc, requests.exceptions.HTTPError):
        resp = getattr(exc, 'response', None)
        return resp is not None and resp.status_code in _RETRY_STATUS
    # Treat generic connection resets / broken pipes as transient too.
    return isinstance(exc, (ConnectionResetError, BrokenPipeError, TimeoutError))


def backoff_delay(attempt: int, *, base: float = 0.6, cap: float = 12.0,
                  jitter: float = 0.3) -> float:
    """Exponential backoff with full jitter for retry attempt number ``attempt`` (0-based)."""
    raw = min(cap, base * (2 ** attempt))
    return raw + random.uniform(0.0, jitter * raw)


def verify_audio_payload(payload: bytes, ext: str = '',
                         *, min_bytes: int = _MIN_AUDIO_BYTES) -> None:
    """Raise :class:`DownloadError` when ``payload`` is not a plausible audio file.

    Checks a minimum size and, when ``ext`` is known and recognised, the
    container's magic signature. Unknown extensions are accepted on size alone so
    this never rejects a legitimate but unusual container.
    """
    if not payload or len(payload) < min_bytes:
        raise DownloadError(f'arquivo vazio ou pequeno demais ({len(payload)} bytes)')
    key = (ext or '').lower()
    if not key.startswith('.'):
        key = '.' + key if key else ''
    sigs = _MAGIC.get(key)
    if not sigs:
        return
    head = payload[:16]
    for sig in sigs:
        if sig == b'ftyp':
            if head[4:8] == b'ftyp':
                return
        elif head.startswith(sig):
            return
    raise DownloadError(f'assinatura de contêiner {key} inválida (não parece {key})')


def _server_allows_range(resp) -> bool:
    try:
        return 'bytes' in (resp.headers.get('Accept-Ranges', '') or '').lower()
    except Exception:
        return False


def fetch_to_buffer(
    session_factory: Callable[[], object],
    url: str,
    *,
    cancel_check: Optional[Callable[[], bool]] = None,
    pause_wait: Optional[Callable[[], bool]] = None,
    chunk_size: int = 65536,
    timeout: float = 25.0,
    max_retries: int = 4,
    expected_length: Optional[int] = None,
    on_retry: Optional[Callable[[int, str], None]] = None,
    sleep: Callable[[float], None] = time.sleep,
) -> bytes:
    """Download ``url`` into memory reliably and return the bytes.

    - ``session_factory`` returns a requests-like session (called fresh per
      attempt so a poisoned connection is dropped).
    - ``cancel_check`` returning True aborts and returns whatever was collected.
    - ``pause_wait`` is called before each chunk; returning False aborts (same as
      cancel). Use it to block while the user paused.
    - On a transient failure mid-stream, the already-received prefix is kept and
      the remainder is requested with a Range header when the CDN supports it;
      otherwise the whole transfer restarts.
    - Raises :class:`TruncatedDownloadError` if the final size is below
      ``expected_length`` (when the server advertised a Content-Length).
    """
    buf = bytearray()
    resume_ok = False
    last_exc: Optional[BaseException] = None
    total_len = expected_length

    for attempt in range(max_retries + 1):
        if cancel_check and cancel_check():
            return bytes(buf)
        kwargs = {'timeout': timeout, 'stream': True}
        if resume_ok and buf:
            # Only send headers when actually resuming, so this stays compatible
            # with session objects whose .get() does not accept a headers kwarg.
            kwargs['headers'] = {'Range': f'bytes={len(buf)}-'}
        try:
            sess = session_factory()
            with sess.get(url, **kwargs) as r:
                status = getattr(r, 'status_code', 200)
                # A fresh (non-resume) request that is a retryable status: raise to retry.
                if status in _RETRY_STATUS:
                    raise _http_error(r)
                if not (resume_ok and buf):
                    # Fresh transfer: learn length and range capability, reset buffer.
                    buf = bytearray()
                    resume_ok = _server_allows_range(r)
                    cl = _content_length(r)
                    if cl is not None:
                        total_len = (cl if expected_length is None else expected_length)
                        if expected_length is None:
                            expected_length = cl
                elif status != 206:
                    # Asked to resume but server ignored Range and sent the whole
                    # body again: start clean to avoid duplicated bytes.
                    buf = bytearray()
                r.raise_for_status()
                for chunk in r.iter_content(chunk_size=chunk_size):
                    if cancel_check and cancel_check():
                        return bytes(buf)
                    if pause_wait and not pause_wait():
                        return bytes(buf)
                    if chunk:
                        buf.extend(chunk)
            # Completed a pass. If we know the expected size and fell short,
            # treat as transient and retry (resume) rather than save a stub.
            if expected_length is not None and len(buf) < expected_length:
                raise TruncatedDownloadError(
                    f'recebido {len(buf)}/{expected_length} bytes')
            return bytes(buf)
        except TruncatedDownloadError as exc:
            last_exc = exc
            if attempt >= max_retries:
                break
            if on_retry:
                on_retry(attempt + 1, 'incompleto, retomando')
            sleep(backoff_delay(attempt))
        except BaseException as exc:  # noqa: BLE001 - we re-raise non-transient below
            if not is_transient_error(exc):
                raise
            last_exc = exc
            if attempt >= max_retries:
                break
            if on_retry:
                on_retry(attempt + 1, str(exc)[:80])
            sleep(backoff_delay(attempt))

    raise DownloadError(
        f'falha após {max_retries + 1} tentativas: {last_exc}') from last_exc


def _content_length(resp) -> Optional[int]:
    try:
        raw = resp.headers.get('Content-Length')
        return int(raw) if raw is not None else None
    except Exception:
        return None


def _http_error(resp):
    if requests is not None:
        err = requests.exceptions.HTTPError(f'HTTP {getattr(resp, "status_code", "?")}')
        err.response = resp
        return err
    return DownloadError(f'HTTP {getattr(resp, "status_code", "?")}')
