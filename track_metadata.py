"""Leitura, gravação e recuperação de metadados de faixas locais.

Um único lugar para:
- ler todos os campos (tags + parâmetros técnicos reais) de FLAC, MP3, M4A, Ogg Vorbis, Opus e WAV;
- gravar tags no padrão de cada contêiner (Vorbis Comments, ID3v2.4, átomos MP4) sem recodificar o áudio;
- converter os dicionários de faixa dos importadores (Spotify, YouTube Music, TIDAL) em metadados;
- recuperar metadados de músicas antigas a partir de dados já armazenados ou do MusicBrainz (ISRC/busca).

Regras: nunca inventar valores; nunca apagar uma tag existente com um valor vazio; só sobrescrever
campos já preenchidos quando o chamador pedir (``overwrite``), e mesmo assim só com valores não vazios.
"""
from __future__ import annotations

import base64
import re
import threading
import time
from pathlib import Path
from typing import Callable, Iterable

AUDIO_EXTS = frozenset({'.flac', '.mp3', '.m4a', '.mp4', '.ogg', '.opus', '.wav'})

# Campos textuais conhecidos (chave interna -> descrição usada na interface).
TEXT_FIELDS = ('title', 'artist', 'album_artist', 'album', 'date', 'track_number', 'track_total',
               'disc_number', 'disc_total', 'genre', 'isrc', 'version', 'composer', 'label', 'copyright')

_VERSION_RE = re.compile(
    r'[\(\[\-–]\s*((?:\d{4}\s+)?(?:remaster(?:ed)?|remix|live|acoustic|ac[uú]stic[oa]|ao vivo|radio edit|'
    r'extended(?: mix)?|instrumental|demo|edit|version|vers[aã]o|mono|stereo|deluxe|sped up|slowed)[^\)\]]*)[\)\]]?',
    re.I,
)
_FEAT_RE = re.compile(r'\s*[\(\[]?\s*(?:feat\.?|ft\.?|featuring|with|part\.?|participa[cç][aã]o de)\s+([^\)\]]+)[\)\]]?', re.I)
_ISRC_RE = re.compile(r'^[A-Z]{2}[A-Z0-9]{3}\d{7}$')


# ─────────────────────────────── utilidades ───────────────────────────────

def clean_isrc(value) -> str:
    s = re.sub(r'[^A-Za-z0-9]', '', str(value or '')).upper()
    return s if _ISRC_RE.match(s) else ''


def year_of(date_value) -> str:
    m = re.search(r'(\d{4})', str(date_value or ''))
    return m.group(1) if m else ''


def featured_artists(title: str, artist: str = '') -> list[str]:
    """Participações citadas no título ("feat.", "ft.", "with") ou como artistas extras separados por vírgula."""
    found: list[str] = []
    for m in _FEAT_RE.finditer(title or ''):
        for name in re.split(r'\s*(?:,|&| e | and |;)\s*', m.group(1)):
            name = name.strip(' )]')
            if name and name.lower() not in (f.lower() for f in found):
                found.append(name)
    parts = [a.strip() for a in re.split(r'\s*[,;]\s*', artist or '') if a.strip()]
    for extra in parts[1:]:
        if extra.lower() not in (f.lower() for f in found):
            found.append(extra)
    return found


def version_of(title: str) -> str:
    m = _VERSION_RE.search(title or '')
    return m.group(1).strip() if m else ''


def _first(v) -> str:
    if v is None:
        return ''
    if isinstance(v, (list, tuple)):
        for x in v:
            s = _first(x)
            if s:
                return s
        return ''
    if isinstance(v, bytes):
        try:
            return v.decode('utf-8', 'replace').strip()
        except Exception:
            return ''
    return str(v).strip()


def _split_num(v) -> tuple[str, str]:
    """'3/12' -> ('3', '12'); (3, 12) -> ('3','12'); '3' -> ('3','')."""
    if isinstance(v, (list, tuple)) and v and isinstance(v[0], (list, tuple)):
        v = v[0]
    if isinstance(v, (list, tuple)):
        a = str(v[0]) if len(v) > 0 and v[0] else ''
        b = str(v[1]) if len(v) > 1 and v[1] else ''
        return a, b
    s = _first(v)
    if '/' in s:
        a, _, b = s.partition('/')
        return a.strip(), b.strip()
    return s, ''


def format_duration(seconds) -> str:
    try:
        s = int(round(float(seconds or 0)))
    except (TypeError, ValueError):
        return ''
    if s <= 0:
        return ''
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f'{h}:{m:02d}:{sec:02d}' if h else f'{m}:{sec:02d}'


