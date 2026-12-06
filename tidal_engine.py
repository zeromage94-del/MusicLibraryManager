"""Native in-process download engine for TIDAL FLAC and Web/YouTube Music (zero CMD windows)."""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as futures_wait
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from types import SimpleNamespace
from typing import Callable
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter

from flac_matcher import norm
from audio_engine import _fast_v1_track_search, _load_match_cache, init_global_session_pool, log_perf, make_pooled_session, rank_tidal_candidates, search_tidal_v2_tracks
from download_robust import DownloadError, fetch_to_buffer, verify_audio_payload

NO_WINDOW = (getattr(subprocess, 'CREATE_NO_WINDOW', 0) | getattr(subprocess, 'BELOW_NORMAL_PRIORITY_CLASS', 0x00004000)) if os.name == 'nt' else 0
_FFMPEG_SEM = threading.Semaphore(2)
_SAFE_RE = re.compile(r'[\\/:*?"<>|]+')
_FLAC_QUALITIES = frozenset({'LOSSLESS', 'HI_RES_LOSSLESS'})
_PRELOADED = False


def preload_engine_modules() -> None:
    """Import heavy downloader/Pydantic/mutagen modules on the main thread before QThread workers run."""
    global _PRELOADED
    if _PRELOADED:
        return
    import pydantic  # noqa: F401
    import tiddl.api  # noqa: F401
    import tiddl.download  # noqa: F401
    import tiddl.metadata  # noqa: F401
    import m3u8  # noqa: F401
    import mutagen  # noqa: F401
    import mutagen.flac  # noqa: F401
    import mutagen.id3  # noqa: F401
    import mutagen.mp4  # noqa: F401
    try:
        import yt_dlp  # noqa: F401
    except ImportError:
        pass
    init_global_session_pool()
    _PRELOADED = True


def _try_flac_stream_pair(apis: list, track_id, want_hires: bool):
    """Attempt HI_RES_LOSSLESS then LOSSLESS across candidate TidalApi sessions, returning highest genuine FLAC stream."""
    qualities = ('HI_RES_LOSSLESS', 'LOSSLESS') if want_hires else ('LOSSLESS',)
    best_non_flac = None
    last_err = None
    for q in qualities:
        for client in apis:
            try:
                s = client.getTrackStream(track_id, quality=q)
                aq = getattr(s, 'audioQuality', '')
                if aq in _FLAC_QUALITIES:
                    return s, None
                if best_non_flac is None:
                    best_non_flac = s
            except Exception as exc:
                last_err = exc
    return best_non_flac, last_err


def _dict_to_track_ns(d: dict):
    art = d.get('artist') or ((d.get('artists') or [{}])[0] if d.get('artists') else {})
    alb = d.get('album') or {}
    mm = d.get('mediaMetadata') or {}
    return SimpleNamespace(
        id=d.get('id'),
        title=d.get('title') or '',
        version=d.get('version') or '',
        duration=d.get('duration') or 0,
        isrc=d.get('isrc') or '',
        audioQuality=d.get('audioQuality') or '',
        artist=SimpleNamespace(name=art.get('name') or ''),
        artists=[SimpleNamespace(name=a.get('name') or '') for a in (d.get('artists') or []) if isinstance(a, dict)],
        album=SimpleNamespace(title=alb.get('title') or '', cover=alb.get('cover') or ''),
        mediaMetadata=SimpleNamespace(tags=list(mm.get('tags') or [])),
        trackNumber=d.get('trackNumber') or 0,
    )


