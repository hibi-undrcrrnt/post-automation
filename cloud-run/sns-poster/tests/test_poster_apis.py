import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from poster.errors import AmbiguousPostError, PostError
from poster.instagram_api import InstagramClient
from poster.x_api import POST_URL, UPLOAD_URL, XClient


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=None):
        self.status_code = status_code
        self._payload = payload
        if text is not None:
            self.text = text
        elif payload is None:
            self.text = ""
        else:
            import json

            self.text = json.dumps(payload)

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    """応答を順に返し、呼び出しを記録する。例外を積めば通信断を再現する。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def no_sleep(_seconds):
    return None


def command_of(call):
    _, _, kwargs = call
    return (kwargs.get("data") or kwargs.get("params") or {}).get("command")


class XClientTest(unittest.TestCase):
    def make_video(self, size):
        handle = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
        handle.write(b"x" * size)
        handle.close()
        self.addCleanup(Path(handle.name).unlink)
        return SimpleNamespace(path=Path(handle.name), mime_type="video/mp4")

    def test_video_upload_sends_chunks_in_order_and_waits_for_processing(self):
        session = FakeSession(
            [
                FakeResponse(202, {"media_id_string": "77"}),
                FakeResponse(204),
                FakeResponse(204),
                FakeResponse(204),
                FakeResponse(
                    200,
                    {"processing_info": {"state": "pending", "check_after_secs": 1}},
                ),
                FakeResponse(200, {"processing_info": {"state": "in_progress"}}),
                FakeResponse(200, {"processing_info": {"state": "succeeded"}}),
            ]
        )
        client = XClient(session, sleep=no_sleep, chunk_bytes=4)
        media_id = client.upload_video(self.make_video(10))

        self.assertEqual(media_id, "77")
        self.assertEqual(
            [command_of(call) for call in session.calls],
            ["INIT", "APPEND", "APPEND", "APPEND", "FINALIZE", "STATUS", "STATUS"],
        )
        self.assertEqual(session.calls[0][2]["data"]["total_bytes"], "10")
        segments = [
            (call[2]["data"]["segment_index"], len(call[2]["files"]["media"][1]))
            for call in session.calls[1:4]
        ]
        self.assertEqual(segments, [("0", 4), ("1", 4), ("2", 2)])
        self.assertTrue(all(call[1] == UPLOAD_URL for call in session.calls))

    def test_upload_retries_temporary_failures_but_not_permanent_ones(self):
        session = FakeSession(
            [
                FakeResponse(202, {"media_id_string": "77"}),
                FakeResponse(503, text="busy"),
                ConnectionError("reset"),
                FakeResponse(204),
                FakeResponse(200, {}),
            ]
        )
        client = XClient(session, sleep=no_sleep, chunk_bytes=100)
        self.assertEqual(client.upload_video(self.make_video(10)), "77")

        session = FakeSession([FakeResponse(400, text="bad media")])
        client = XClient(session, sleep=no_sleep)
        with self.assertRaisesRegex(PostError, "400"):
            client.upload_video(self.make_video(10))
        self.assertEqual(len(session.calls), 1)

    def test_failed_video_processing_is_an_error(self):
        session = FakeSession(
            [
                FakeResponse(202, {"media_id_string": "77"}),
                FakeResponse(204),
                FakeResponse(
                    200,
                    {
                        "processing_info": {
                            "state": "failed",
                            "error": {"name": "InvalidMedia"},
                        }
                    },
                ),
            ]
        )
        client = XClient(session, sleep=no_sleep, chunk_bytes=100)
        with self.assertRaisesRegex(PostError, "InvalidMedia"):
            client.upload_video(self.make_video(10))

    def test_create_post_returns_id_and_omits_empty_text(self):
        session = FakeSession([FakeResponse(201, {"data": {"id": "1999"}})])
        client = XClient(session, sleep=no_sleep)
        self.assertEqual(client.create_post("", ["77"]), "1999")
        method, url, kwargs = session.calls[0]
        self.assertEqual((method, url), ("POST", POST_URL))
        self.assertEqual(kwargs["json"], {"media": {"media_ids": ["77"]}})

    def test_create_post_is_never_retried_and_separates_clear_from_unclear(self):
        # エラー応答を受け取れた: 投稿されていない
        session = FakeSession([FakeResponse(403, text="duplicate")])
        with self.assertRaises(PostError):
            XClient(session, sleep=no_sleep).create_post("a", [])
        self.assertEqual(len(session.calls), 1)

        # 通信が途切れた: 投稿されたか分からない
        session = FakeSession([TimeoutError("timed out")])
        with self.assertRaises(AmbiguousPostError):
            XClient(session, sleep=no_sleep).create_post("a", [])
        self.assertEqual(len(session.calls), 1)

        # 成功応答だがIDが読めない: 投稿されたか分からない
        session = FakeSession([FakeResponse(201, {"unexpected": True})])
        with self.assertRaises(AmbiguousPostError):
            XClient(session, sleep=no_sleep).create_post("a", [])


class InstagramClientTest(unittest.TestCase):
    def make(self, responses):
        session = FakeSession(responses)
        return InstagramClient(session, "token", "v23.0", sleep=no_sleep), session

    def test_requires_token(self):
        with self.assertRaises(PostError):
            InstagramClient(FakeSession([]), "")

    def test_container_parameters_per_product(self):
        client, session = self.make(
            [FakeResponse(200, {"id": "1"}) for _ in range(4)]
        )
        client.create_container(
            product="REELS", kind="video", url="https://v", caption="本文"
        )
        client.create_container(product="STORIES", kind="video", url="https://v")
        client.create_container(product="STORIES", kind="image", url="https://i")
        client.create_container(
            product="FEED", kind="image", url="https://i", caption="本文"
        )
        sent = [call[2]["data"] for call in session.calls]
        self.assertEqual(
            sent[0],
            {
                "video_url": "https://v",
                "media_type": "REELS",
                "share_to_feed": "true",
                "caption": "本文",
            },
        )
        self.assertEqual(sent[1], {"video_url": "https://v", "media_type": "STORIES"})
        self.assertEqual(sent[2], {"image_url": "https://i", "media_type": "STORIES"})
        self.assertEqual(sent[3], {"image_url": "https://i", "caption": "本文"})
        self.assertEqual(
            session.calls[0][1], "https://graph.instagram.com/v23.0/me/media"
        )
        self.assertEqual(
            session.calls[0][2]["headers"], {"Authorization": "Bearer token"}
        )

    def test_carousel_parameters(self):
        client, session = self.make(
            [FakeResponse(200, {"id": "1"}), FakeResponse(200, {"id": "9"})]
        )
        self.assertEqual(client.create_carousel_item("https://i"), "1")
        self.assertEqual(client.create_carousel(["1", "2"], caption="本文"), "9")
        sent = [call[2]["data"] for call in session.calls]
        self.assertEqual(
            sent[0], {"image_url": "https://i", "is_carousel_item": "true"}
        )
        self.assertEqual(
            sent[1],
            {"media_type": "CAROUSEL", "children": "1,2", "caption": "本文"},
        )

    def test_wait_container_polls_until_finished_or_fails(self):
        client, session = self.make(
            [
                FakeResponse(200, {"status_code": "IN_PROGRESS"}),
                FakeResponse(200, {"status_code": "FINISHED"}),
            ]
        )
        client.wait_container("c1")
        self.assertEqual(len(session.calls), 2)

        client, _ = self.make(
            [FakeResponse(200, {"status_code": "ERROR", "status": "bad codec"})]
        )
        with self.assertRaisesRegex(PostError, "bad codec"):
            client.wait_container("c1")

    def test_publish_separates_clear_from_unclear(self):
        client, _ = self.make([FakeResponse(200, {"id": "m1"})])
        self.assertEqual(client.publish("c1"), "m1")

        client, _ = self.make(
            [FakeResponse(400, {"error": {"message": "invalid", "code": 100}})]
        )
        with self.assertRaisesRegex(PostError, "invalid"):
            client.publish("c1")

        for response in (
            FakeResponse(500, {"error": {"message": "oops"}}),
            FakeResponse(200, {}),
            FakeResponse(200, text="<html>"),
            ConnectionError("reset"),
        ):
            client, session = self.make([response])
            with self.assertRaises(AmbiguousPostError):
                client.publish("c1")
            self.assertEqual(len(session.calls), 1)

    def test_permalink_failure_does_not_raise(self):
        client, _ = self.make([FakeResponse(400, {"error": {"message": "x"}})])
        self.assertEqual(client.permalink("m1"), "")
        client, _ = self.make([FakeResponse(200, {"permalink": "https://p"})])
        self.assertEqual(client.permalink("m1"), "https://p")


if __name__ == "__main__":
    unittest.main()
