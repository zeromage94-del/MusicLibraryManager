"""Tests for the robust byte-level download helpers (no network, fake session)."""

import unittest

import download_robust as dr


class FakeResp:
    def __init__(self, chunks, status=200, headers=None):
        self._chunks = list(chunks)
        self.status_code = status
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise dr._http_error(self)

    def iter_content(self, chunk_size=65536):
        for c in self._chunks:
            if isinstance(c, Exception):
                raise c
            yield c


class FakeSession:
    """Returns a scripted response per GET; records Range headers seen."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.ranges = []

    def get(self, url, timeout=25, stream=True, headers=None):
        self.ranges.append((headers or {}).get('Range'))
        if not self._responses:
            raise AssertionError('more GETs than scripted responses')
        return self._responses.pop(0)


def flac(nbytes):
    return b'fLaC' + b'\x00' * (nbytes - 4)


class VerifyPayloadTest(unittest.TestCase):
    def test_empty_and_tiny_rejected(self):
        with self.assertRaises(dr.DownloadError):
            dr.verify_audio_payload(b'')
        with self.assertRaises(dr.DownloadError):
            dr.verify_audio_payload(b'fLaC' + b'0' * 10, '.flac')

    def test_flac_signature(self):
        dr.verify_audio_payload(flac(5000), '.flac')
        with self.assertRaises(dr.DownloadError):
            dr.verify_audio_payload(b'ID3' + b'0' * 5000, '.flac')

    def test_m4a_ftyp_at_offset_4(self):
        payload = b'\x00\x00\x00\x20ftyp' + b'0' * 5000
        dr.verify_audio_payload(payload, '.m4a')

    def test_unknown_ext_passes_on_size(self):
        dr.verify_audio_payload(b'0' * 5000, '.weird')


class BackoffTest(unittest.TestCase):
    def test_monotonic_and_capped(self):
        d0 = dr.backoff_delay(0, jitter=0.0)
        d1 = dr.backoff_delay(1, jitter=0.0)
        d9 = dr.backoff_delay(9, jitter=0.0)
        self.assertLess(d0, d1)
        self.assertLessEqual(d9, 12.0)


class FetchToBufferTest(unittest.TestCase):
    def test_happy_path(self):
        sess = FakeSession([FakeResp([b'aaaa', b'bbbb'], headers={'Content-Length': '8'})])
        out = dr.fetch_to_buffer(lambda: sess, 'u', sleep=lambda s: None)
        self.assertEqual(out, b'aaaabbbb')

    def test_retries_transient_then_succeeds(self):
        import requests
        boom = requests.exceptions.ConnectionError('reset')
        sess = FakeSession([
            FakeResp([b'aa', boom]),                       # dies mid-stream
            FakeResp([b'aabb'], status=200),               # retry: no range support -> full restart
        ])
        out = dr.fetch_to_buffer(lambda: sess, 'u', max_retries=3, sleep=lambda s: None)
        self.assertEqual(out, b'aabb')

    def test_range_resume_keeps_prefix(self):
        import requests
        boom = requests.exceptions.ConnectionError('reset')
        sess = FakeSession([
            FakeResp([b'aaaa', boom], headers={'Content-Length': '8', 'Accept-Ranges': 'bytes'}),
            FakeResp([b'bbbb'], status=206),
        ])
        out = dr.fetch_to_buffer(lambda: sess, 'u', max_retries=3, sleep=lambda s: None)
        self.assertEqual(out, b'aaaabbbb')
        self.assertEqual(sess.ranges, [None, 'bytes=4-'])

    def test_truncated_without_range_restarts_clean(self):
        # Server advertises 8 bytes but first pass only yields 4 and no Range support.
        sess = FakeSession([
            FakeResp([b'aaaa'], headers={'Content-Length': '8'}),
            FakeResp([b'aaaabbbb'], headers={'Content-Length': '8'}),
        ])
        out = dr.fetch_to_buffer(lambda: sess, 'u', max_retries=3, sleep=lambda s: None)
        self.assertEqual(out, b'aaaabbbb')

    def test_gives_up_and_raises(self):
        import requests
        sess = FakeSession([FakeResp([requests.exceptions.Timeout('t')]) for _ in range(5)])
        with self.assertRaises(dr.DownloadError):
            dr.fetch_to_buffer(lambda: sess, 'u', max_retries=4, sleep=lambda s: None)

    def test_non_transient_raises_immediately(self):
        sess = FakeSession([FakeResp([ValueError('boom')])])
        with self.assertRaises(ValueError):
            dr.fetch_to_buffer(lambda: sess, 'u', sleep=lambda s: None)

    def test_retryable_status_is_retried(self):
        sess = FakeSession([
            FakeResp([], status=503),
            FakeResp([b'aaaabbbb'], headers={'Content-Length': '8'}),
        ])
        out = dr.fetch_to_buffer(lambda: sess, 'u', max_retries=3, sleep=lambda s: None)
        self.assertEqual(out, b'aaaabbbb')

    def test_cancel_returns_partial(self):
        sess = FakeSession([FakeResp([b'aa', b'bb', b'cc'])])
        state = {'n': 0}

        def cancel():
            state['n'] += 1
            return state['n'] > 2
        out = dr.fetch_to_buffer(lambda: sess, 'u', cancel_check=cancel, sleep=lambda s: None)
        self.assertTrue(out.startswith(b'aa'))


if __name__ == '__main__':
    unittest.main()