def _fetch_best_tidal_stream(api, tr, tidal_q: str, on_log=None, secondary_api=None):
    """Fetch highest genuine FLAC stream (Hi-Res > 16-bit), checking companion tokens and TIDAL catalog releases."""
    want_flac = tidal_q in _FLAC_QUALITIES
    apis = [a for a in (api, secondary_api) if a is not None]
    if not want_flac:
        return api.getTrackStream(tr.id, quality=tidal_q), tr

    want_hires = tidal_q == 'HI_RES_LOSSLESS'
    stream, orig_err = _try_flac_stream_pair(apis, tr.id, want_hires)
    cur_aq = getattr(stream, 'audioQuality', '') if stream is not None else ''
    if cur_aq in _FLAC_QUALITIES and (cur_aq == 'HI_RES_LOSSLESS' or not want_hires or isinstance(getattr(api, 'session', None), _NoCacheSession)):
        return stream, tr

    # Track release returned HIGH, failed, or 16-bit when 24-bit is requested — search TIDAL catalog for best FLAC
    art_name = getattr(getattr(tr, 'artist', None), 'name', '') or ''
    tr_title = getattr(tr, 'title', '') or ''
    tr_isrc = str(getattr(tr, 'isrc', '') or '').strip().upper()
    tr_dur = int(getattr(tr, 'duration', 0) or 0)
    q_str = f'{art_name} {tr_title}'.strip()
    if q_str:
        try:
            tok = getattr(api, '_auth_token', '')
            if tok and isinstance(getattr(api, 'session', None), _NoCacheSession):
                cc_api = getattr(api, 'country_code', 'BR')
                raw_items = _fast_v1_track_search(q_str, tok, country_code=cc_api, limit=20)
                if cur_aq not in _FLAC_QUALITIES and '-' in tr_title:
                    q_base = f"{art_name} {tr_title.split('-', 1)[0].strip()}".strip()
                    if q_base and q_base != q_str:
                        raw_items = list(raw_items) + _fast_v1_track_search(q_base, tok, country_code=cc_api, limit=15)
                if not raw_items:
                    raw_items = search_tidal_v2_tracks(q_str, tok, country_code=cc_api, limit=15, timeout=6)
                items = [_dict_to_track_ns(it) for it in raw_items if it.get('id')]
            else:
                search_res = api.getSearch(q_str)
                items = list(getattr(getattr(search_res, 'tracks', None), 'items', None) or [])
            ranked = rank_tidal_candidates(
                items, tr_title, art_name, duration_s=tr_dur, isrc=tr_isrc, exclude_id=tr.id
            )
            for cand in ranked[:8]:
                # If we already hold 16-bit LOSSLESS, only try catalog candidates tagged Hi-Res
                if cur_aq == 'LOSSLESS' and want_hires:
                    tags = getattr(getattr(cand, 'mediaMetadata', None), 'tags', None) or []
                    if 'HIRES_LOSSLESS' not in tags and getattr(cand, 'audioQuality', '') != 'HI_RES_LOSSLESS':
                        break
                s_up, _ = _try_flac_stream_pair(apis, cand.id, want_hires)
                up_aq = getattr(s_up, 'audioQuality', '') if s_up is not None else ''
                if up_aq in _FLAC_QUALITIES and (cur_aq not in _FLAC_QUALITIES or up_aq == 'HI_RES_LOSSLESS'):
                    if on_log:
                        on_log(f'  💎 Upgrade p/ FLAC no catálogo TIDAL: {art_name} - {tr_title} ({up_aq})')
                    return s_up, cand
        except Exception:
            pass

    if cur_aq in _FLAC_QUALITIES:
        return stream, tr
    if stream is None and orig_err is not None:
        raise orig_err
    return stream, tr


def _safe_name(text: str) -> str:
    cleaned = _SAFE_RE.sub('', (text or '').strip())
    return re.sub(r'\s+', ' ', cleaned).strip() or 'Unknown'


def _wait_if_paused(pause_event: threading.Event, cancel_event: threading.Event) -> bool:
    """Block cleanly while paused; return False if cancelled."""
    while pause_event.is_set():
        if cancel_event.is_set():
            return False
        time.sleep(0.15)
    return not cancel_event.is_set()


def unwrap_flac_no_window(filepath: Path, ffmpeg_bin: str | None) -> None:
    """Unwrap ISO BMFF / MP4-wrapped FLAC (ftypiso8) to native fLaC with zero CMD window."""
    if filepath.suffix.lower() != '.flac' or not filepath.is_file() or not ffmpeg_bin:
        return
    try:
        if filepath.read_bytes()[:4] == b'fLaC':
            return
    except OSError:
        return
    tmp = filepath.with_name(f'.unwrap_{filepath.stem}_{threading.get_ident()}.flac')
    ok = False
    with _FFMPEG_SEM:
      for codec_args in (['-c:a', 'copy'], ['-c:a', 'flac']):
        res = subprocess.run(
            [ffmpeg_bin, '-y', '-v', 'error', '-i', str(filepath), '-vn', *codec_args, '-f', 'flac', str(tmp)],
            capture_output=True,
            creationflags=NO_WINDOW,
        )
        if res.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
            ok = True
            break
    if ok:
        tmp.replace(filepath)
    elif tmp.exists():
        tmp.unlink(missing_ok=True)


def _tidal_track_filename(track, idx: int, total: int, preset: str, playlist_title: str = '') -> Path:
    artist = _safe_name(getattr(getattr(track, 'artist', None), 'name', '') or 'Unknown')
    title = _safe_name(getattr(track, 'title', '') or f'Track {idx}')
    album = _safe_name(getattr(getattr(track, 'album', None), 'title', '') or 'Unknown Album')
    tnum = int(getattr(track, 'trackNumber', 0) or idx)
    if preset == 'flat_numbered':
        pad = max(2, len(str(max(1, total))))
        return Path(f'{idx:0{pad}d} - {artist} - {title}')
    if preset == 'organized':
        if playlist_title:
            return Path(_safe_name(playlist_title)) / f'{idx:02d}. {artist} - {title}'
        return Path(artist) / album / f'{tnum:02d}. {title}'
    return Path(f'{artist} - {title}')