def quality_label(meta: dict) -> str:
    """Rótulo de qualidade baseado nos parâmetros reais do arquivo (não no nome da extensão)."""
    codec = (meta.get('codec') or '').upper()
    sr = int(meta.get('sample_rate') or 0)
    bits = int(meta.get('bit_depth') or 0)
    br = int(meta.get('bitrate') or 0)
    if codec in ('FLAC', 'ALAC', 'WAV', 'PCM'):
        parts = [codec, 'lossless']
        if bits:
            parts.append(f'{bits} bits')
        if sr:
            parts.append(f'{sr / 1000:g} kHz')
        if bits > 16 or sr > 48000:
            parts.append('Hi-Res')
        return ' • '.join(parts)
    parts = [codec or 'Desconhecido', 'com perdas']
    if br:
        parts.append(f'{round(br / 1000)} kbps')
    if sr:
        parts.append(f'{sr / 1000:g} kHz')
    return ' • '.join(parts)


# ─────────────────────────────── leitura ───────────────────────────────

def _empty_meta(path: Path) -> dict:
    return {
        'path': str(path), 'title': '', 'artist': '', 'artists': [], 'featured': [], 'album_artist': '',
        'album': '', 'date': '', 'year': '', 'track_number': '', 'track_total': '', 'disc_number': '',
        'disc_total': '', 'genre': '', 'isrc': '', 'version': '', 'composer': '', 'label': '', 'copyright': '',
        'duration': 0.0, 'codec': '', 'bitrate': 0, 'sample_rate': 0, 'bit_depth': 0, 'channels': 0,
        'lossless': False, 'has_cover': False, 'cover_mime': '', 'lyrics': '', 'lyrics_synced': False,
        'lyrics_source': '', 'size': 0, 'error': '',
    }


def _vorbis_get(tags, *keys) -> list[str]:
    if not tags:
        return []
    for k in keys:
        for cand in (k, k.upper(), k.lower()):
            try:
                v = tags.get(cand)
            except Exception:
                v = None
            if v:
                return [str(x) for x in v if str(x).strip()]
    return []


def _read_vorbis(meta: dict, tags) -> None:
    arts = _vorbis_get(tags, 'artist')
    meta['artists'] = arts
    meta['artist'] = '; '.join(arts) if len(arts) > 1 else (arts[0] if arts else '')
    meta['title'] = _first(_vorbis_get(tags, 'title'))
    meta['album_artist'] = _first(_vorbis_get(tags, 'albumartist', 'album artist', 'album_artist'))
    meta['album'] = _first(_vorbis_get(tags, 'album'))
    meta['date'] = _first(_vorbis_get(tags, 'date', 'year', 'originaldate'))
    tn, tt = _split_num(_first(_vorbis_get(tags, 'tracknumber')))
    meta['track_number'] = tn
    meta['track_total'] = tt or _first(_vorbis_get(tags, 'tracktotal', 'totaltracks'))
    dn, dt = _split_num(_first(_vorbis_get(tags, 'discnumber')))
    meta['disc_number'] = dn
    meta['disc_total'] = dt or _first(_vorbis_get(tags, 'disctotal', 'totaldiscs'))
    meta['genre'] = '; '.join(_vorbis_get(tags, 'genre'))
    meta['isrc'] = clean_isrc(_first(_vorbis_get(tags, 'isrc')))
    meta['version'] = _first(_vorbis_get(tags, 'version'))
    meta['composer'] = _first(_vorbis_get(tags, 'composer'))
    meta['label'] = _first(_vorbis_get(tags, 'label', 'organization', 'publisher'))
    meta['copyright'] = _first(_vorbis_get(tags, 'copyright'))
    lyr = _first(_vorbis_get(tags, 'lyrics', 'unsyncedlyrics', 'syncedlyrics'))
    if lyr:
        meta['lyrics'] = lyr
        meta['lyrics_source'] = 'embutida'
    if _vorbis_get(tags, 'metadata_block_picture'):
        meta['has_cover'] = True


