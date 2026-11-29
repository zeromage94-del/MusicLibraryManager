"""Entry point do CLI tiddl quando congelado pelo PyInstaller."""
import sys

for _stream in (sys.stdout, sys.stderr):
    if _stream is not None and hasattr(_stream, 'reconfigure'):
        _stream.reconfigure(encoding='utf-8', errors='replace')

try:
    from tiddl.cli.app import app as main_cli
except ImportError:
    from tiddl.cli import cli as main_cli

if __name__ == '__main__':
    main_cli()
