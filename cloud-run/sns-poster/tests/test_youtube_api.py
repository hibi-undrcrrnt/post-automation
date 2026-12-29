import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from poster import youtube_api
from poster.errors import AmbiguousPostError, PostError
from poster.youtube_api import (
    TOKEN_URL,
    UPLOAD_URL,
    VIDEOS_URL,
    YouTubeClient,
    check_title,
    title_from_text,
)

SETTINGS = {"client_id": "cid", "client_secret": "cs", "refresh_token": "rt"}


class Response:
    def __init__(self, status_code=200, payload=None, headers=None):
        self.status_code = status_code
        self.payload = payload
        self.headers = headers or {}
        self.text = str(payload or "")

    def json(self):
        if self.payload is None:
            raise ValueError("no json")
        return self.payload


TOKEN = Response(200, {"access_token": "at"})
SESSION_OPENED = Response(200, None, {"Location": "https://upload.example/session"})


def status(**values):
    return Response(200, {"items": [{"status": values}]})


class Session:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class YouTubeTest(unittest.TestCase):
    def client(self, *responses):
        self.now = 0.0

        def sleep(seconds):
            self.now += seconds

        self.session = Session(TOKEN, *responses)
        return YouTubeClient(
            self.session, SETTINGS, sleep=sleep, monotonic=lambda: self.now
        )

    def video(self, size):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "a.mp4"
        path.write_bytes(bytes(i % 251 for i in range(size)))
        return SimpleNamespace(path=path, mime_type="video/mp4")

    def ranges(self):
        return [
            kwargs["headers"]["Content-Range"]
            for method, url, kwargs in self.session.calls
            if url == "https://upload.example/session"
        ]

    def small_chunks(self):
        original = youtube_api.CHUNK_BYTES
        youtube_api.CHUNK_BYTES = 4
        self.addCleanup(setattr, youtube_api, "CHUNK_BYTES", original)

    def test_uploads_as_private_in_chunks(self):
        self.small_chunks()
        client = self.client(
            SESSION_OPENED,
            Response(308, None, {"Range": "bytes=0-3"}),
            Response(308, None, {"Range": "bytes=0-7"}),
            Response(200, {"id": "vid"}),
        )
        self.assertEqual(client.upload_private(self.video(10), "題名", "説明"), "vid")
        self.assertEqual(
            self.ranges(), ["bytes 0-3/10", "bytes 4-7/10", "bytes 8-9/10"]
        )
        method, url, kwargs = self.session.calls[1]
        self.assertEqual((method, url), ("POST", UPLOAD_URL))
        self.assertEqual(kwargs["json"]["status"]["privacyStatus"], "private")
        self.assertIs(kwargs["json"]["status"]["selfDeclaredMadeForKids"], False)
        self.assertEqual(kwargs["json"]["snippet"]["title"], "題名")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer at")
        # 鍵の取得は1回だけ
        self.assertEqual([c[1] for c in self.session.calls].count(TOKEN_URL), 1)

    def test_upload_resumes_from_where_the_server_got_to(self):
        self.small_chunks()
        client = self.client(
            SESSION_OPENED,
            Response(308, None, {"Range": "bytes=0-3"}),
            ConnectionError("切れた"),
            Response(308, None, {"Range": "bytes=0-5"}),
            Response(200, {"id": "vid"}),
        )
        self.assertEqual(client.upload_private(self.video(10), "t", ""), "vid")
        self.assertEqual(
            self.ranges(),
            ["bytes 0-3/10", "bytes 4-7/10", "bytes */10", "bytes 6-9/10"],
        )

    def test_upload_gives_up_after_repeated_failures(self):
        client = self.client(SESSION_OPENED, *[Response(503, {})] * 5)
        with self.assertRaisesRegex(PostError, "503"):
            client.upload_private(self.video(10), "t", "")

    def test_upload_refusal_is_reported_with_its_reason(self):
        client = self.client(
            Response(
                403,
                {"error": {"message": "だめ", "errors": [{"reason": "quotaExceeded"}]}},
            )
        )
        with self.assertRaisesRegex(PostError, "quotaExceeded"):
            client.upload_private(self.video(10), "t", "")

    def test_expired_permission_tells_how_to_fix_it(self):
        client = self.client()
        self.session.responses = [Response(400, {"error": "invalid_grant"})]
        with self.assertRaisesRegex(PostError, "youtube_auth.py"):
            client.upload_private(self.video(10), "t", "")

    def test_missing_credentials(self):
        with self.assertRaisesRegex(PostError, "refresh_token"):
            YouTubeClient(Session(), {"client_id": "a", "client_secret": "b"})

    def test_waits_until_processed_or_time_runs_out(self):
        uploaded = status(uploadStatus="uploaded")
        client = self.client(uploaded, Response(500, {}), status(uploadStatus="processed"))
        self.assertTrue(client.wait_processed("vid", 60))

        client = self.client(*[uploaded] * 7)
        self.assertFalse(client.wait_processed("vid", 60))

    def test_rejected_video_is_an_error(self):
        client = self.client(
            status(uploadStatus="rejected", rejectionReason="duplicate")
        )
        with self.assertRaisesRegex(PostError, "duplicate"):
            client.wait_processed("vid", 60)

    def test_publish_switches_to_public(self):
        client = self.client(Response(200, {"status": {"privacyStatus": "public"}}))
        self.assertEqual(client.publish("vid"), "vid")
        method, url, kwargs = self.session.calls[1]
        self.assertEqual((method, url), ("PUT", VIDEOS_URL))
        self.assertEqual(kwargs["json"]["status"]["privacyStatus"], "public")

    def test_publish_that_stays_private_is_an_error(self):
        client = self.client(Response(200, {"status": {"privacyStatus": "private"}}))
        with self.assertRaisesRegex(PostError, "private"):
            client.publish("vid")

    def test_lost_publish_response_is_checked_but_not_repeated(self):
        client = self.client(ConnectionError("切れた"), status(privacyStatus="public"))
        self.assertEqual(client.publish("vid"), "vid")

        client = self.client(Response(503, {}), status(privacyStatus="private"))
        with self.assertRaises(AmbiguousPostError):
            client.publish("vid")
        self.assertEqual([c[0] for c in self.session.calls], ["POST", "PUT", "GET"])

        client = self.client(Response(403, {"error": {"message": "forbidden"}}))
        with self.assertRaisesRegex(PostError, "forbidden"):
            client.publish("vid")

    def test_title(self):
        self.assertEqual(
            title_from_text('(hibi) "omega" #guitarcore #dtm\n2行目'),
            '(hibi) "omega"',
        )
        self.assertEqual(title_from_text(""), "")
        for bad in ("", "あ" * 101, "a<b"):
            with self.assertRaises(PostError):
                check_title(bad)


if __name__ == "__main__":
    unittest.main()