def _read_id3(meta: dict, id3) -> None:
    def txt(fid: str) -> list[str]:
        fr = id3.get(fid) if id3 is not None else None
        return [str(x) for x in (getattr(fr, 'text', None) or []) if str(x).strip()]

    arts = txt('TPE1')  # ID3v2.4 guarda vários artistas como valores separados
    meta['artists'] = arts
    meta['artist'] = '; '.join(arts) if len(arts) > 1 else (arts[0] if arts else '')
    meta['title'] = _first(txt('TIT2'))
    meta['album_artist'] = _first(txt('TPE2'))
    meta['album'] = _first(txt('TALB'))
    meta['date'] = _first(txt('TDRC')) or _first(txt('TYER')) or _first(txt('TDRL'))
    meta['track_number'], meta['track_total'] = _split_num(_first(txt('TRCK')))
    meta['disc_number'], meta['disc_total'] = _split_num(_first(txt('TPOS')))
    meta['genre'] = '; '.join(txt('TCON'))
    meta['isrc'] = clean_isrc(_first(txt('TSRC')))
    meta['composer'] = _first(txt('TCOM'))
    meta['label'] = _first(txt('TPUB'))
    meta['copyright'] = _first(txt('TCOP'))
    meta['version'] = _first(txt('TIT3'))
    if id3 is not None:
        if id3.getall('APIC'):
            meta['has_cover'] = True
            meta['cover_mime'] = str(getattr(id3.getall('APIC')[0], 'mime', '') or '')
        sylt = id3.getall('SYLT')
        uslt = id3.getall('USLT')
        if uslt and str(getattr(uslt[0], 'text', '') or '').strip():
            meta['lyrics'] = str(uslt[0].text)
            meta['lyrics_source'] = 'embutida'
        if sylt:
            meta['lyrics_synced'] = True
            meta['lyrics_source'] = 'embutida'


def _read_mp4(meta: dict, tags) -> None:
    def g(key: str) -> list:
        try:
            v = tags.get(key) if tags is not None else None
        except Exception:
            v = None
        return list(v or [])

    arts = [str(x) for x in g('\xa9ART') if str(x).strip()]
    meta['artists'] = arts
    meta['artist'] = '; '.join(arts) if len(arts) > 1 else (arts[0] if arts else '')
    meta['title'] = _first(g('\xa9nam'))
    meta['album_artist'] = _first(g('aART'))
    meta['album'] = _first(g('\xa9alb'))
    meta['date'] = _first(g('\xa9day'))
    for key, num_k, tot_k in (('trkn', 'track_number', 'track_total'), ('disk', 'disc_number', 'disc_total')):
        pair = tuple((g(key) or [(0, 0)])[0]) + (0, 0)
        meta[num_k] = str(pair[0]) if pair[0] else ''
        meta[tot_k] = str(pair[1]) if pair[1] else ''
    meta['genre'] = '; '.join(str(x) for x in g('\xa9gen'))
    meta['isrc'] = clean_isrc(_first(g('----:com.apple.iTunes:ISRC')))
    meta['composer'] = _first(g('\xa9wrt'))
    meta['label'] = _first(g('----:com.apple.iTunes:LABEL'))
    meta['copyright'] = _first(g('cprt'))
    meta['version'] = _first(g('----:com.apple.iTunes:VERSION'))
    lyr = _first(g('\xa9lyr'))
    if lyr:
        meta['lyrics'] = lyr
        meta['lyrics_source'] = 'embutida'
    if g('covr'):
        meta['has_cover'] = True