def _ytdlp_fallback_search(query: str, out_dir: Path, filename_stem: Path, ffmpeg_bin: str | None,
                           quality_key: str = 'm4a_raw') -> Path | None:
    """Fallback to YouTube Music / SoundCloud via in-process yt-dlp when TIDAL returns 404."""
    try:
        import yt_dlp
    except ImportError:
        return None
    out_tpl = str(out_dir / f'{filename_stem}.%(ext)s')
    opts = {
        'quiet': True,
        'no_warnings': True,
        'noplaylist': True,
        'default_search': 'ytsearch1',
        'format': 'bestaudio[ext=m4a]/bestaudio/best' if quality_key in ('m4a_raw', 'tidal_flac') else 'bestaudio/best',
        'outtmpl': out_tpl,
        'postprocessors': [
            {'key': 'FFmpegMetadata', 'add_metadata': True},
            {'key': 'FFmpegThumbnailsConvertor', 'format': 'jpg'},
            {'key': 'EmbedThumbnail'},
        ],
    }
    if ffmpeg_bin:
        opts['ffmpeg_location'] = str(Path(ffmpeg_bin).resolve().parent)
    if quality_key == 'mp3_320':
        opts['postprocessors'].insert(0, {'key': 'FFmpegExtractAudio', 'preferredcodec': 'mp3', 'preferredquality': '320'})
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([query])
    for ext in ('.m4a', '.mp3', '.opus', '.webm', '.ogg'):
        cand = out_dir / f'{filename_stem}{ext}'
        if cand.is_file() and cand.stat().st_size > 0:
            return cand
    return None


class _NoCacheSession(requests.Session):
    """Per-thread isolated HTTP session compatible with tiddl's `expire_after` kwarg and `from_cache`."""

    def __init__(self):
        super().__init__()
        self._tls = threading.local()
        self._tls_lock = threading.Lock()
        self._owned_sessions: list[requests.Session] = []

    def _get_worker_session(self) -> requests.Session:
        s = getattr(self._tls, 'session', None)
        if s is None:
            s = make_pooled_session(4)
            s.headers.update(self.headers)
            self._tls.session = s
            with self._tls_lock:
                self._owned_sessions.append(s)
        return s

    def request(self, method, url, *args, **kwargs):
        kwargs.pop('expire_after', None)
        resp = self._get_worker_session().request(method, url, *args, **kwargs)
        resp.from_cache = False
        return resp

    def close(self):
        with self._tls_lock:
            owned = list(self._owned_sessions)
            self._owned_sessions.clear()
        for s in owned:
            try:
                s.close()
            except Exception:
                pass
        super().close()


def _make_tidal_api(token: str, user_id: str, country_code: str):
    """Instantiate TidalApi directly with per-thread TLS pooled sessions (zero shared Session/CookieJar races)."""
    from tiddl.api import TidalApi
    api = TidalApi.__new__(TidalApi)
    api.user_id = str(user_id or '')
    api.country_code = (country_code or 'BR').upper()
    api._auth_token = token
    sess = make_pooled_session(8, _NoCacheSession)
    sess.headers.update({'Authorization': f'Bearer {token}', 'Accept': 'application/json'})
    api.session = sess
    return api


def fetch_tidal_online_stream_url(track_id: int | str, token: str, country_code: str = 'BR', quality: str = 'HIGH') -> tuple[str, str]:
    """Resolve a direct playable TIDAL audio URL and quality label for online streaming."""
    from tiddl.download import parseTrackStream
    api = _make_tidal_api(token, '', country_code)
    try:
        for q in (quality, 'HIGH', 'LOW'):
            try:
                st = api.getTrackStream(int(track_id), quality=q)
                urls, _ = parseTrackStream(st)
                if urls and len(urls) == 1:
                    return urls[0], str(getattr(st, 'audioQuality', q))
            except Exception:
                continue
        raise RuntimeError('Stream online indisponível para esta faixa.')
    finally:
        api.session.close()


