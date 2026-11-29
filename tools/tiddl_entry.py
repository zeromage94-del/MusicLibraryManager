"""Entry point do CLI tiddl quando congelado pelo PyInstaller."""
import shutil
import subprocess
import sys
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if _stream is not None and hasattr(_stream, 'reconfigure'):
        _stream.reconfigure(encoding='utf-8', errors='replace')


def _find_ffmpeg() -> str | None:
    exe_dir = Path(sys.executable).resolve().parent
    for cand in (exe_dir / 'ffmpeg.exe', exe_dir / 'ffmpeg'):
        if cand.is_file():
            return str(cand)
    return shutil.which('ffmpeg')


def _patch_tiddl_flac_unwrap() -> None:
    """Unwrap MP4/DASH-packaged FLAC (ftypiso8) to native fLaC before tiddl writes tags and cover art."""
    try:
        import tiddl.metadata as tmeta
    except ImportError:
        return
    orig_add = getattr(tmeta, 'addMetadata', None)
    if orig_add is None or getattr(orig_add, '_mlm_patched', False):
        return

    def wrapped_add_metadata(track_path, track, cover_data=b'', credits=(), album_artist='', lyrics=''):
        p = Path(track_path)
        if p.suffix.lower() == '.flac' and p.is_file():
            try:
                head = p.read_bytes()[:4]
            except OSError:
                head = b''
            if head != b'fLaC':
                ffmpeg = _find_ffmpeg()
                if ffmpeg:
                    tmp = p.with_name(f'.unwrap_{p.stem}.flac')
                    ok = False
                    for codec_args in (['-c:a', 'copy'], ['-c:a', 'flac']):
                        res = subprocess.run(
                            [ffmpeg, '-y', '-v', 'error', '-i', str(p), '-vn', *codec_args, '-f', 'flac', str(tmp)],
                            capture_output=True,
                        )
                        if res.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
                            ok = True
                            break
                    if ok:
                        tmp.replace(p)
                    elif tmp.exists():
                        tmp.unlink(missing_ok=True)
        return orig_add(track_path, track, cover_data=cover_data, credits=credits, album_artist=album_artist, lyrics=lyrics)

    wrapped_add_metadata._mlm_patched = True
    tmeta.addMetadata = wrapped_add_metadata
    try:
        import tiddl.cli.download as tdl
        if hasattr(tdl, 'addMetadata'):
            tdl.addMetadata = wrapped_add_metadata
    except ImportError:
        pass


_patch_tiddl_flac_unwrap()

try:
    from tiddl.cli.app import app as main_cli
except ImportError:
    from tiddl.cli import cli as main_cli

if __name__ == '__main__':
    main_cli()