def read_track_metadata(path: Path | str) -> dict:
    """Lê tags e parâmetros técnicos reais. Nunca lança exceção: problemas vão em ``meta['error']``."""
    p = Path(path)
    meta = _empty_meta(p)
    try:
        meta['size'] = p.stat().st_size
    except OSError as exc:
        meta['error'] = f'Arquivo inacessível: {exc}'
        return meta
    ext = p.suffix.lower()
    try:
        from mutagen import File as MFile
        mf = MFile(p)
    except Exception as exc:
        meta['error'] = f'Não foi possível ler o arquivo ({type(exc).__name__}).'
        mf = None
    if mf is not None:
        info = getattr(mf, 'info', None)
        meta['duration'] = float(getattr(info, 'length', 0) or 0)
        meta['sample_rate'] = int(getattr(info, 'sample_rate', 0) or 0)
        meta['channels'] = int(getattr(info, 'channels', 0) or 0)
        meta['bitrate'] = int(getattr(info, 'bitrate', 0) or 0)
        meta['bit_depth'] = int(getattr(info, 'bits_per_sample', 0) or 0)
        cls = type(mf).__name__
        if cls == 'FLAC':
            meta['codec'] = 'FLAC'
            _read_vorbis(meta, mf.tags)
            if getattr(mf, 'pictures', None):
                meta['has_cover'] = True
                meta['cover_mime'] = str(mf.pictures[0].mime or '')
        elif cls in ('OggVorbis', 'OggOpus', 'OggFLAC'):
            meta['codec'] = {'OggVorbis': 'VORBIS', 'OggOpus': 'OPUS', 'OggFLAC': 'FLAC'}[cls]
            _read_vorbis(meta, mf.tags)
        elif cls == 'MP3':
            meta['codec'] = 'MP3'
            _read_id3(meta, mf.tags)
        elif cls == 'MP4':
            codec = str(getattr(info, 'codec', '') or '').lower()
            meta['codec'] = 'ALAC' if codec.startswith('alac') else ('AAC' if codec.startswith('mp4a') or not codec else codec.upper())
            _read_mp4(meta, mf.tags)
        elif cls == 'WAVE':
            meta['codec'] = 'WAV'
            if mf.tags is not None:
                _read_id3(meta, mf.tags)
        else:
            meta['codec'] = ext.lstrip('.').upper()
    elif not meta['error']:
        meta['error'] = 'Formato não reconhecido ou arquivo corrompido.'
    meta['lossless'] = meta['codec'] in ('FLAC', 'ALAC', 'WAV')
    # Bitrate médio real para lossless (o mutagen dá 0 em alguns casos)
    if not meta['bitrate'] and meta['duration'] > 0 and meta['size']:
        meta['bitrate'] = int(meta['size'] * 8 / meta['duration'])
    meta['year'] = year_of(meta['date'])
    if not meta['featured']:
        meta['featured'] = featured_artists(meta['title'], ', '.join(meta['artists']) if len(meta['artists']) > 1 else '')
    if not meta['version']:
        meta['version'] = version_of(meta['title'])
    if not meta['lyrics']:
        for cand in (p.with_suffix('.lrc'), p.with_suffix('.txt')):
            try:
                if cand.is_file() and cand.stat().st_size > 0:
                    meta['lyrics'] = cand.read_text(encoding='utf-8', errors='replace')
                    meta['lyrics_source'] = f'arquivo {cand.suffix}'
                    break
            except OSError:
                pass
    if meta['lyrics'] and re.search(r'^\s*\[\d{1,2}:\d{2}', meta['lyrics'], re.M):
        meta['lyrics_synced'] = True
    meta['quality'] = quality_label(meta)
    return meta


def missing_fields(meta: dict) -> list[str]:
    """Campos essenciais ausentes, para decidir se vale a pena recuperar."""
    out = []
    for k in ('title', 'artist', 'album'):
        if not meta.get(k):
            out.append(k)
    if not meta.get('has_cover'):
        out.append('cover')
    if not meta.get('isrc'):
        out.append('isrc')
    if not meta.get('date'):
        out.append('date')
    return out


# ─────────────────────────────── gravação ───────────────────────────────

def _image_mime(data: bytes) -> str:
    if data[:3] == b'\xff\xd8\xff':
        return 'image/jpeg'
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return 'image/png'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    return ''


def _image_size(data: bytes) -> tuple[int, int]:
    try:
        if data[:8] == b'\x89PNG\r\n\x1a\n':
            return int.from_bytes(data[16:20], 'big'), int.from_bytes(data[20:24], 'big')
        if data[:3] == b'\xff\xd8\xff':
            i = 2
            while i < len(data) - 9:
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xC0, 0xC1, 0xC2):
                    return int.from_bytes(data[i + 7:i + 9], 'big'), int.from_bytes(data[i + 5:i + 7], 'big')
                seg = int.from_bytes(data[i + 2:i + 4], 'big')
                i += 2 + seg
    except Exception:
        pass
    return 0, 0


def _normalize_write(meta: dict) -> dict:
    out: dict[str, str | list[str]] = {}
    for k in TEXT_FIELDS:
        v = meta.get(k)
        if isinstance(v, (list, tuple)):
            v = [str(x).strip() for x in v if str(x).strip()]
            if v:
                out[k] = v
        elif v not in (None, '', 0):
            s = str(v).strip()
            if s and s != '0':
                out[k] = s
    if 'isrc' in out:
        isrc = clean_isrc(out['isrc'])
        if isrc:
            out['isrc'] = isrc
        else:
            out.pop('isrc')
    if not out.get('date') and meta.get('year'):
        out['date'] = str(meta['year'])
    arts = meta.get('artists')
    if isinstance(arts, (list, tuple)) and [a for a in arts if str(a).strip()]:
        out['artists'] = [str(a).strip() for a in arts if str(a).strip()]
    return out


def _want(existing: str, overwrite: bool) -> bool:
    return overwrite or not (existing or '').strip()