def download_tidal_resource_native(
    url: str,
    token: str,
    user_id: str,
    country_code: str,
    out_dir: Path,
    quality: str = 'max',
    covers: bool = True,
    threads: int = 8,
    rename_preset: str = 'flat_artist',
    ffmpeg_bin: str | None = None,
    fallback_404: bool = True,
    spot_quality: str = 'm4a_raw',
    pause_event: threading.Event | None = None,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[dict], None] | None = None,
    on_log: Callable[[str], None] | None = None,
    secondary_token: str = '',
    extra_urls: list[str] | None = None,
    custom_title: str = '',
    job_row: int = -1,
    track_hints: dict[str, dict] | None = None,
) -> dict:
    """Download TIDAL track/album/playlist/mix/batch directly in-process using shared-TLS HTTP + ThreadPoolExecutor."""
    from tiddl.download import parseTrackStream
    from tiddl.metadata import addMetadata

    pause_ev = pause_event or threading.Event()
    cancel_ev = cancel_event or threading.Event()
    out_dir.mkdir(parents=True, exist_ok=True)

    q_map = {
        'max': 'HI_RES_LOSSLESS',
        'master': 'HI_RES_LOSSLESS',
        'high': 'LOSSLESS',
        'normal': 'HIGH',
        'low': 'LOW',
    }
    tidal_q = q_map.get((quality or 'max').lower(), 'HI_RES_LOSSLESS')

    cc_up = (country_code or 'BR').upper()
    api = _make_tidal_api(token, str(user_id or ''), cc_up)
    secondary_api = (
        _make_tidal_api(secondary_token, str(user_id or ''), cc_up)
        if secondary_token and secondary_token != token
        else None
    )

    tracks = []
    track_ids_todo: list[int] = []
    resource_title = custom_title or ''
    album_artist = ''
    playlist_title = ''
    hints_map: dict[str, dict] = {}
    for hk, hv in (track_hints or {}).items():
        if isinstance(hv, dict):
            hints_map[str(hk)] = hv
            if hv.get('id'):
                hints_map[str(hv['id'])] = hv
            u_h = str(hv.get('url') or '').rstrip('/').split('/')[-1].split('?')[0]
            if u_h.isdigit():
                hints_map[u_h] = hv

    if extra_urls:
        for u in extra_urls:
            segs = [s for s in urlsplit(str(u).strip()).path.split('/') if s]
            if segs and segs[0].lower() in ('browse', 'view'):
                segs = segs[1:]
            if len(segs) >= 2 and segs[0].lower() == 'track':
                try:
                    track_ids_todo.append(int(segs[1]))
                except ValueError:
                    pass
        if not resource_title:
            resource_title = f'TIDAL ({len(track_ids_todo)} faixas)'
    else:
        parts = [s for s in urlsplit(url.strip()).path.split('/') if s]
        if parts and parts[0].lower() in ('browse', 'view'):
            parts = parts[1:]
        if len(parts) < 2:
            raise ValueError(f'URL TIDAL inválida: {url}')
        kind, res_id = parts[0].lower(), parts[1]

        if kind == 'track':
            tr = api.getTrack(int(res_id))
            tracks = [tr]
            art = getattr(getattr(tr, 'artist', None), 'name', '')
            resource_title = resource_title or (f'{art} - {tr.title}' if art else tr.title)
        elif kind == 'album':
            alb = api.getAlbum(int(res_id))
            resource_title = resource_title or alb.title
            album_artist = getattr(getattr(alb, 'artist', None), 'name', '')
            offset = 0
            while offset < 1000:
                page = api.getAlbumItems(int(res_id), limit=100, offset=offset)
                items = [it.item for it in (page.items or []) if hasattr(it, 'item')]
                tracks.extend(items)
                if len(items) < 100:
                    break
                offset += 100
        elif kind == 'playlist':
            pl = api.getPlaylist(res_id)
            playlist_title = pl.title
            resource_title = resource_title or pl.title
            offset = 0
            while offset < 10000:
                page = api.getPlaylistItems(res_id, limit=100, offset=offset)
                items = [it.item for it in (page.items or []) if hasattr(it, 'item')]
                tracks.extend(items)
                if len(items) < 100:
                    break
                offset += 100
        elif kind == 'mix':
            page = api.getMixItems(res_id)
            tracks = [it.item for it in (page.items or []) if hasattr(it, 'item')]
            resource_title = resource_title or f'Mix {res_id}'
        else:
            raise ValueError(f'Tipo TIDAL não suportado: {kind}')

    # Pre-index available metadata so 404 stream fallback always knows artist/title
    for tr_obj in tracks:
        tid_s = str(getattr(tr_obj, 'id', '') or '')
        if tid_s and tid_s not in hints_map:
            hints_map[tid_s] = {
                'id': tid_s,
                'title': getattr(tr_obj, 'title', '') or '',
                'artist': getattr(getattr(tr_obj, 'artist', None), 'name', '') or '',
                'duration_s': int(getattr(tr_obj, 'duration', 0) or 0),
                'isrc': str(getattr(tr_obj, 'isrc', '') or ''),
            }

    total = len(track_ids_todo) if track_ids_todo else len(tracks)
    if on_progress:
        on_progress({'title': resource_title, 'cur': 0, 'total': total, 'pct': 0, 'track': '', 'speed': ''})

    cdn_tls = threading.local()
    cdn_lock = threading.Lock()
    cdn_sessions: list[requests.Session] = []

    def get_cdn_session() -> requests.Session:
        s = getattr(cdn_tls, 'session', None)
        if s is None:
            s = make_pooled_session(4)
            cdn_tls.session = s
            with cdn_lock:
                cdn_sessions.append(s)
        return s

    lock = threading.Lock()
    done_cnt = 0
    ok_files: list[Path] = []
    failed_items: list[dict] = []
    cover_cache: dict[str, bytes] = {}
    cover_lock = threading.Lock()

    def get_cover_bytes(cover_uuid: str) -> bytes:
        if not covers or not cover_uuid:
            return b''
        with cover_lock:
            if cover_uuid in cover_cache:
                return cover_cache[cover_uuid]
        try:
            cov_url = f'https://resources.tidal.com/images/{cover_uuid.replace("-", "/")}/1280x1280.jpg'
            rc = get_cdn_session().get(cov_url, timeout=12)
            data = rc.content if rc.status_code == 200 else b''
        except Exception:
            data = b''
        with cover_lock:
            cover_cache[cover_uuid] = data
        return data

    def process_one(idx: int, item) -> None:
        nonlocal done_cnt
        if not _wait_if_paused(pause_ev, cancel_ev):
            return
        try:
            tr = api.getTrack(int(item)) if isinstance(item, int) else item
        except Exception as exc:
            err_s = str(exc)
            hint = hints_map.get(str(item)) if isinstance(item, int) else None
            resolved_tr = None
            if hint and (hint.get('title') or hint.get('artist')) and ('404' in err_s or '2001' in err_s or 'not found' in err_s.lower()):
                q_h = f'{hint.get("artist", "")} {hint.get("title", "")}'.strip()
                try:
                    cands = search_tidal_v2_tracks(q_h, token, country_code=cc_up, limit=15, timeout=8)
                    ranked = rank_tidal_candidates(
                        cands,
                        str(hint.get('title') or ''),
                        str(hint.get('artist') or ''),
                        duration_s=int(hint.get('duration_s') or 0),
                        isrc=str(hint.get('isrc') or ''),
                        exclude_id=item,
                    )
                    for c_it in ranked[:4]:
                        try:
                            resolved_tr = api.getTrack(int(c_it['id']))
                            if on_log:
                                on_log(f'  ↻ 404 substituído via catálogo TIDAL: {q_h}')
                            break
                        except Exception:
                            continue
                except Exception:
                    resolved_tr = None
                if resolved_tr is None and fallback_404 and q_h:
                    stem_h = Path(_safe_name(f'{hint.get("artist", "")} - {hint.get("title", "")}'.strip(' -') or f'Track {item}'))
                    alt_h = _ytdlp_fallback_search(q_h, out_dir, stem_h, ffmpeg_bin, quality_key=spot_quality)
                    if alt_h is not None:
                        with lock:
                            done_cnt += 1
                            ok_files.append(alt_h)
                            pct = int(done_cnt * 100 / max(1, total))
                            if on_log:
                                on_log(f'  ✓ [{done_cnt}/{total}] {stem_h.name} (alt HQ pós-404)')
                            if on_progress:
                                on_progress({'title': resource_title, 'cur': done_cnt, 'total': total, 'pct': pct, 'track': stem_h.name, 'speed': 'Alt HQ'})
                        return
            if resolved_tr is not None:
                tr = resolved_tr
            else:
                log_perf('TRACK_ERR', row=job_row, tid=item, stage='getTrack', err=f'"{err_s[:180]}"')
                with lock:
                    done_cnt += 1
                    lbl_fail = f'{hint.get("artist", "")} - {hint.get("title", "")}'.strip(' -') if hint else str(item)
                    failed_items.append({'url': f'https://tidal.com/track/{item}', 'title': lbl_fail or str(item), 'error': err_s})
                    pct = int(done_cnt * 100 / max(1, total))
                    if on_log:
                        on_log(f'  ✖ [{done_cnt}/{total}] {lbl_fail or f"Track {item}"}: {err_s}')
                    if on_progress:
                        on_progress({'title': resource_title, 'cur': done_cnt, 'total': total, 'pct': pct, 'track': lbl_fail or str(item), 'speed': 'Erro'})
                return
        art_name = getattr(getattr(tr, 'artist', None), 'name', '') or ''
        tr_title = getattr(tr, 'title', '') or f'Track {idx}'
        display = f'{art_name} - {tr_title}' if art_name else tr_title
        rel_stem = _tidal_track_filename(tr, idx, total, rename_preset, playlist_title=playlist_title)

        try:
            t_track0 = time.perf_counter()
            if cancel_ev.is_set():
                return
            stream, active_tr = _fetch_best_tidal_stream(api, tr, tidal_q, on_log=on_log, secondary_api=secondary_api)
            if cancel_ev.is_set():
                return
            api_ms = int((time.perf_counter() - t_track0) * 1000)
            urls, ext = parseTrackStream(stream)
            t0 = time.perf_counter()
            _cancel = cancel_ev.is_set
            _pause = lambda: _wait_if_paused(pause_ev, cancel_ev)
            if len(urls) <= 1:
                raw_payload = fetch_to_buffer(
                    get_cdn_session, urls[0] if urls else '',
                    cancel_check=_cancel, pause_wait=_pause,
                    on_retry=(lambda n, why: on_log(f'  ↻ tentativa {n} ({why}): {display}')) if on_log else None,
                ) if urls else b''
            else:
                # Parallel DASH segment download (3-4x faster on 24-bit HI_RES_LOSSLESS tracks),
                # each segment retried/resumed independently so one dropped connection
                # no longer corrupts the whole file.
                seg_parts: list[bytes] = [b''] * len(urls)

                def dl_seg(seg_idx: int, seg_url: str):
                    if not _wait_if_paused(pause_ev, cancel_ev):
                        return
                    seg_parts[seg_idx] = fetch_to_buffer(
                        get_cdn_session, seg_url,
                        cancel_check=_cancel, pause_wait=_pause,
                    )

                seg_pool = ThreadPoolExecutor(max_workers=min(4, len(urls)))
                try:
                    seg_futs = {seg_pool.submit(dl_seg, si, su) for si, su in enumerate(urls)}
                    while seg_futs:
                        if cancel_ev.is_set():
                            for pf in seg_futs:
                                pf.cancel()
                            return
                        done_s, seg_futs = futures_wait(seg_futs, timeout=0.2, return_when=FIRST_COMPLETED)
                        for fut in done_s:
                            fut.result()
                finally:
                    seg_pool.shutdown(wait=not cancel_ev.is_set(), cancel_futures=True)
                if cancel_ev.is_set():
                    return
                if any(not p for p in seg_parts):
                    raise DownloadError('um ou mais segmentos DASH vieram vazios')
                raw_payload = b''.join(seg_parts)
            elapsed = max(0.01, time.perf_counter() - t0)
            dl_ms = int(elapsed * 1000)
            mbps = (len(raw_payload) * 8) / (elapsed * 1_000_000)

            target_ext = '.flac' if getattr(stream, 'audioQuality', '') in ('LOSSLESS', 'HI_RES_LOSSLESS') else ext
            # Reject an empty/truncated/mislabelled payload before it reaches disk.
            verify_audio_payload(raw_payload, target_ext)
            dest = (out_dir / rel_stem).with_suffix(target_ext)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                dest = dest.with_name(f'{dest.stem} ({active_tr.id}){dest.suffix}')
            if cancel_ev.is_set():
                return
            # Write atomically: a crash mid-write never leaves a half file in place.
            tmp_dest = dest.with_suffix(dest.suffix + '.part')
            tmp_dest.write_bytes(raw_payload)
            tmp_dest.replace(dest)

            t_tag0 = time.perf_counter()
            if target_ext == '.flac' and not cancel_ev.is_set():
                unwrap_flac_no_window(dest, ffmpeg_bin)

            if cancel_ev.is_set():
                return
            cov_bytes = get_cover_bytes(getattr(getattr(active_tr, 'album', None), 'cover', '') or '')
            lyrics_txt = ''
            try:
                if not cancel_ev.is_set():
                    lyr_obj = api.getLyrics(active_tr.id)
                    lyrics_txt = getattr(lyr_obj, 'subtitles', '') or getattr(lyr_obj, 'lyrics', '') or ''
            except Exception:
                lyrics_txt = ''
            try:
                addMetadata(dest, active_tr, cover_data=cov_bytes, album_artist=album_artist or art_name, lyrics=lyrics_txt)
            except Exception as exc:
                if on_log:
                    on_log(f'  Aviso metadados ({display}): {exc}')
            tag_ms = int((time.perf_counter() - t_tag0) * 1000)
            tot_ms = int((time.perf_counter() - t_track0) * 1000)
            log_perf(
                'TRACK_SLOW' if tot_ms > 5000 else 'TRACK_OK',
                row=job_row, track=f'"{display}"', qual=getattr(stream, 'audioQuality', ''), ext=target_ext,
                mb=f'{len(raw_payload)/1048576:.2f}', mbps=f'{mbps:.1f}',
                api_ms=api_ms, dl_ms=dl_ms, tag_ms=tag_ms, total_ms=tot_ms,
            )

            with lock:
                done_cnt += 1
                ok_files.append(dest)
                pct = int(done_cnt * 100 / max(1, total))
                if on_log:
                    on_log(f'  ✓ [{done_cnt}/{total}] {display} ({mbps:.1f} Mbps)')
                if on_progress:
                    on_progress({'title': resource_title, 'cur': done_cnt, 'total': total, 'pct': pct, 'track': display, 'speed': f'{mbps:.1f} Mbps'})
        except Exception as exc:
            if cancel_ev.is_set():
                return
            err_msg = str(exc)
            log_perf('TRACK_ERR', row=job_row, track=f'"{display}"', tid=getattr(tr, 'id', ''), err=f'"{err_msg[:180]}"')
            # Optional fallback on TIDAL 404 / unavailable
            if fallback_404 and ('404' in err_msg or 'not found' in err_msg.lower() or '2001' in err_msg):
                if on_log:
                    on_log(f'  ↻ TIDAL 404 em "{display}" — buscando alternativa HQ...')
                alt = _ytdlp_fallback_search(f'{art_name} {tr_title}'.strip(), out_dir, rel_stem, ffmpeg_bin, quality_key=spot_quality)
                if alt is not None:
                    # A alternativa vem do YouTube: grava os metadados da faixa TIDAL original nela
                    _alb = getattr(tr, 'album', None)
                    _tag_spotify_local_file(alt, {
                        'title': tr_title, 'artist': art_name,
                        'album': str(getattr(_alb, 'title', '') or ''),
                        'isrc': str(getattr(tr, 'isrc', '') or ''),
                        'track_number': getattr(tr, 'trackNumber', '') or '',
                        'disc_number': getattr(tr, 'volumeNumber', '') or '',
                        'cover_big': (f"https://resources.tidal.com/images/{str(getattr(_alb, 'cover', '')).replace('-', '/')}/1280x1280.jpg"
                                      if getattr(_alb, 'cover', '') else ''),
                    })
                    with lock:
                        done_cnt += 1
                        ok_files.append(alt)
                        pct = int(done_cnt * 100 / max(1, total))
                        if on_log:
                            on_log(f'  ✓ [{done_cnt}/{total}] {display} (via alternativa HQ)')
                        if on_progress:
                            on_progress({'title': resource_title, 'cur': done_cnt, 'total': total, 'pct': pct, 'track': display, 'speed': 'Alt HQ'})
                    return
            with lock:
                done_cnt += 1
                failed_items.append({'url': f'https://tidal.com/track/{tr.id}', 'title': display, 'error': err_msg})
                pct = int(done_cnt * 100 / max(1, total))
                if on_log:
                    on_log(f'  ✖ [{done_cnt}/{total}] {display}: {err_msg}')
                if on_progress:
                    on_progress({'title': resource_title, 'cur': done_cnt, 'total': total, 'pct': pct, 'track': display, 'speed': 'Erro'})

    workers = max(1, min(int(threads or 4), 4))
    work_items = track_ids_todo if track_ids_todo else tracks
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        pending = {pool.submit(process_one, idx, it) for idx, it in enumerate(work_items, start=1)}
        while pending:
            if cancel_ev.is_set():
                for pf in pending:
                    pf.cancel()
                break
            done_set, pending = futures_wait(pending, timeout=0.25, return_when=FIRST_COMPLETED)
            for fut in done_set:
                try:
                    fut.result()
                except Exception:
                    pass
    finally:
        for obj in [*cdn_sessions, getattr(api, 'session', None), getattr(secondary_api, 'session', None)]:
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass
        pool.shutdown(wait=not cancel_ev.is_set(), cancel_futures=True)
    return {
        'title': resource_title,
        'total': total,
        'files': ok_files,
        'failed': failed_items,
        'cancelled': cancel_ev.is_set(),
    }


