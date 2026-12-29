"""YouTube への動画のアップロード・処理待ち・公開。

準備の段階では「非公開」で上げておき、予約時刻に「公開」へ切り替える。
途中で失敗しても、動画は非公開のまま残るだけで、人の目には触れない。

`session` は requests 互換のセッションを渡す。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

from .errors import AmbiguousPostError, PostError

TOKEN_URL = "https://oauth2.googleapis.com/token"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"
CREDENTIAL_FIELDS = ("client_id", "client_secret", "refresh_token")

CATEGORY_MUSIC = "10"
MAX_TITLE_LENGTH = 100
MAX_DESCRIPTION_BYTES = 5000
# 途中まで送った位置から再開できるよう、分けて送る（256KiB の倍数であること）。
CHUNK_BYTES = 16 * 1024 * 1024
MAX_UPLOAD_FAILURES = 5
PROCESSING_POLL_SECONDS = 10
REQUEST_TIMEOUT_SECONDS = 120
# アクセストークンは1時間で切れる。余裕をもって取り直す。
TOKEN_REUSE_SECONDS = 45 * 60


class YouTubeRequestError(PostError):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = status_code in (408, 425, 429) or status_code >= 500


def title_from_text(text: str) -> str:
    """youtube_title が空のときの題名。本文の1行目の、ハッシュタグより前。"""
    lines = str(text or "").strip().splitlines()
    return lines[0].split("#", 1)[0].strip() if lines else ""


def check_title(title: str) -> str:
    title = " ".join(str(title or "").split())
    if not title:
        raise PostError(
            "YouTubeの題名がありません。youtube_title列に書いてください。"
        )
    if len(title) > MAX_TITLE_LENGTH:
        raise PostError(
            f"YouTubeの題名は{MAX_TITLE_LENGTH}文字までです（{len(title)}文字）。"
        )
    if "<" in title or ">" in title:
        raise PostError("YouTubeの題名に < と > は使えません。")
    return title


def check_description(text: str) -> str:
    text = str(text or "").strip()
    if len(text.encode("utf-8")) > MAX_DESCRIPTION_BYTES:
        raise PostError("YouTubeの説明文が長すぎます（5000バイトまで）。")
    if "<" in text or ">" in text:
        raise PostError("YouTubeの説明文に < と > は使えません。")
    return text


def _status_body(privacy: str) -> dict[str, Any]:
    # 更新のときに書かなかった項目は既定値へ戻るので、毎回すべて書く。
    return {
        "privacyStatus": privacy,
        "selfDeclaredMadeForKids": False,
        "embeddable": True,
        "license": "youtube",
    }


class YouTubeClient:
    def __init__(
        self,
        session: Any,
        settings: dict[str, Any],
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        missing = [name for name in CREDENTIAL_FIELDS if not settings.get(name)]
        if missing:
            raise PostError(
                "YouTubeの鍵が設定されていません: " + ", ".join(missing)
            )
        self.session = session
        self.settings = settings
        self.sleep = sleep
        self.monotonic = monotonic
        self._token = ""
        self._token_at = 0.0

    # ---------- 通信 ----------

    def _access_token(self) -> str:
        if self._token and self.monotonic() - self._token_at < TOKEN_REUSE_SECONDS:
            return self._token
        response = self.session.request(
            "POST",
            TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                **{name: self.settings[name] for name in CREDENTIAL_FIELDS},
            },
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        result = _json(response)
        token = result.get("access_token")
        if response.status_code != 200 or not token:
            reason = str(result.get("error") or "")
            hint = (
                " 許可が切れています。tools/youtube_auth.py で許可し直してください。"
                if reason == "invalid_grant"
                else ""
            )
            raise PostError(
                f"YouTubeの鍵を使えません ({response.status_code}): {reason}{hint}"
            )
        self._token = str(token)
        self._token_at = self.monotonic()
        return self._token

    def _request(self, method: str, url: str, **kwargs: Any) -> Any:
        headers = dict(kwargs.pop("headers", {}))
        headers["Authorization"] = f"Bearer {self._access_token()}"
        return self.session.request(
            method, url, headers=headers, timeout=REQUEST_TIMEOUT_SECONDS, **kwargs
        )

    # ---------- アップロード ----------

    def upload_private(self, media: Any, title: str, description: str) -> str:
        """非公開で上げて、動画のIDを返す。"""
        path = Path(media.path)
        size = path.stat().st_size
        response = self._request(
            "POST",
            UPLOAD_URL,
            params={"uploadType": "resumable", "part": "snippet,status"},
            headers={
                "X-Upload-Content-Length": str(size),
                "X-Upload-Content-Type": media.mime_type or "video/*",
            },
            json={
                "snippet": {
                    "title": title,
                    "description": description,
                    "categoryId": CATEGORY_MUSIC,
                },
                "status": _status_body("private"),
            },
        )
        upload_url = response.headers.get("Location")
        if response.status_code != 200 or not upload_url:
            raise _error(response, "YouTubeへのアップロードを始められません")
        return self._send_file(path, size, upload_url)

    def _send_file(self, path: Path, size: int, upload_url: str) -> str:
        offset = 0
        failures = 0
        ask_offset = False
        with path.open("rb") as source:
            while True:
                try:
                    if ask_offset:
                        response = self._request(
                            "PUT",
                            upload_url,
                            headers={"Content-Range": f"bytes */{size}"},
                        )
                    else:
                        source.seek(offset)
                        chunk = source.read(CHUNK_BYTES)
                        end = offset + len(chunk) - 1
                        response = self._request(
                            "PUT",
                            upload_url,
                            headers={"Content-Range": f"bytes {offset}-{end}/{size}"},
                            data=chunk,
                        )
                    if response.status_code in (200, 201):
                        video_id = _json(response).get("id")
                        if not video_id:
                            raise PostError("YouTubeの動画IDを取得できませんでした。")
                        return str(video_id)
                    if response.status_code == 308:
                        sent = _sent_bytes(response)
                        if sent > offset:
                            failures = 0
                        elif not ask_offset:
                            failures += 1
                        offset = sent
                        ask_offset = False
                        problem: Exception = PostError(
                            "YouTubeへのアップロードが進みません。"
                        )
                    else:
                        error = _error(response, "YouTubeへのアップロードに失敗しました")
                        if not error.retryable:
                            raise error
                        problem = error
                        failures += 1
                        ask_offset = True
                except PostError:
                    raise
                except Exception as error:  # 通信の途切れ。続きの位置を聞いて再開する
                    problem = PostError(
                        f"YouTubeへのアップロードの通信が途切れました: {error}"
                    )
                    failures += 1
                    ask_offset = True
                if failures >= MAX_UPLOAD_FAILURES:
                    raise problem
                if failures:
                    self.sleep(2**failures)

    # ---------- 処理待ちと公開 ----------

    def _status(self, video_id: str) -> dict[str, Any]:
        response = self._request(
            "GET", VIDEOS_URL, params={"part": "status", "id": video_id}
        )
        if response.status_code != 200:
            raise _error(response, "YouTubeの動画の状態を取得できません")
        items = _json(response).get("items") or []
        return dict(items[0].get("status") or {}) if items else {}

    def wait_processed(self, video_id: str, timeout_seconds: float) -> bool:
        """YouTube側の処理を待つ。時間内に終わらなければ False（公開はできる）。"""
        deadline = self.monotonic() + timeout_seconds
        while True:
            try:
                status = self._status(video_id)
            except Exception:
                status = {}  # 状態が読めないだけなら、待ってから聞き直す
            upload_status = str(status.get("uploadStatus") or "")
            if upload_status == "processed":
                return True
            if upload_status in ("failed", "rejected", "deleted"):
                reason = (
                    status.get("failureReason") or status.get("rejectionReason") or ""
                )
                raise PostError(
                    "YouTubeが動画を受け付けませんでした: "
                    f"{upload_status} {reason} (videoId={video_id})"
                )
            if self.monotonic() + PROCESSING_POLL_SECONDS > deadline:
                return False
            self.sleep(PROCESSING_POLL_SECONDS)

    def publish(self, video_id: str) -> str:
        """公開に切り替える。ここだけは自動でやり直さない。"""
        # 鍵の取り直しに失敗しても、まだ公開の呼び出しはしていない。
        self._access_token()
        try:
            response = self._request(
                "PUT",
                VIDEOS_URL,
                params={"part": "status"},
                json={"id": video_id, "status": _status_body("public")},
            )
            if response.status_code != 200:
                raise _error(response, f"YouTubeで公開できません (videoId={video_id})")
            privacy = str((_json(response).get("status") or {}).get("privacyStatus"))
        except YouTubeRequestError as error:
            if not error.retryable:
                raise
            return self._confirm_public(video_id, error)
        except Exception as error:
            return self._confirm_public(video_id, error)
        if privacy != "public":
            raise PostError(
                f"YouTubeが動画を公開にしませんでした（{privacy}、videoId={video_id}）。"
            )
        return video_id

    def _confirm_public(self, video_id: str, cause: Exception) -> str:
        try:
            if self._status(video_id).get("privacyStatus") == "public":
                return video_id
        except Exception:
            pass
        raise AmbiguousPostError(
            f"YouTubeの公開の結果を確認できません (videoId={video_id}): {cause}"
        ) from cause


def _json(response: Any) -> dict[str, Any]:
    try:
        result = response.json()
    except Exception:
        return {}
    return result if isinstance(result, dict) else {}


def _sent_bytes(response: Any) -> int:
    """308 の Range（bytes=0-N）から、届いたバイト数を返す。"""
    value = str(response.headers.get("Range") or "")
    return int(value.rsplit("-", 1)[1]) + 1 if "-" in value else 0


def _error(response: Any, message: str) -> YouTubeRequestError:
    error = _json(response).get("error")
    if isinstance(error, dict):
        reasons = [
            str(item.get("reason"))
            for item in error.get("errors") or []
            if item.get("reason")
        ]
        detail = " ".join([str(error.get("message") or ""), *reasons]).strip()
    else:
        detail = str(getattr(response, "text", "") or "")[:500]
    return YouTubeRequestError(
        f"{message} ({response.status_code}): {detail}", response.status_code
    )