def write_track_metadata(path: Path | str, meta: dict, cover: bytes | None = None, *,
                         overwrite: bool | Iterable[str] = False, replace_cover: bool = False) -> list[str]:
    """Grava os campos de ``meta`` no arquivo (sem recodificar). Retorna os campos efetivamente gravados.

    ``overwrite`` pode ser ``True`` (sobrescreve tudo que vier preenchido), ``False`` (só completa
    campos vazios) ou uma coleção com os nomes dos campos que podem ser sobrescritos.
    Valores vazios nunca apagam tags existentes. Lança exceção se o arquivo não puder ser salvo.
    """
    p = Path(path)
    fields = _normalize_write(meta)
    cover = cover if cover and _image_mime(cover) else None
    current = read_track_metadata(p)
    if current.get('error') and not current.get('codec'):
        raise ValueError(current['error'])

    def ow(name: str) -> bool:
        if isinstance(overwrite, bool):
            return overwrite
        return name in set(overwrite)

    plan: dict[str, str | list[str]] = {}
    for k, v in fields.items():
        if k == 'artists':
            continue
        if _want(str(current.get(k) or ''), ow(k)):
            plan[k] = v
    if 'artist' in plan and fields.get('artists'):
        plan['artists'] = fields['artists']
    want_cover = bool(cover) and (replace_cover or not current.get('has_cover'))
    if not plan and not want_cover:
        return []

    from mutagen import File as MFile
    mf = MFile(p)
    if mf is None:
        raise ValueError('Formato não suportado para gravação de tags.')
    cls = type(mf).__name__
    written: list[str] = []
    if cls in ('FLAC', 'OggVorbis', 'OggOpus', 'OggFLAC'):
        if mf.tags is None:
            mf.add_tags()
        vmap = {'title': 'TITLE', 'album_artist': 'ALBUMARTIST', 'album': 'ALBUM', 'date': 'DATE',
                'track_number': 'TRACKNUMBER', 'track_total': 'TRACKTOTAL', 'disc_number': 'DISCNUMBER',
                'disc_total': 'DISCTOTAL', 'genre': 'GENRE', 'isrc': 'ISRC', 'version': 'VERSION',
                'composer': 'COMPOSER', 'label': 'LABEL', 'copyright': 'COPYRIGHT'}
        for k, v in plan.items():
            if k == 'artist':
                mf.tags['ARTIST'] = list(plan.get('artists') or [v]) if isinstance(v, str) else list(v)
                written.append('artist')
            elif k in vmap:
                mf.tags[vmap[k]] = v if isinstance(v, list) else [v]
                written.append(k)
        if want_cover:
            from mutagen.flac import Picture
            pic = Picture()
            pic.type = 3
            pic.mime = _image_mime(cover)
            pic.desc = 'Cover'
            pic.width, pic.height = _image_size(cover)
            pic.depth = 24
            pic.data = cover
            if cls == 'FLAC':
                if replace_cover:
                    mf.clear_pictures()
                mf.add_picture(pic)
            else:
                mf.tags['METADATA_BLOCK_PICTURE'] = [base64.b64encode(pic.write()).decode('ascii')]
            written.append('cover')
        mf.save()
    elif cls in ('MP3', 'WAVE'):
        from mutagen import id3
        if mf.tags is None:
            mf.add_tags()
        tags = mf.tags
        frames = {'title': id3.TIT2, 'album_artist': id3.TPE2, 'album': id3.TALB, 'date': id3.TDRC,
                  'genre': id3.TCON, 'isrc': id3.TSRC, 'composer': id3.TCOM, 'label': id3.TPUB,
                  'copyright': id3.TCOP, 'version': id3.TIT3}
        for k, v in plan.items():
            if k == 'artist':
                arts = list(plan.get('artists') or ([v] if isinstance(v, str) else v))
                tags.setall('TPE1', [id3.TPE1(encoding=3, text=arts)])
                written.append('artist')
            elif k in frames:
                fr = frames[k]
                tags.setall(fr.__name__, [fr(encoding=3, text=v if isinstance(v, list) else [v])])
                written.append(k)
        tn = plan.get('track_number') or current.get('track_number')
        tt = plan.get('track_total') or current.get('track_total')
        if 'track_number' in plan or ('track_total' in plan and tn):
            tags.setall('TRCK', [id3.TRCK(encoding=3, text=[f'{tn}/{tt}' if tt else str(tn)])])
            written.extend(k for k in ('track_number', 'track_total') if k in plan)
        dn = plan.get('disc_number') or current.get('disc_number')
        dt = plan.get('disc_total') or current.get('disc_total')
        if 'disc_number' in plan or ('disc_total' in plan and dn):
            tags.setall('TPOS', [id3.TPOS(encoding=3, text=[f'{dn}/{dt}' if dt else str(dn)])])
            written.extend(k for k in ('disc_number', 'disc_total') if k in plan)
        if want_cover:
            if replace_cover:
                tags.delall('APIC')
            tags.add(id3.APIC(encoding=3, mime=_image_mime(cover), type=3, desc='Cover', data=cover))
            written.append('cover')
        mf.save(v2_version=4) if cls == 'MP3' else mf.save()
    elif cls == 'MP4':
        from mutagen.mp4 import MP4Cover, MP4FreeForm
        if mf.tags is None:
            mf.add_tags()
        tags = mf.tags
        amap = {'title': '\xa9nam', 'album_artist': 'aART', 'album': '\xa9alb', 'date': '\xa9day',
                'genre': '\xa9gen', 'composer': '\xa9wrt', 'copyright': 'cprt'}
        free = {'isrc': 'ISRC', 'label': 'LABEL', 'version': 'VERSION'}

        def as_int(x) -> int:
            try:
                return int(str(x).split('/')[0])
            except (TypeError, ValueError):
                return 0

        for k, v in plan.items():
            if k == 'artist':
                tags['\xa9ART'] = list(plan.get('artists') or ([v] if isinstance(v, str) else v))
                written.append('artist')
            elif k in amap:
                tags[amap[k]] = v if isinstance(v, list) else [v]
                written.append(k)
            elif k in free:
                val = v[0] if isinstance(v, list) else v
                tags[f'----:com.apple.iTunes:{free[k]}'] = [MP4FreeForm(str(val).encode('utf-8'))]
                written.append(k)
        if 'track_number' in plan or 'track_total' in plan:
            tn = as_int(plan.get('track_number') or current.get('track_number'))
            tt = as_int(plan.get('track_total') or current.get('track_total'))
            if tn:
                tags['trkn'] = [(tn, tt)]
                written.extend(k for k in ('track_number', 'track_total') if k in plan)
        if 'disc_number' in plan or 'disc_total' in plan:
            dn = as_int(plan.get('disc_number') or current.get('disc_number'))
            dt = as_int(plan.get('disc_total') or current.get('disc_total'))
            if dn:
                tags['disk'] = [(dn, dt)]
                written.extend(k for k in ('disc_number', 'disc_total') if k in plan)
        if want_cover:
            fmt = MP4Cover.FORMAT_PNG if _image_mime(cover) == 'image/png' else MP4Cover.FORMAT_JPEG
            if _image_mime(cover) in ('image/jpeg', 'image/png'):
                tags['covr'] = [MP4Cover(cover, imageformat=fmt)]
                written.append('cover')
        mf.save()
    else:
        raise ValueError(f'Gravação de tags não suportada para {cls}.')
    return written


