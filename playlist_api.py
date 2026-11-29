"""Non-network URL checks for supported music & playlist links.

These helpers do not scrape songs and cannot certify access to music or FLAC.
"""
from urllib.parse import urlsplit

LOSSLESS_SERVICES = frozenset({'TIDAL', 'Qobuz', 'Deezer'})


def identify_media_url(raw: str):
    """Return service and full input URL, or ('', diagnostic)."""
    raw = raw.strip()
    try:
        url = urlsplit(raw)
        host = (url.hostname or '').lower()
    except ValueError:
        return '', 'URL inválida'
    if url.scheme != 'https' or not host or url.username or url.password:
        return '', 'Use links HTTPS das plataformas'
    pieces = [x for x in url.path.lower().split('/') if x]
    if host == 'open.spotify.com':
        if pieces and pieces[0].startswith('intl-'):
            pieces = pieces[1:]
        if len(pieces) >= 2 and pieces[0] in ('track', 'album', 'playlist', 'artist'):
            return 'Spotify', raw
    elif host in ('tidal.com', 'listen.tidal.com'):
        if pieces and pieces[0] in ('browse', 'view'):
            pieces = pieces[1:]
        if len(pieces) >= 2 and pieces[0] in ('track', 'album', 'playlist', 'artist', 'mix'):
            return 'TIDAL', raw
    elif host in ('play.qobuz.com', 'open.qobuz.com', 'www.qobuz.com', 'qobuz.com'):
        if len(pieces) >= 2 and pieces[0] in ('track', 'album', 'playlist', 'artist', 'interpreter', 'label'):
            return 'Qobuz', raw
    elif host in ('www.deezer.com', 'deezer.com'):
        if pieces and len(pieces[0]) == 2 and pieces[0].isalpha():
            pieces = pieces[1:]
        if len(pieces) >= 2 and pieces[0] in ('track', 'album', 'playlist', 'artist'):
            return 'Deezer', raw
    elif host.endswith('.bandcamp.com') and host != 'bandcamp.com':
        if len(pieces) >= 2 and pieces[0] in ('track', 'album'):
            return 'Bandcamp', raw
    elif host in ('soundcloud.com', 'www.soundcloud.com', 'on.soundcloud.com'):
        if pieces:
            return 'SoundCloud', raw
    elif host in ('music.youtube.com', 'www.youtube.com', 'youtube.com', 'youtu.be'):
        if host == 'youtu.be' and pieces:
            return 'YouTube Music', raw
        if pieces and (pieces[0] in ('watch', 'playlist', 'channel') or pieces[0].startswith('@')):
            return 'YouTube Music', raw
    return '', 'Link não reconhecido (use TIDAL, Spotify, Qobuz, Deezer, Bandcamp, SoundCloud ou YouTube Music)'


def is_playlist_link(raw: str) -> bool:
    """One-click playlist actions accept playlist/mix/sets links."""
    service, _ = identify_media_url(raw)
    if not service:
        return False
    url = urlsplit(raw.strip())
    parts = [x for x in url.path.lower().split('/') if x]
    if service == 'Spotify' and parts and parts[0].startswith('intl-'):
        parts = parts[1:]
    elif service == 'TIDAL' and parts and parts[0] in ('browse', 'view'):
        parts = parts[1:]
    elif service == 'Deezer' and parts and len(parts[0]) == 2 and parts[0].isalpha():
        parts = parts[1:]
    elif service == 'SoundCloud':
        return 'sets' in parts
    elif service == 'YouTube Music':
        return bool(parts and parts[0] == 'playlist') or 'list=' in (url.query or '').lower()
    return bool(parts and parts[0] in ('playlist', 'mix'))


def can_submit_url(raw: str, lossless_only: bool):
    """Validate user-selected policy without claiming a lossy source is lossless."""
    service, result = identify_media_url(raw)
    if not service:
        return '', result
    if lossless_only and service not in LOSSLESS_SERVICES:
        if service == 'Spotify':
            return '', 'Spotify/spotDL não fornece FLAC lossless garantido. Use TIDAL, Qobuz, Deezer ou a aba Playlist Referência.'
        return '', f'{service} não garante FLAC lossless real. Use TIDAL, Qobuz ou Deezer.'
    return service, raw.strip()
