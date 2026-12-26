import base64
import codecs
import functools
import http.server
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from voe_dl import web


def wait_for(predicate, timeout=5.0, interval=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("Condition was not met within %.1fs" % timeout)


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


class WebApiTestCase(unittest.TestCase):
    max_concurrent = 1
    auth_user = ""
    auth_password = ""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = web.Config(
            output_dir=os.path.join(self.tmp.name, "downloads"),
            data_dir=os.path.join(self.tmp.name, "data"),
            host="127.0.0.1",
            port=0,
            max_concurrent=self.max_concurrent,
            auth_user=self.auth_user,
            auth_password=self.auth_password,
        )
        self.manager = web.QueueManager(self.config)
        self.manager.start()
        self.addCleanup(self.manager.stop)
        self.server = web.WebServer(("127.0.0.1", 0), web.VoeDLRequestHandler, self.manager)
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self.thread.start()
        self.addCleanup(self._stop_server)
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, method, path, payload=None, headers=None):
        data = None
        request_headers = dict(headers or {})
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        request = urllib.request.Request(
            self.base + path, data=data, method=method, headers=request_headers
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read(), dict(response.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers)

    def json_request(self, method, path, payload=None, headers=None):
        status, body, response_headers = self.request(method, path, payload, headers)
        return status, json.loads(body.decode("utf-8")), response_headers

    def add_jobs(self, urls, name=None):
        payload = {"urls": urls}
        if name is not None:
            payload["name"] = name
        status, data, _ = self.json_request("POST", "/api/jobs", payload)
        self.assertEqual(status, 201, data)
        return data["jobs"]

    def get_jobs(self):
        status, data, _ = self.json_request("GET", "/api/jobs")
        self.assertEqual(status, 200)
        return data["jobs"]

    def get_job(self, job_id):
        for job in self.get_jobs():
            if job["id"] == job_id:
                return job
        return None

    def wait_status(self, job_id, status):
        return wait_for(lambda: (self.get_job(job_id) or {}).get("status") == status and self.get_job(job_id))


class ApiTests(WebApiTestCase):
    def test_index_and_health(self):
        status, body, headers = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertIn(b"voe-dl", body)
        status, data, _ = self.json_request("GET", "/api/health")
        self.assertEqual((status, data), (200, {"ok": True}))
        status, data, _ = self.json_request("GET", "/api/missing")
        self.assertEqual(status, 404)

    def test_download_runs_and_reports_progress(self):
        def fake_download(url, args, stop_event):
            self.assertFalse(web.downloader.PIPED)
            print("[*] Resolving %s" % url)
            args.progress_callback({
                "status": "downloading",
                "downloaded_bytes": 512,
                "total_bytes": 1024,
                "speed": 256,
                "eta": 2,
                "filename": os.path.join(args.output_dir, "My Video.mp4.part"),
            })
            print("[*] Finished writing file")
            args.progress_callback({
                "status": "finished",
                "downloaded_bytes": 1024,
                "total_bytes": 1024,
                "filename": os.path.join(args.output_dir, "My Video.mp4"),
            })
            return True

        with patch.object(web.downloader, "download", side_effect=fake_download) as download_mock:
            jobs = self.add_jobs("https://voe.sx/abcdefghijkl", name="My Video")
            self.assertEqual(len(jobs), 1)
            self.assertEqual(jobs[0]["name"], "My Video")
            job = self.wait_status(jobs[0]["id"], "done")
            self.assertEqual(download_mock.call_count, 1)
            call_args = download_mock.call_args.args
            self.assertEqual(call_args[0], "https://voe.sx/abcdefghijkl")
            self.assertEqual(call_args[1].name, "My Video")
            self.assertEqual(call_args[1].output_dir, self.config.output_dir)
            self.assertEqual(call_args[1].temp_dir, os.path.join(self.config.data_dir, "tmp"))
            self.assertEqual(job["filename"], "My Video.mp4")
            self.assertEqual(job["progress"]["percent"], 100.0)
            self.assertIsNone(job["error"])

            status, log_data, _ = self.json_request("GET", "/api/jobs/%d/log" % job["id"])
            self.assertEqual(status, 200)
            self.assertIn("Resolving https://voe.sx/abcdefghijkl", log_data["log"])
            self.assertIn("Finished writing file", log_data["log"])

        with open(os.path.join(self.config.data_dir, "queue.json"), "r", encoding="utf-8") as handle:
            stored = json.load(handle)
        self.assertEqual(stored["jobs"][0]["status"], "done")

    def test_real_downloader_runs_through_queue(self):
        with tempfile.TemporaryDirectory() as media_dir:
            with open(os.path.join(media_dir, "movie.mp4"), "wb") as handle:
                handle.write(b"x" * 200000)
            file_server = http.server.ThreadingHTTPServer(
                ("127.0.0.1", 0), functools.partial(QuietHandler, directory=media_dir)
            )
            file_thread = threading.Thread(
                target=file_server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
            )
            file_thread.start()

            def stop_file_server():
                file_server.shutdown()
                file_thread.join(5)
                file_server.server_close()

            self.addCleanup(stop_file_server)
            base = "http://127.0.0.1:%d" % file_server.server_address[1]
            with open(os.path.join(media_dir, "page.html"), "w", encoding="utf-8") as handle:
                handle.write(player_page({"direct_access_url": base + "/movie.mp4"}))

            with patch.object(web.downloader.random, "uniform", return_value=0.0):
                job = self.add_jobs(base + "/page.html", name="movie_download")[0]
                job = self.wait_status(job["id"], "done")

            self.assertEqual(job["filename"], "movie_download.mp4")
            self.assertEqual(job["progress"]["percent"], 100.0)
            self.assertIsNone(job["error"])
            self.assertEqual(os.listdir(self.config.output_dir), ["movie_download.mp4"])
            self.assertEqual(os.listdir(self.config.temp_dir), [])
            status, log_data, _ = self.json_request("GET", "/api/jobs/%d/log" % job["id"])
            self.assertEqual(status, 200)
            self.assertIn("Downloading MP4 stream", log_data["log"])

    def test_batch_numbering_uses_title_line(self):
        with patch.object(web.downloader, "download", return_value=True):
            jobs = self.add_jobs(
                "#: My Show\nhttps://voe.sx/aaaaaaaaaaaa\nhttps://voe.sx/bbbbbbbbbbbb?S02E05\n"
            )
            self.assertEqual(
                [job["name"] for job in jobs], ["My Show_S01E01", "My Show_S02E05"]
            )

    def test_batch_numbering_uses_name_field(self):
        with patch.object(web.downloader, "download", return_value=True):
            jobs = self.add_jobs("https://voe.sx/aaaaaaaaaaaa\nhttps://voe.sx/bbbbbbbbbbbb", name="Series")
            self.assertEqual([job["name"] for job in jobs], ["Series_S01E01", "Series_S01E02"])

    def test_custom_name_is_sanitized(self):
        with patch.object(web.downloader, "download", return_value=True):
            jobs = self.add_jobs("https://voe.sx/abcdefghijkl", name="My/Bad:Name.mp4")
            self.assertEqual(jobs[0]["name"], "My_Bad_Name")

    def test_invalid_urls_are_rejected(self):
        status, data, _ = self.json_request("POST", "/api/jobs", {"urls": ""})
        self.assertEqual(status, 400)
        self.assertIn("error", data)

        status, data, _ = self.json_request("POST", "/api/jobs", {"urls": "ftp://voe.sx/x\nnot a url"})
        self.assertEqual(status, 400)
        self.assertIn("Invalid URL", data["error"])
        self.assertEqual(self.get_jobs(), [])

        status, data, _ = self.json_request(
            "POST", "/api/jobs", {"urls": "https://voe.sx/abcdefghijkl"},
            headers={"Content-Type": "text/plain"},
        )
        self.assertEqual(status, 400)
        self.assertEqual(self.get_jobs(), [])

    def test_failed_job_exposes_error_and_can_be_removed(self):
        def failing_download(url, args, stop_event):
            print("[!] Could not find sources in the page. The site structure might have changed.")
            return False

        with patch.object(web.downloader, "download", side_effect=failing_download):
            job = self.add_jobs("https://voe.sx/abcdefghijkl")[0]
            job = self.wait_status(job["id"], "failed")
            self.assertIn("Could not find sources", job["error"])

        status, data, _ = self.json_request("DELETE", "/api/jobs/%d" % job["id"])
        self.assertEqual(status, 200)
        self.assertEqual(data["removed"], job["id"])
        self.assertEqual(self.get_jobs(), [])

        status, data, _ = self.json_request("DELETE", "/api/jobs/%d" % job["id"])
        self.assertEqual(status, 404)

    def test_finished_job_conflicts_and_clear(self):
        with patch.object(web.downloader, "download", return_value=True):
            job = self.add_jobs("https://voe.sx/abcdefghijkl")[0]
            self.wait_status(job["id"], "done")

        status, data, _ = self.json_request("POST", "/api/jobs/%d/cancel" % job["id"])
        self.assertEqual(status, 409)
        status, data, _ = self.json_request("POST", "/api/jobs/%d/retry" % job["id"])
        self.assertEqual(status, 409)
        status, data, _ = self.json_request("POST", "/api/jobs/999/cancel")
        self.assertEqual(status, 404)
        status, data, _ = self.json_request("GET", "/api/jobs/999/log")
        self.assertEqual(status, 404)

        status, data, _ = self.json_request("POST", "/api/jobs/clear", {})
        self.assertEqual(status, 200)
        self.assertEqual(data["removed"], 1)
        self.assertEqual(self.get_jobs(), [])

    def test_cancel_downloading_job_then_retry(self):
        state = {"block": True}

        def fake_download(url, args, stop_event):
            if not state["block"]:
                return True
            while not stop_event.is_set():
                time.sleep(0.01)
            return False

        with patch.object(web.downloader, "download", side_effect=fake_download):
            job = self.add_jobs("https://voe.sx/abcdefghijkl")[0]
            self.wait_status(job["id"], "downloading")

            status, data, _ = self.json_request("DELETE", "/api/jobs/%d" % job["id"])
            self.assertEqual(status, 409)

            status, data, _ = self.json_request("POST", "/api/jobs/%d/cancel" % job["id"])
            self.assertEqual(status, 200)
            job = self.wait_status(job["id"], "canceled")

            state["block"] = False
            status, data, _ = self.json_request("POST", "/api/jobs/%d/retry" % job["id"])
            self.assertEqual(status, 200)
            self.assertEqual(data["job"]["status"], "queued")
            job = self.wait_status(job["id"], "done")

    def test_removing_queued_job(self):
        # Never started, so jobs stay queued.
        self.manager.stop()
        self.manager2 = web.QueueManager(self.config)
        self.addCleanup(self.manager2.stop)
        self.server.manager = self.manager2
        job = self.add_jobs("https://voe.sx/abcdefghijkl")[0]
        self.assertEqual(job["status"], "queued")
        status, data, _ = self.json_request("DELETE", "/api/jobs/%d" % job["id"])
        self.assertEqual(status, 200)
        self.assertEqual(self.get_jobs(), [])
        self.manager2.stop()

    def test_queue_reloads_and_requeues_interrupted_jobs(self):
        queue_path = os.path.join(self.config.data_dir, "queue.json")
        with open(queue_path, "w", encoding="utf-8") as handle:
            json.dump({
                "version": 1,
                "jobs": [
                    {"id": 3, "url": "https://voe.sx/interrupted", "name": None, "status": "downloading",
                     "created_at": "2026-01-01T00:00:00Z", "started_at": "2026-01-01T00:00:01Z"},
                    {"id": 4, "url": "https://voe.sx/finished", "name": "Done", "status": "done",
                     "filename": "Done.mp4", "created_at": "2026-01-01T00:00:00Z"},
                ],
            }, handle)
        manager = web.QueueManager(self.config)
        jobs = manager.list_jobs()["jobs"]
        self.assertEqual([job["id"] for job in jobs], [3, 4])
        self.assertEqual(jobs[0]["status"], "queued")
        self.assertIsNone(jobs[0]["started_at"])
        self.assertEqual(jobs[1]["status"], "done")
        created = manager.add_jobs("https://voe.sx/new")
        self.assertEqual(created[0]["id"], 5)
        self.assertEqual(manager.list_jobs()["stats"]["queued"], 2)


class AuthTests(WebApiTestCase):
    auth_user = "admin"
    auth_password = "s3cret"

    def auth_header(self, user, password):
        token = base64.b64encode(("%s:%s" % (user, password)).encode("utf-8")).decode("ascii")
        return {"Authorization": "Basic " + token}

    def test_health_does_not_require_auth(self):
        status, data, _ = self.json_request("GET", "/api/health")
        self.assertEqual((status, data), (200, {"ok": True}))

    def test_api_requires_basic_auth(self):
        status, body, headers = self.request("GET", "/api/jobs")
        self.assertEqual(status, 401)
        self.assertIn("Basic", headers.get("WWW-Authenticate", ""))

        status, body, _ = self.request("GET", "/", headers=self.auth_header("admin", "wrong"))
        self.assertEqual(status, 401)

        status, data, _ = self.json_request("GET", "/api/jobs", headers=self.auth_header("admin", "s3cret"))
        self.assertEqual(status, 200)
        self.assertEqual(data["jobs"], [])

        status, body, _ = self.request("GET", "/", headers=self.auth_header("admin", "s3cret"))
        self.assertEqual(status, 200)
        self.assertIn(b"voe-dl", body)


class ParallelTests(WebApiTestCase):
    max_concurrent = 2

    def test_two_jobs_download_in_parallel(self):
        release = threading.Event()

        def fake_download(url, args, stop_event):
            release.wait(5)
            return True

        with patch.object(web.downloader, "download", side_effect=fake_download):
            jobs = self.add_jobs("https://voe.sx/aaaaaaaaaaaa\nhttps://voe.sx/bbbbbbbbbbbb")
            wait_for(lambda: [job["status"] for job in self.get_jobs()] == ["downloading", "downloading"])
            release.set()
            wait_for(lambda: [job["status"] for job in self.get_jobs()] == ["done", "done"])


if __name__ == "__main__":
    unittest.main()