def _tag_spotify_local_file(filepath: Path, meta: dict) -> None:
    """Grava os metadados da fonte original (Spotify/YouTube Music) no arquivo baixado por busca.

    O yt-dlp grava as tags do *vídeo* (título com "Official Video", canal como artista, miniatura do
    vídeo como capa). Os dados da playlist importada são a referência: título, artistas, álbum, faixa,
    disco, data e ISRC são gravados (sobrescrevendo só com valores não vazios) e a capa do álbum
    substitui a miniatura. Funciona em M4A, MP3, Opus, Ogg e FLAC. Falhas vão para o log de desempenho.
    """
    if not meta or not filepath.is_file():
        return
    try:
        from track_metadata import fetch_cover_bytes, meta_from_track_dict, write_track_metadata
        m = meta_from_track_dict(meta)
        # A posição na playlist ("index") não é o número da faixa no álbum: não é gravada como tal.
        cover = fetch_cover_bytes(m.get('cover_url', ''))
        authoritative = {'title', 'artist', 'album', 'album_artist', 'date', 'track_number', 'track_total',
                         'disc_number', 'disc_total', 'isrc', 'genre'}
        write_track_metadata(filepath, m, cover or None, overwrite=authoritative, replace_cover=bool(cover))
    except Exception as exc:
        try:
            from audio_engine import log_perf
            log_perf('TAG_ERR', file=f'"{filepath.name}"', err=f'"{str(exc)[:160]}"')
        except Exception:
            pass


