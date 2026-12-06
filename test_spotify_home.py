import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from play_history import PlayHistory
from spotify_web import (REDIRECT_URI, SpotifyClient, authorize_url, build_daily_mixes, pkce_pair, to_track)


def _art(i, genres):
    return {'id': f'a{i}', 'name': f'Artista {i}', 'genres': genres, 'images': [{'url': f'img{i}'}]}


def _tr(i, artist_id, name=None):
    return {'title': name or f'Faixa {i}', 'artist': artist_id, 'artist_ids': [artist_id], 'spotify_id': f's{i}',
            'cover_big': 'c'}


class SpotifyTests(unittest.TestCase):
    def test_pkce_and_url(self):
        v, c = pkce_pair()
        self.assertGreaterEqual(len(v), 43)
        self.assertNotIn('=', c)
        u = authorize_url('cid', c, 'st')
        self.assertIn('code_challenge_method=S256', u)
        self.assertIn('user-top-read', u.replace('+', ' ').replace('%20', ' '))
        self.assertIn('127.0.0.1', REDIRECT_URI)

    def test_to_track(self):
        t = to_track({'name': 'Kids', 'artists': [{'name': 'MGMT', 'id': 'x'}], 'duration_ms': 302000,
                      'external_ids': {'isrc': 'us123'}, 'album': {'name': 'Oracular', 'images': [{'url': 'big'}, {'url': 'small'}]},
                      'id': 'sp1', 'external_urls': {'spotify': 'https://open.spotify.com/track/sp1'}})
        self.assertEqual((t['title'], t['artist'], t['duration_s'], t['isrc'], t['cover_url'], t['cover_big']),
                         ('Kids', 'MGMT', 302, 'US123', 'small', 'big'))

    def test_daily_mixes(self):
        artists = [_art(1, ['indie rock']), _art(2, ['rock']), _art(3, ['funk carioca']), _art(4, ['brazilian phonk'])]
        user = [_tr(i, 'a1') for i in range(5)] + [_tr(100 + i, 'a3') for i in range(3)]
        pops = {f'a{k}': [_tr(1000 * k + i, f'a{k}') for i in range(10)] for k in range(1, 5)}
        mixes = build_daily_mixes(artists, user, pops, day=date(2026, 12, 5))
        self.assertEqual(len(mixes), 2)
        self.assertEqual(mixes[0]['name'], 'Mix diário 1')
        all_ids = [t['spotify_id'] for m in mixes for t in m['tracks']]
        self.assertEqual(len(all_ids), len(set(all_ids)))            # nada repete entre mixes
        self.assertTrue(all(len(m['tracks']) <= 30 for m in mixes))
        again = build_daily_mixes(artists, user, {k: list(v) for k, v in pops.items()}, day=date(2026, 12, 5))
        self.assertEqual([t['spotify_id'] for t in again[0]['tracks']], [t['spotify_id'] for t in mixes[0]['tracks']])
        other_day = build_daily_mixes(artists, user, {k: list(v) for k, v in pops.items()}, day=date(2026, 12, 6))
        self.assertNotEqual([t['spotify_id'] for t in other_day[0]['tracks']], [t['spotify_id'] for t in mixes[0]['tracks']])

    def test_client_refresh_and_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            http = MagicMock()
            ok_token = MagicMock(status_code=200)
            ok_token.json.return_value = {'access_token': 'AT2', 'expires_in': 3600}
            http.post.return_value = ok_token
            unauthorized = MagicMock(status_code=401)
            ok = MagicMock(status_code=200)
            ok.json.return_value = {'display_name': 'Felipe'}
            http.get.side_effect = [unauthorized, ok]
            c = SpotifyClient(Path(tmp) / 's.json', 'cid', session=http)
            self.assertFalse(c.connected)
            c.tokens = {'access_token': 'AT1', 'refresh_token': 'RT', 'expires_at': 9e12}
            self.assertTrue(c.connected)
            self.assertEqual(c.me()['display_name'], 'Felipe')
            self.assertEqual(c.tokens['access_token'], 'AT2')     # renovou após 401
            self.assertEqual(SpotifyClient(Path(tmp) / 's.json').client_id, 'cid')
            c.logout()
            self.assertFalse(c.connected)


class HistoryTests(unittest.TestCase):
    def test_recent_and_top(self):
        with tempfile.TemporaryDirectory() as tmp:
            h = PlayHistory(Path(tmp) / 'h.json')
            h.record({'title': 'A', 'artist': 'X'}, now=1000)
            h.record({'title': 'A', 'artist': 'X'}, now=1010)        # reabertura: ignorada
            h.record({'title': 'B', 'artist': 'Y feat. Z'}, now=1100)
            h.record({'title': 'A', 'artist': 'X'}, now=1200)
            h.record({'title': ''}, now=1300)
            h2 = PlayHistory(Path(tmp) / 'h.json')
            self.assertEqual([i['title'] for i in h2.recent()], ['A', 'B'])
            self.assertEqual(h2.top_artists(now=1300), [('X', 2), ('Y', 1)])


if __name__ == '__main__':
    unittest.main()
