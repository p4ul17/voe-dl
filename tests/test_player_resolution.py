import base64
import codecs
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from bs4 import BeautifulSoup
from requests import Response

from voe_dl import downloader
from voe_dl.sources import SOURCE_METHODS


def player_page(config):
    payload = base64.b64encode(json.dumps(config).encode()).decode()[::-1]
    shifted = ''.join(chr(ord(c) + 3) for c in payload)
    encoded = codecs.encode(base64.b64encode(shifted.encode()).decode(), 'rot13')
    return ('<script>debugger; var ad = "https://ads.example/clip.mp4";</script>'
            f'<script type="application/json">{json.dumps([encoded])}</script>')


class PlayerResolutionTests(unittest.TestCase):
    def test_player_config_precedes_unrelated_media(self):
        playlist = 'https://cdn.example/master.m3u8'
        mp4 = 'https://cdn.example/movie.mp4'
        for config, expected in [
            ({'direct_access_allowed': False, 'direct_access_url': mp4, 'source': playlist}, {'hls': playlist}),
            ({'direct_access_allowed': True, 'direct_access_url': mp4, 'source': playlist}, {'mp4': mp4}),
            ({'direct_access_url': mp4}, {'mp4': mp4}),
            ({'direct_access_url': None, 'source': playlist}, {'hls': playlist}),
            ({'mp4': '', 'hls': playlist}, {'hls': playlist}),
        ]:
            with self.subTest(config=config):
                html = player_page(config)
                soup = BeautifulSoup(html, 'html.parser')
                matches = (method(soup, html, 'https://voe.sx/e/abcdefghijkl') for method in SOURCE_METHODS)
                self.assertEqual(next(filter(None, matches)), expected)

    def test_filename_404_retries_only_the_short_voe_url(self):
        for prefix in ('/', '/e/'):
            with self.subTest(prefix=prefix):
                short = 'https://voe.sx' + prefix + 'abcdefghijkl'
                original = short + '/episode.mp4?lang=en'
                missing, player = Response(), Response()
                missing.status_code, player.status_code = 404, 200
                player._content = player_page({'source': 'https://cdn.example/master.m3u8'}).encode()
                args = SimpleNamespace(name='episode', dry_run=True)
                with patch.object(downloader.session, 'get', side_effect=[missing, player]) as get, \
                        patch.object(downloader.time, 'sleep'), patch.object(downloader, 'PIPED', False):
                    self.assertTrue(downloader.download(original, args))
                self.assertEqual([call.args[0] for call in get.call_args_list], [original, short + '?lang=en'])


if __name__ == '__main__':
    unittest.main()
