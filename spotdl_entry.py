"""Entry point do CLI spotDL quando congelado pelo PyInstaller."""
import sys

for _stream in (sys.stdout, sys.stderr):
    if _stream is not None and hasattr(_stream, 'reconfigure'):
        _stream.reconfigure(encoding='utf-8', errors='replace')

from spotdl import console_entry_point

if __name__ == '__main__':
    console_entry_point()
