"""Histórico de reprodução local (tocadas recentemente e artistas mais ouvidos), sem Qt."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path


class PlayHistory:
    MAX = 2000

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self.items: list[dict] = []
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if isinstance(data, list):
                self.items = [d for d in data if isinstance(d, dict)]
        except (OSError, ValueError):
            self.items = []

    def record(self, track: dict, now: float | None = None) -> None:
        title = str(track.get('title') or '').strip()
        if not title:
            return
        entry = {
            'title': title,
            'artist': str(track.get('artist') or '').strip(),
            'path': str(track.get('orig_path') or track.get('path') or ''),
            'url': str(track.get('url') or ''),
            'cover_url': str(track.get('cover_url') or ''),
            'ts': float(now if now is not None else time.time()),
        }
        with self._lock:
            last = self.items[-1] if self.items else None
            if last and last['title'] == entry['title'] and last['artist'] == entry['artist'] and entry['ts'] - last['ts'] < 30:
                return  # mesma faixa reaberta (EQ, reconexão): não conta duas vezes
            self.items.append(entry)
            self.items = self.items[-self.MAX:]
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f'{self.path.name}.{threading.get_ident()}.tmp')
            tmp.write_text(json.dumps(self.items, ensure_ascii=False), encoding='utf-8')
            tmp.replace(self.path)

    def recent(self, n: int = 20) -> list[dict]:
        seen: set[tuple] = set()
        out: list[dict] = []
        for it in reversed(self.items):
            key = (it['title'].casefold(), it['artist'].casefold())
            if key in seen:
                continue
            seen.add(key)
            out.append(it)
            if len(out) >= n:
                break
        return out

    def top_artists(self, n: int = 12, since_days: int = 90, now: float | None = None) -> list[tuple[str, int]]:
        cutoff = (now if now is not None else time.time()) - since_days * 86400
        counts: dict[str, int] = {}
        names: dict[str, str] = {}
        for it in self.items:
            if it['ts'] < cutoff or not it['artist']:
                continue
            main = it['artist'].split(',')[0].split(' feat')[0].strip()
            k = main.casefold()
            counts[k] = counts.get(k, 0) + 1
            names.setdefault(k, main)
        return [(names[k], c) for k, c in sorted(counts.items(), key=lambda kv: -kv[1])[:n]]