# ─────────────────────── conversão dos importadores ───────────────────────

def meta_from_track_dict(t: dict | None) -> dict:
    """Converte o dicionário de faixa dos importadores (Spotify/YouTube Music/TIDAL) em metadados gravá­veis.

    Só usa o que veio da fonte. Para YouTube Music o "álbum" da prévia é o nome da playlist, por isso
    a prévia marca ``album_is_playlist`` e esse valor não é gravado como álbum.
    """
    t = dict(t or {})
    artist = str(t.get('artist') or '').strip()
    artists = t.get('artists') if isinstance(t.get('artists'), (list, tuple)) else None
    if not artists and artist:
        artists = [a.strip() for a in re.split(r'\s*,\s*', artist) if a.strip()]
    meta = {
        'title': str(t.get('title') or '').strip(),
        'artist': artist,
        'artists': list(artists or []),
        'album': '' if t.get('album_is_playlist') else str(t.get('album') or '').strip(),
        'album_artist': str(t.get('album_artist') or '').strip(),
        'date': str(t.get('release_date') or t.get('date') or t.get('year') or '').strip(),
        'track_number': str(t.get('track_number') or '').strip(),
        'track_total': str(t.get('track_total') or '').strip(),
        'disc_number': str(t.get('disc_number') or '').strip(),
        'disc_total': str(t.get('disc_total') or '').strip(),
        'genre': str(t.get('genre') or '').strip(),
        'isrc': clean_isrc(t.get('isrc')),
        'version': str(t.get('version') or '').strip(),
        'label': str(t.get('label') or '').strip(),
        'copyright': str(t.get('copyright') or '').strip(),
    }
    if not meta['track_number'] and t.get('album') and not t.get('album_is_playlist') and t.get('album_track_index'):
        meta['track_number'] = str(t.get('album_track_index'))
    meta['cover_url'] = str(t.get('cover_big') or t.get('cover_url') or '').strip()
    return meta


# ─────────────────────────────── rede ───────────────────────────────

