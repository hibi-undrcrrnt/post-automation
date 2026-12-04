import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from poster.credentials import (
    instagram_refresh_due,
    parse_credentials,
    refresh_instagram_if_due,
)
from poster.errors import PostError

NOW = datetime(2026, 12, 4, 14, 0, 0, tzinfo=timezone.utc)
X = {
    "consumer_key": "a",
    "consumer_secret": "b",
    "access_token": "c",
    "access_token_secret": "d",
}


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def credentials(refreshed_at=None, token="old"):
    instagram = {"access_token": token}
    if refreshed_at is not None:
        instagram["refreshed_at"] = refreshed_at
    return {"x": dict(X), "instagram": instagram}


class CredentialsTest(unittest.TestCase):
    def test_parse_requires_all_x_fields(self):
        self.assertEqual(parse_credentials('{"x": %s}' % str(X).replace("'", '"'))["x"], X)
        with self.assertRaisesRegex(PostError, "access_token_secret"):
            parse_credentials('{"x": {"consumer_key": "a", "consumer_secret": "b", "access_token": "c"}}')
        with self.assertRaises(PostError):
            parse_credentials("not json")

    def test_refresh_is_due_after_seven_days_or_when_never_recorded(self):
        recent = (NOW - timedelta(days=6)).isoformat()
        old = (NOW - timedelta(days=7, minutes=1)).isoformat()
        self.assertFalse(instagram_refresh_due(credentials(recent), NOW))
        self.assertTrue(instagram_refresh_due(credentials(old), NOW))
        self.assertTrue(instagram_refresh_due(credentials(), NOW))
        self.assertTrue(instagram_refresh_due(credentials("こわれた値"), NOW))
        self.assertFalse(instagram_refresh_due({"x": X}, NOW))

    def test_refresh_saves_the_new_token_and_keeps_x_untouched(self):
        saved = []
        session = FakeSession(FakeResponse(200, {"access_token": "new", "expires_in": 5184000}))
        result = refresh_instagram_if_due(credentials(), session, saved.append, NOW)

        self.assertEqual(result["instagram"]["access_token"], "new")
        self.assertEqual(result["instagram"]["refreshed_at"], NOW.isoformat())
        self.assertEqual(result["x"], X)
        self.assertEqual(saved, [result])
        _, url, kwargs = session.calls[0]
        self.assertEqual(url, "https://graph.instagram.com/refresh_access_token")
        self.assertEqual(
            kwargs["params"],
            {"grant_type": "ig_refresh_token", "access_token": "old"},
        )

    def test_not_due_means_no_request(self):
        session = FakeSession(FakeResponse(200, {"access_token": "new"}))
        original = credentials(NOW.isoformat())
        self.assertIs(
            refresh_instagram_if_due(original, session, lambda c: None, NOW), original
        )
        self.assertEqual(session.calls, [])

    def test_failed_refresh_or_failed_save_keeps_the_current_token(self):
        logs = []
        original = credentials()
        expired = FakeSession(
            FakeResponse(400, {"error": {"message": "Session has expired"}})
        )
        self.assertIs(
            refresh_instagram_if_due(original, expired, lambda c: None, NOW, logs.append),
            original,
        )
        self.assertIn("Session has expired", logs[0])

        def broken_save(_credentials):
            raise RuntimeError("permission denied")

        ok = FakeSession(FakeResponse(200, {"access_token": "new"}))
        self.assertIs(
            refresh_instagram_if_due(original, ok, broken_save, NOW, logs.append),
            original,
        )
        self.assertIs(
            refresh_instagram_if_due(
                original, FakeSession(ConnectionError("reset")), lambda c: None, NOW
            ),
            original,
        )


if __name__ == "__main__":
    unittest.main()
