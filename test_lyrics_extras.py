import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lyrics_extras import (needs_romanization, parse_translation, romanize, romanize_korean, translate_lines,
                           translation_messages)


class RomanizeTests(unittest.TestCase):
    def test_korean(self):
        self.assertEqual(romanize_korean('사랑해'), 'saranghae')
        self.assertEqual(romanize_korean('안녕 하세요!'), 'annyeong haseyo!')
        self.assertEqual(romanize('Hello'), '')
        self.assertTrue(needs_romanization(['abc', '사랑']))
        self.assertFalse(needs_romanization(['Olá', 'mundo']))


class TranslationTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_translation('```json\n["um", "dois"]\n```', 3), ['um', 'dois', ''])
        self.assertEqual(parse_translation('1. um\n2) dois\n3. três\n4. quatro', 3), ['um', 'dois', 'três'])
        msgs = translation_messages(['a', 'b'])
        self.assertIn('2 linhas', msgs[1]['content'])

    def test_request(self):
        http = MagicMock()
        resp = MagicMock(status_code=200)
        resp.json.return_value = {'choices': [{'message': {'content': '["Eu te amo"]'}}]}
        http.post.return_value = resp
        out = translate_lines(['愛してる'], 'https://api.example.com/v1/', 'k', 'm', session=http)
        self.assertEqual(out, ['Eu te amo'])
        url = http.post.call_args[0][0]
        self.assertEqual(url, 'https://api.example.com/v1/chat/completions')
        self.assertEqual(translate_lines([], 'x', 'k', 'm', session=http), [])


if __name__ == '__main__':
    unittest.main()