_MB_LOCK = threading.Lock()
_MB_LAST = [0.0]
MB_UA = 'ZeroMusic/1.5 (+https://github.com/zeromage94-del/Zero-Music-PC)'


def _http_get(url: str, params: dict | None = None, timeout: float = 10.0, max_bytes: int = 8 * 1024 * 1024,
              headers: dict | None = None):
    import requests
    h = {'User-Agent': MB_UA}
    h.update(headers or {})
    r = requests.get(url, params=params, timeout=timeout, headers=h, stream=True)
    r.raise_for_status()
    chunks, size = [], 0
    for ch in r.iter_content(65536):
        size += len(ch)
        if size > max_bytes:
            raise ValueError('Resposta grande demais.')
        chunks.append(ch)
    return r.headers.get('Content-Type', ''), b''.join(chunks)


def fetch_cover_bytes(url: str, timeout: float = 10.0, getter: Callable | None = None) -> bytes:
    """Baixa uma capa (JPEG/PNG). Retorna b'' em qualquer falha."""
    if not url or not url.startswith(('http://', 'https://')):
        return b''
    try:
        _ctype, data = (getter or _http_get)(url, timeout=timeout)
    except Exception:
        return b''
    return data if _image_mime(data) in ('image/jpeg', 'image/png') else b''


def _mb_json(path: str, params: dict, getter: Callable | None = None) -> dict:
    """Consulta a API pública do MusicBrainz respeitando o limite de 1 requisição/segundo."""
    import json
    with _MB_LOCK:
        wait = 1.05 - (time.monotonic() - _MB_LAST[0])
        if wait > 0 and getter is None:
            time.sleep(wait)
        _MB_LAST[0] = time.monotonic()
    q = dict(params)
    q['fmt'] = 'json'
    _ctype, data = (getter or _http_get)(f'https://musicbrainz.org/ws/2/{path}', params=q, timeout=12)
    return json.loads(data.decode('utf-8') or '{}')


def _norm(s: str) -> str:
    s = re.sub(r'[\(\[].*?[\)\]]', ' ', (s or '').lower())
    s = re.sub(r'\b(feat|ft|featuring)\b.*', ' ', s)
    return re.sub(r'[^0-9a-zà-ÿ]+', ' ', s).strip()


def _mb_recording_to_meta(rec: dict, want_duration: float = 0) -> dict:
    credits = rec.get('artist-credit') or []
    arts = [c.get('name') or (c.get('artist') or {}).get('name') or '' for c in credits if isinstance(c, dict)]
    arts = [a for a in arts if a]
    releases = rec.get('releases') or []

    def rel_rank(r: dict) -> tuple:
        rg = r.get('release-group') or {}
        official = 0 if (r.get('status') or '').lower() == 'official' else 1
        prim = {'album': 0, 'single': 1, 'ep': 2}.get((rg.get('primary-type') or '').lower(), 3)
        secondary = 1 if rg.get('secondary-types') else 0
        return (official, secondary, prim, r.get('date') or '9999')

    rel = sorted(releases, key=rel_rank)[0] if releases else {}
    meta = {
        'title': rec.get('title') or '',
        'artist': ', '.join(arts),
        'artists': arts,
        'album': rel.get('title') or '',
        'date': rel.get('date') or rec.get('first-release-date') or '',
        'isrc': clean_isrc((rec.get('isrcs') or [''])[0]),
        'mb_release_id': rel.get('id') or '',
        'mb_recording_id': rec.get('id') or '',
    }
    media = rel.get('media') or []
    if media:
        m0 = media[0]
        tr = (m0.get('track') or m0.get('tracks') or [{}])[0]
        if tr.get('number'):
            meta['track_number'] = str(tr.get('number'))
        if m0.get('track-count'):
            meta['track_total'] = str(m0.get('track-count'))
        if m0.get('position'):
            meta['disc_number'] = str(m0.get('position'))
    tags = sorted(rec.get('tags') or [], key=lambda t: -int(t.get('count') or 0))
    if tags:
        meta['genre'] = str(tags[0].get('name') or '').title()
    return meta


