import base64
import codecs
import functools
import http.server
import json
import os
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from voe_dl import downloader


def player_page(config):
    payload = base64.b64encode(json.dumps(config).encode()).decode()[::-1]
    shifted = "".join(chr(ord(c) + 3) for c in payload)
    encoded = codecs.encode(base64.b64encode(shifted.encode()).decode(), "rot13")
    return (
        "<title>Sample Movie</title>"
        '<script>debugger; var ad = "https://ads.example/clip.mp4";</script>'
        f'<script type="application/json">{json.dumps([encoded])}</script>'
    )


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass


class ProgressCallbackTests(unittest.TestCase):
    def test_download_reports_progress_and_writes_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = b"x" * 250000
            with open(os.path.join(tmp, "movie.mp4"), "wb") as handle:
                handle.write(payload)
            server = http.server.ThreadingHTTPServer(
                ("127.0.0.1", 0), functools.partial(QuietHandler, directory=tmp)
            )
            thread = threading.Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
            )
            thread.start()

            def stop_server():
                server.shutdown()
                thread.join(5)
                server.server_close()

            self.addCleanup(stop_server)
            base = "http://127.0.0.1:%d" % server.server_address[1]
            with open(os.path.join(tmp, "page.html"), "w", encoding="utf-8") as handle:
                handle.write(player_page({"direct_access_url": base + "/movie.mp4"}))

            events = []
            args = SimpleNamespace(
                output_dir=tmp,
                name="movie_download",
                dry_run=False,
                proxy=None,
                progress_callback=events.append,
            )
            with patch.object(downloader.time, "sleep"), patch.object(downloader, "PIPED", False):
                result = downloader.download(base + "/page.html", args)

            self.assertTrue(result)
            output_path = os.path.join(tmp, "movie_download.mp4")
            self.assertTrue(os.path.isfile(output_path))
            self.assertEqual(os.path.getsize(output_path), len(payload))
            statuses = [event.get("status") for event in events]
            self.assertIn("downloading", statuses)
            self.assertIn("finished", statuses)
            finished = [event for event in events if event.get("status") == "finished"][-1]
            self.assertTrue(str(finished.get("filename", "")).endswith("movie_download.mp4"))

    def test_incomplete_files_stay_out_of_output_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            media_dir = os.path.join(tmp, "media")
            output_dir = os.path.join(tmp, "downloads")
            temp_dir = os.path.join(tmp, "work")
            os.makedirs(media_dir)
            os.makedirs(output_dir)
            payload = b"x" * 300000
            with open(os.path.join(media_dir, "movie.mp4"), "wb") as handle:
                handle.write(payload)
            server = http.server.ThreadingHTTPServer(
                ("127.0.0.1", 0), functools.partial(QuietHandler, directory=media_dir)
            )
            thread = threading.Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
            )
            thread.start()

            def stop_server():
                server.shutdown()
                thread.join(5)
                server.server_close()

            self.addCleanup(stop_server)
            base = "http://127.0.0.1:%d" % server.server_address[1]
            with open(os.path.join(media_dir, "page.html"), "w", encoding="utf-8") as handle:
                handle.write(player_page({"direct_access_url": base + "/movie.mp4"}))

            observed = {"partial_in_temp": False, "partial_in_output": False}

            def on_progress(data):
                if data.get("status") != "downloading":
                    return
                tmpfilename = data.get("tmpfilename")
                if tmpfilename:
                    tmpfilename = os.path.abspath(str(tmpfilename))
                    if (
                        os.path.dirname(tmpfilename) == os.path.abspath(temp_dir)
                        and tmpfilename.endswith(".part")
                    ):
                        observed["partial_in_temp"] = True
                for name in os.listdir(output_dir):
                    if name.endswith((".part", ".ytdl")) or "Frag" in name:
                        observed["partial_in_output"] = True

            args = SimpleNamespace(
                output_dir=output_dir,
                temp_dir=temp_dir,
                name="movie_download",
                dry_run=False,
                proxy=None,
                progress_callback=on_progress,
            )
            with patch.object(downloader.time, "sleep"), patch.object(downloader, "PIPED", False):
                result = downloader.download(base + "/page.html", args)

            self.assertTrue(result)
            self.assertTrue(observed["partial_in_temp"])
            self.assertFalse(observed["partial_in_output"])
            self.assertEqual(os.listdir(output_dir), ["movie_download.mp4"])
            self.assertEqual(os.listdir(temp_dir), [])


if __name__ == "__main__":
    unittest.main()