def download_ytdlp_native(
    url: str,
    svc: str,
    out_dir: Path,
    quality_key: str = 'm4a_raw',
    rename_preset: str = 'flat_artist',
    ffmpeg_bin: str | None = None,
    pause_event: threading.Event | None = None,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[dict], None] | None = None,
    on_log: Callable[[str], None] | None = None,
    track_meta: dict | None = None,
) -> dict:
    """Download YouTube Music / Bandcamp / SoundCloud directly via yt-dlp Python API (zero CMD windows)."""
    import yt_dlp

    pause_ev = pause_event or threading.Event()
    cancel_ev = cancel_event or threading.Event()
    out_dir.mkdir(parents=True, exist_ok=True)

    is_single_search = url.startswith("ytsearch") or bool(track_meta)
    if track_meta and (track_meta.get("title") or track_meta.get("artist")):
        m_art = _safe_name(str(track_meta.get("artist") or "Unknown"))
        m_tit = _safe_name(str(track_meta.get("title") or "Track"))
        m_idx = int(track_meta.get("index") or 1)
        if rename_preset == "flat_numbered":
            tpl = f"{m_idx:02d} - {m_art} - {m_tit}.%(ext)s"
        else:
            tpl = f"{m_art} - {m_tit}.%(ext)s"
    elif rename_preset == 'flat_numbered':
        tpl = '%(playlist_index,track_number)02d - %(artist,uploader)s - %(title)s.%(ext)s'
    elif rename_preset == 'organized':
        tpl = '%(uploader,artist)s/%(album,playlist_title)s/%(playlist_index,track_number)02d - %(title)s.%(ext)s'
    else:
        tpl = '%(artist,uploader)s - %(title)s.%(ext)s'

    downloaded_files: list[Path] = []
    title_holder = [svc]

    def hook(d):
        if cancel_ev.is_set():
            raise yt_dlp.utils.DownloadCancelled('Cancelado pelo usuário')
        _wait_if_paused(pause_ev, cancel_ev)
        if cancel_ev.is_set():
            raise yt_dlp.utils.DownloadCancelled('Cancelado pelo usuário')
        st = d.get('status')
        info = d.get('info_dict') or {}
        tr_name = str(info.get('title') or '')
        if st == 'downloading':
            tot_b = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
            dl_b = d.get('downloaded_bytes') or 0
            pct = int(dl_b * 100 / tot_b) if tot_b > 0 else 0
            spd = d.get('speed') or 0
            spd_str = f'{spd / (1024 * 1024):.1f} MB/s' if spd else ''
            if on_progress:
                on_progress({'title': title_holder[0], 'cur': 0, 'total': 0, 'pct': pct, 'track': tr_name, 'speed': spd_str})
        elif st == 'finished':
            fp = d.get('filename')
            if fp:
                downloaded_files.append(Path(fp))
            if on_log and tr_name:
                on_log(f'  ✓ {tr_name}')

    post = [
        {'key': 'FFmpegMetadata', 'add_metadata': True},
        {'key': 'FFmpegThumbnailsConvertor', 'format': 'jpg'},
        {'key': 'EmbedThumbnail'},
    ]
    if svc == 'Bandcamp':
        fmt = 'flac/bestaudio/best'
    elif quality_key in ('m4a_raw', 'tidal_flac'):
        fmt = 'bestaudio[ext=m4a]/bestaudio/best'
    elif quality_key == 'opus_raw':
        fmt = 'bestaudio[ext=webm]/bestaudio[acodec=opus]/bestaudio/best'
    else:
        fmt = 'bestaudio/best'
        mp3_q = '256' if quality_key == 'mp3_watch' else '320'
        post.insert(0, {'key': 'FFmpegExtractAudio', 'preferredcodec': 'mp3', 'preferredquality': mp3_q})

    opts = {
        'quiet': True,
        'no_warnings': True,
        'ignoreerrors': True,
        'yes_playlist': not is_single_search,
        'noplaylist': is_single_search,
        'concurrent_fragment_downloads': 4,
        # Reliability: retry transient network / fragment / throttling failures
        # instead of dropping the track on the first hiccup.
        'retries': 10,
        'fragment_retries': 10,
        'extractor_retries': 3,
        'file_access_retries': 5,
        'retry_sleep_functions': {
            'http': lambda n: min(12, 2 ** n),
            'fragment': lambda n: min(8, 1.5 * n),
        },
        'socket_timeout': 30,
        'continuedl': True,
        'format': fmt,
        'outtmpl': str(out_dir / tpl),
        'postprocessors': post,
        'progress_hooks': [hook],
    }
    if ffmpeg_bin:
        opts['ffmpeg_location'] = str(Path(ffmpeg_bin).resolve().parent)

    with yt_dlp.YoutubeDL(opts) as ydl:
        try:
            info = ydl.extract_info(url, download=True)
            if isinstance(info, dict) and info.get('title'):
                title_holder[0] = str(info['title'])
        except Exception as exc:
            if not cancel_ev.is_set() and 'cancel' not in str(exc).lower():
                raise

    exts = {'.flac', '.m4a', '.opus', '.mp3', '.ogg', '.wav'}
    if is_single_search and downloaded_files:
        final_files = []
        for df in downloaded_files:
            if df.is_file() and df.suffix.lower() in exts:
                final_files.append(df)
            else:
                for ext_c in (".m4a", ".mp3", ".opus", ".flac", ".ogg"):
                    cand_f = df.with_suffix(ext_c)
                    if cand_f.is_file() and cand_f.stat().st_size > 0:
                        final_files.append(cand_f)
                        break
        for ff in final_files:
            if track_meta:
                _tag_spotify_local_file(ff, track_meta)
    else:
        final_files = [p for p in out_dir.rglob('*') if p.is_file() and p.suffix.lower() in exts and p.stat().st_size > 0]
    return {'title': title_holder[0], 'total': len(final_files), 'files': final_files, 'failed': [], 'cancelled': cancel_ev.is_set()}