def lookup_musicbrainz(meta: dict, duration: float = 0, getter: Callable | None = None) -> dict:
    """Procura a gravação no MusicBrainz por ISRC (prioritário) ou título+artista(+duração).

    Retorna {} quando não há correspondência confiável — nunca devolve um palpite fraco.
    """
    isrc = clean_isrc(meta.get('isrc'))
    if isrc:
        try:
            data = _mb_json(f'isrc/{isrc}', {'inc': 'artist-credits+releases+tags+isrcs'}, getter)
            recs = data.get('recordings') or []
            if recs:
                if duration:
                    recs.sort(key=lambda r: abs((r.get('length') or 0) / 1000 - duration))
                out = _mb_recording_to_meta(recs[0], duration)
                out['isrc'] = isrc
                out['match'] = 'isrc'
                return out
        except Exception:
            pass
    title, artist = str(meta.get('title') or '').strip(), str(meta.get('artist') or '').strip()
    if not title or not artist:
        return {}
    main_artist = re.split(r'\s*[,;&]\s*|\s+feat\.?\s+', artist, flags=re.I)[0]
    q = f'recording:"{title}" AND artist:"{main_artist}"'
    try:
        data = _mb_json('recording', {'query': q, 'limit': 10}, getter)
    except Exception:
        return {}
    want_t, want_a = _norm(title), _norm(main_artist)
    want_ver = version_of(title).lower()
    best, best_score = None, 0.0
    for rec in data.get('recordings') or []:
        rt = _norm(rec.get('title') or '')
        ra = _norm(' '.join((c.get('name') or '') for c in rec.get('artist-credit') or [] if isinstance(c, dict)))
        if rt != want_t or want_a not in ra:
            continue
        # Não confundir versões: remix/live/acústica só casa com a mesma marca de versão
        if version_of(rec.get('title') or '').lower() != want_ver:
            continue
        score = float(rec.get('score') or 0)
        length = (rec.get('length') or 0) / 1000
        if duration and length:
            diff = abs(length - duration)
            if diff > 4:
                continue
            score += 10 - diff
        if score > best_score:
            best, best_score = rec, score
    if not best or best_score < 90:
        return {}
    out = _mb_recording_to_meta(best, duration)
    out['match'] = 'busca'
    return out


def cover_art_archive(release_id: str, getter: Callable | None = None) -> bytes:
    if not release_id:
        return b''
    return fetch_cover_bytes(f'https://coverartarchive.org/release/{release_id}/front-500', getter=getter)


# ─────────────────────────── recuperação em lote ───────────────────────────

_FILENAME_RE = re.compile(r'^(?:\d{1,3}\s*[-.]\s*)?(?P<artist>.+?)\s+-\s+(?P<title>.+)$')


def guess_from_filename(path: Path) -> dict:
    """"01 - Artista - Título.flac" / "Artista - Título.mp3" -> {'artist','title'} (somente se claro)."""
    m = _FILENAME_RE.match(path.stem.strip())
    if not m:
        return {}
    return {'artist': m.group('artist').strip(), 'title': m.group('title').strip()}


def recover_file_metadata(path: Path | str, known: dict | None = None, *, online: bool = True,
                          getter: Callable | None = None) -> dict:
    """Completa os metadados de um arquivo já baixado, sem tocar no áudio.

    Ordem das fontes: tags atuais > ``known`` (dados guardados pelo app, p.ex. histórico/prévia) >
    nome do arquivo (só título/artista) > MusicBrainz (ISRC primeiro). Só preenche campos vazios.
    Retorna {'path', 'written': [...], 'source': ..., 'error': ...}.
    """
    p = Path(path)
    cur = read_track_metadata(p)
    res = {'path': str(p), 'written': [], 'source': '', 'error': ''}
    if cur.get('error') and not cur.get('codec'):
        res['error'] = cur['error']
        return res
    if not missing_fields(cur):
        return res
    merged: dict = {}
    sources: list[str] = []
    if known:
        km = meta_from_track_dict(known)
        merged.update({k: v for k, v in km.items() if v})
        sources.append('dados salvos')
    base = {k: cur.get(k) or merged.get(k) or '' for k in ('title', 'artist', 'isrc')}
    if not base['title'] or not base['artist']:
        g = guess_from_filename(p)
        if g:
            for k in ('title', 'artist'):
                if not base[k] and g.get(k):
                    base[k] = merged[k] = g[k]
            sources.append('nome do arquivo')
    cover = b''
    if online:
        mb = lookup_musicbrainz(base, cur.get('duration') or 0, getter=getter)
        if mb:
            for k, v in mb.items():
                if v and not merged.get(k):
                    merged[k] = v
            sources.append(f'MusicBrainz ({mb.get("match")})')
            if not cur.get('has_cover'):
                cover = cover_art_archive(mb.get('mb_release_id', ''), getter=getter)
        if not cover and not cur.get('has_cover') and merged.get('cover_url'):
            cover = fetch_cover_bytes(merged['cover_url'], getter=getter)
    try:
        res['written'] = write_track_metadata(p, merged, cover or None, overwrite=False)
    except Exception as exc:
        res['error'] = f'Falha ao gravar: {exc}'
    res['source'] = ', '.join(sources)
    return res
