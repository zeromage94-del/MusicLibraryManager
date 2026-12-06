"""Spotify da conta do usuário via API oficial (Web API, login OAuth PKCE), sem Qt.

O que usa: perfil, artistas e faixas mais ouvidos, tocadas recentemente, músicas curtidas,
playlists do usuário e as faixas mais populares de cada artista. Com isso monta a tela Início e
os "Mixes diários" (o mesmo espírito dos Daily Mix do Spotify / YumaPlayer), gerados localmente a
partir do gosto real da conta, renovados a cada dia.

O usuário cria um app gratuito em developer.spotify.com, cadastra o Redirect URI
http://127.0.0.1:43821/callback e cola o Client ID nas Configurações. Não há senha nem segredo
guardado: só o token de acesso/renovação da própria conta.
"""
from __future__ import annotations

import base64
import hashlib
import json
import random
import secrets
import threading
import time
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import requests

AUTH_URL = 'https://accounts.spotify.com/authorize'
TOKEN_URL = 'https://accounts.spotify.com/api/token'
API = 'https://api.spotify.com/v1'
REDIRECT_PORT = 43821
REDIRECT_URI = f'http://127.0.0.1:{REDIRECT_PORT}/callback'
SCOPES = ('user-read-private user-top-read user-read-recently-played user-library-read '
          'playlist-read-private playlist-read-collaborative user-follow-read')


class SpotifyAuthError(RuntimeError):
    pass


def pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).decode().rstrip('=')
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    return verifier, challenge


def authorize_url(client_id: str, challenge: str, state: str) -> str:
    return AUTH_URL + '?' + urlencode({
        'client_id': client_id, 'response_type': 'code', 'redirect_uri': REDIRECT_URI,
        'code_challenge_method': 'S256', 'code_challenge': challenge, 'scope': SCOPES, 'state': state,
    })


def wait_for_callback(expected_state: str, timeout_s: int = 240) -> str:
    """Servidor local de uso único que recebe o redirecionamento do login e devolve o 'code'."""
    result: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            q = parse_qs(urlsplit(self.path).query)
            ok = urlsplit(self.path).path == '/callback' and q.get('state', [''])[0] == expected_state
            if ok and q.get('code'):
                result['code'] = q['code'][0]
                body = 'Spotify conectado ao Zero Music. Pode fechar esta aba.'
            else:
                result['error'] = q.get('error', ['resposta inválida'])[0]
                body = 'Não foi possível conectar o Spotify: ' + result['error']
            data = f'<html><body style="background:#080808;color:#F2F0E8;font-family:Segoe UI;padding:40px">' \
                   f'<h2 style="color:#D4AF37">Zero Music</h2><p>{body}</p></body></html>'.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_a):
            pass

    srv = HTTPServer(('127.0.0.1', REDIRECT_PORT), Handler)
    srv.timeout = 1
    deadline = time.monotonic() + timeout_s
    try:
        while not result and time.monotonic() < deadline:
            srv.handle_request()
    finally:
        srv.server_close()
    if 'code' in result:
        return result['code']
    raise SpotifyAuthError(result.get('error') or 'tempo esgotado aguardando o login')


