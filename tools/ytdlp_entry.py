"""Entry point do CLI yt-dlp quando congelado pelo PyInstaller."""
import sys

for _stream in (sys.stdout, sys.stderr):
    if _stream is not None and hasattr(_stream, 'reconfigure'):
        _stream.reconfigure(encoding='utf-8', errors='replace')

from yt_dlp import main

if __name__ == '__main__':
    main()