class SpotifyClient:
    def __init__(self, store_path: Path, client_id: str = '', session: requests.Session | None = None):
        self.store_path = Path(store_path)
        self.client_id = client_id
        self.http = session or requests.Session()
        self._lock = threading.Lock()
        self.tokens: dict = {}
        try:
            data = json.loads(self.store_path.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                self.tokens = data
                self.client_id = client_id or data.get('client_id', '')
        except (OSError, ValueError):
            pass

    # -- autenticação ----------------------------------------------------------
    @property
    def connected(self) -> bool:
        return bool(self.tokens.get('refresh_token') and self.client_id)

    def _save(self) -> None:
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.store_path.with_suffix('.tmp')
        tmp.write_text(json.dumps({**self.tokens, 'client_id': self.client_id}), encoding='utf-8')
        tmp.replace(self.store_path)

    def logout(self) -> None:
        self.tokens = {}
        try:
            self.store_path.unlink()
        except OSError:
            pass

    def exchange_code(self, code: str, verifier: str) -> None:
        r = self.http.post(TOKEN_URL, data={
            'grant_type': 'authorization_code', 'code': code, 'redirect_uri': REDIRECT_URI,
            'client_id': self.client_id, 'code_verifier': verifier,
        }, timeout=15)
        self._store_token_response(r)

    def _store_token_response(self, r) -> None:
        if r.status_code != 200:
            raise SpotifyAuthError(f'Spotify recusou o login (HTTP {r.status_code})')
        js = r.json()
        self.tokens['access_token'] = js['access_token']
        self.tokens['expires_at'] = time.time() + int(js.get('expires_in', 3600)) - 60
        if js.get('refresh_token'):
            self.tokens['refresh_token'] = js['refresh_token']
        self._save()

    def _refresh(self) -> None:
        if not self.tokens.get('refresh_token'):
            raise SpotifyAuthError('Spotify não conectado')
        r = self.http.post(TOKEN_URL, data={
            'grant_type': 'refresh_token', 'refresh_token': self.tokens['refresh_token'], 'client_id': self.client_id,
        }, timeout=15)
        self._store_token_response(r)

    def _token(self) -> str:
        with self._lock:
            if not self.tokens.get('access_token') or time.time() >= float(self.tokens.get('expires_at', 0)):
                self._refresh()
            return self.tokens['access_token']

    def get(self, path: str, params: dict | None = None) -> dict:
        url = path if path.startswith('http') else API + path
        for attempt in range(3):
            r = self.http.get(url, params=params, headers={'Authorization': f'Bearer {self._token()}'}, timeout=15)
            if r.status_code == 401 and attempt == 0:
                self.tokens['expires_at'] = 0
                continue
            if r.status_code == 429:
                time.sleep(min(5, int(r.headers.get('Retry-After', '1') or 1)))
                continue
            if r.status_code == 204:
                return {}
            if r.status_code != 200:
                raise RuntimeError(f'Spotify HTTP {r.status_code} em {path}')
            return r.json()
        raise RuntimeError(f'Spotify indisponível em {path}')

    # -- dados da conta -----------------------------------------------------------
    def me(self) -> dict:
        return self.get('/me')

    def top_artists(self, time_range: str = 'medium_term', limit: int = 20) -> list[dict]:
        return self.get('/me/top/artists', {'time_range': time_range, 'limit': limit}).get('items', [])

    def top_tracks(self, time_range: str = 'medium_term', limit: int = 50) -> list[dict]:
        return [to_track(t) for t in self.get('/me/top/tracks', {'time_range': time_range, 'limit': limit}).get('items', [])]

    def recently_played(self, limit: int = 30) -> list[dict]:
        items = self.get('/me/player/recently-played', {'limit': limit}).get('items', [])
        return [to_track(i.get('track') or {}) for i in items if i.get('track')]

    def saved_tracks(self, limit: int = 50) -> list[dict]:
        items = self.get('/me/tracks', {'limit': limit}).get('items', [])
        return [to_track(i.get('track') or {}) for i in items if i.get('track')]

    def playlists(self, limit: int = 30) -> list[dict]:
        out = []
        for pl in self.get('/me/playlists', {'limit': limit}).get('items', []) or []:
            if not pl:
                continue
            imgs = pl.get('images') or []
            out.append({'id': pl.get('id'), 'name': pl.get('name') or '', 'owner': (pl.get('owner') or {}).get('display_name') or '',
                        'count': (pl.get('tracks') or {}).get('total') or 0, 'image': imgs[0]['url'] if imgs else '',
                        'url': (pl.get('external_urls') or {}).get('spotify', '')})
        return out

    def playlist_tracks(self, playlist_id: str, limit: int = 100) -> list[dict]:
        items = self.get(f'/playlists/{playlist_id}/tracks', {'limit': limit}).get('items', [])
        return [to_track(i.get('track') or {}) for i in items if i.get('track') and (i['track'].get('type') == 'track')]

    def artist_top_tracks(self, artist_id: str, market: str = 'BR') -> list[dict]:
        return [to_track(t) for t in self.get(f'/artists/{artist_id}/top-tracks', {'market': market}).get('tracks', [])]


def to_track(t: dict) -> dict:
    """Formato de faixa usado no app (o mesmo das prévias de playlist)."""
    alb = t.get('album') or {}
    imgs = alb.get('images') or []
    return {
        'title': str(t.get('name') or ''),
        'artist': ', '.join(a.get('name', '') for a in (t.get('artists') or []) if a.get('name')),
        'artist_ids': [a.get('id') for a in (t.get('artists') or []) if a.get('id')],
        'album': str(alb.get('name') or ''),
        'duration_s': int(t.get('duration_ms') or 0) // 1000,
        'isrc': str((t.get('external_ids') or {}).get('isrc') or '').upper(),
        'url': (t.get('external_urls') or {}).get('spotify', ''),
        'cover_url': imgs[-1]['url'] if imgs else '',
        'cover_big': imgs[0]['url'] if imgs else '',
        'spotify_id': t.get('id') or '',
        'album_artist': ', '.join(a.get('name', '') for a in (alb.get('artists') or []) if a.get('name')),
        'release_date': str(alb.get('release_date') or ''),
        'track_number': int(t.get('track_number') or 0) or '',
        'disc_number': int(t.get('disc_number') or 0) or '',
        'track_total': int(alb.get('total_tracks') or 0) or '',
    }


def _genre_family(genres: list[str]) -> str:
    g = ' '.join(genres or []).lower()
    for fam, keys in (('Rock', ('rock', 'punk', 'grunge', 'metal')), ('Indie', ('indie', 'alternative', 'shoegaze')),
                      ('Hip-Hop', ('hip hop', 'rap', 'trap', 'drill')), ('Funk & Phonk', ('funk', 'phonk')),
                      ('Eletrônica', ('house', 'techno', 'edm', 'electro', 'dance', 'trance', 'dubstep')),
                      ('MPB & Brasil', ('mpb', 'samba', 'bossa', 'sertanejo', 'pagode', 'forro', 'brazil')),
                      ('Pop', ('pop',)), ('R&B & Soul', ('r&b', 'soul')), ('Anime & J-Pop', ('anime', 'j-pop', 'j-rock', 'japan')),
                      ('K-Pop', ('k-pop', 'korean')), ('Jazz', ('jazz',)), ('Clássica', ('classical', 'orchestra'))):
        if any(k in g for k in keys):
            return fam
    return 'Variados'


def build_daily_mixes(top_artists: list[dict], user_tracks: list[dict], artist_tracks: dict[str, list[dict]],
                      max_mixes: int = 6, mix_size: int = 30, day: date | None = None) -> list[dict]:
    """Agrupa os artistas favoritos por estilo e monta até 6 mixes de ~30 faixas, renovados por dia.

    Cada mix mistura faixas que o usuário já ouve (top + curtidas) com as mais populares dos mesmos
    artistas, intercalando artistas e sem repetir faixa entre os mixes.
    """
    day = day or date.today()
    groups: dict[str, list[dict]] = {}
    for a in top_artists:
        groups.setdefault(_genre_family(a.get('genres') or []), []).append(a)
    ordered = sorted(groups.items(), key=lambda kv: -len(kv[1]))
    used: set[str] = set()
    mixes: list[dict] = []
    for fam, artists in ordered:
        if len(mixes) >= max_mixes:
            break
        artists = artists[:6]
        ids = {a.get('id') for a in artists}
        rng = random.Random(f'{day.isoformat()}|{fam}')
        per_artist: list[list[dict]] = []
        for a in artists:
            mine = [t for t in user_tracks if a.get('id') in (t.get('artist_ids') or [])]
            pop = list(artist_tracks.get(a.get('id'), []))
            rng.shuffle(pop)
            per_artist.append(mine + pop)
        tracks: list[dict] = []
        while len(tracks) < mix_size and any(per_artist):
            for lst in per_artist:
                while lst:
                    t = lst.pop(0)
                    key = t.get('spotify_id') or f"{t.get('artist')}|{t.get('title')}".lower()
                    if key not in used:
                        used.add(key)
                        tracks.append(t)
                        break
                if len(tracks) >= mix_size:
                    break
        # faixas do próprio usuário de outros artistas do mesmo estilo completam o mix
        if len(tracks) < 12:
            continue
        rng.shuffle(tracks)
        names = [a.get('name', '') for a in artists[:3]]
        imgs = artists[0].get('images') or []
        mixes.append({
            'name': f'Mix diário {len(mixes) + 1}', 'subtitle': f'{fam} • ' + ', '.join(n for n in names if n),
            'image': imgs[0]['url'] if imgs else (tracks[0].get('cover_big') or ''), 'tracks': tracks,
            'seed_artists': [a.get('id') for a in artists if a.get('id') in ids],
        })
    return mixes
