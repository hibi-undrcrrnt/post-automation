"""X（旧 Twitter）への画像・動画アップロードとポスト作成。

`session` は OAuth 1.0a で署名する requests 互換のセッション
（requests_oauthlib.OAuth1Session）を渡す。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

from .errors import AmbiguousPostError, PostError

UPLOAD_URL = "https://upload.twitter.com/1.1/media/upload.json"
POST_URL = "https://api.twitter.com/2/tweets"
CHUNK_BYTES = 5 * 1024 * 1024
MAX_VIDEO_BYTES = 512 * 1024 * 1024
PROCESSING_TIMEOUT_SECONDS = 15 * 60
RETRY_DELAYS_SECONDS = (2, 5, 15)
REQUEST_TIMEOUT_SECONDS = 120


def is_retryable_status(status_code: int) -> bool:
    return status_code in (408, 425, 429) or status_code >= 500


def response_summary(response: Any) -> str:
    text = str(getattr(response, "text", "") or "")
    return text[:1000] + ("…" if len(text) > 1000 else "")


class XClient:
    def __init__(
        self,
        session: Any,
        sleep: Callable[[float], None] = time.sleep,
        chunk_bytes: int = CHUNK_BYTES,
    ) -> None:
        self.session = session
        self.sleep = sleep
        self.chunk_bytes = chunk_bytes

    # アップロード系の呼び出しは、やり直しても二重投稿にならない。
    def _upload_call(
        self,
        operation: str,
        method: str,
        ok_statuses: tuple[int, ...],
        **kwargs: Any,
    ) -> Any:
        last_error = ""
        for delay in (*RETRY_DELAYS_SECONDS, None):
            try:
                response = self.session.request(
                    method,
                    UPLOAD_URL,
                    timeout=REQUEST_TIMEOUT_SECONDS,
                    **kwargs,
                )
            except Exception as error:
                last_error = f"{operation} で通信に失敗しました: {error}"
            else:
                if response.status_code in ok_statuses:
                    return response
                last_error = (
                    f"{operation} failed ({response.status_code}): "
                    f"{response_summary(response)}"
                )
                if not is_retryable_status(response.status_code):
                    raise PostError(last_error)
            if delay is None:
                break
            self.sleep(delay)
        raise PostError(last_error)

    @staticmethod
    def _json(response: Any, operation: str) -> dict[str, Any]:
        try:
            data = response.json() if response.text else {}
        except Exception as error:
            raise PostError(
                f"{operation} がJSON以外を返しました: {response_summary(response)}"
            ) from error
        return data if isinstance(data, dict) else {}

    def upload_image(self, media: Any) -> str:
        path = Path(media.path)
        with path.open("rb") as source:
            response = self._upload_call(
                "Media upload",
                "POST",
                (200, 201),
                files={"media": (path.name, source.read(), media.mime_type)},
            )
        media_id = self._json(response, "Media upload").get("media_id_string")
        if not media_id:
            raise PostError("Media upload の応答に media_id_string がありません。")
        return str(media_id)

    def upload_video(self, media: Any) -> str:
        path = Path(media.path)
        total_bytes = path.stat().st_size
        if total_bytes <= 0 or total_bytes > MAX_VIDEO_BYTES:
            raise PostError(
                "X動画のファイルサイズが512MiBの上限を超えているか空です: "
                f"{total_bytes}"
            )
        response = self._upload_call(
            "Video INIT",
            "POST",
            (200, 201, 202),
            data={
                "command": "INIT",
                "total_bytes": str(total_bytes),
                "media_type": "video/mp4",
                "media_category": "tweet_video",
            },
        )
        media_id = self._json(response, "Video INIT").get("media_id_string")
        if not media_id:
            raise PostError("Video INIT の応答に media_id_string がありません。")
        media_id = str(media_id)

        with path.open("rb") as source:
            segment_index = 0
            while True:
                chunk = source.read(self.chunk_bytes)
                if not chunk:
                    break
                self._upload_call(
                    f"Video APPEND segment {segment_index}",
                    "POST",
                    (200, 201, 204),
                    data={
                        "command": "APPEND",
                        "media_id": media_id,
                        "segment_index": str(segment_index),
                    },
                    files={
                        "media": (
                            f"{path.name}.part-{segment_index}",
                            chunk,
                            "application/octet-stream",
                        )
                    },
                )
                segment_index += 1

        response = self._upload_call(
            "Video FINALIZE",
            "POST",
            (200, 201),
            data={"command": "FINALIZE", "media_id": media_id},
        )
        self._wait_for_processing(media_id, self._json(response, "Video FINALIZE"))
        return media_id

    def _wait_for_processing(self, media_id: str, result: dict[str, Any]) -> None:
        waited = 0.0
        while True:
            info = result.get("processing_info")
            state = str((info or {}).get("state") or "")
            if not info or state == "succeeded":
                return
            if state == "failed":
                raise PostError(
                    "Video processing failed: " + str(info.get("error") or info)
                )
            if waited >= PROCESSING_TIMEOUT_SECONDS:
                raise PostError(
                    "X側の動画処理が "
                    f"{PROCESSING_TIMEOUT_SECONDS // 60} 分以内に終わりませんでした。"
                )
            delay = max(1.0, float(info.get("check_after_secs") or 5))
            self.sleep(delay)
            waited += delay
            response = self._upload_call(
                "Video STATUS",
                "GET",
                (200,),
                params={"command": "STATUS", "media_id": media_id},
            )
            result = self._json(response, "Video STATUS")

    def create_post(self, text: str, media_ids: list[str]) -> str:
        """ポストを作る。ここだけは自動でやり直さない。"""
        payload: dict[str, Any] = {}
        if str(text or "").strip():
            payload["text"] = text
        if media_ids:
            payload["media"] = {"media_ids": list(media_ids)}
        try:
            response = self.session.request(
                "POST",
                POST_URL,
                json=payload,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except Exception as error:
            raise AmbiguousPostError(
                f"Xポスト作成の通信が途切れ、結果を確認できません: {error}"
            ) from error
        if response.status_code not in (200, 201):
            # エラー応答を受け取れたなら、ポストは作られていない。
            raise PostError(
                f"Tweet failed ({response.status_code}): "
                f"{response_summary(response)}"
            )
        try:
            post_id = response.json()["data"]["id"]
        except Exception as error:
            raise AmbiguousPostError(
                "Xポスト作成は成功応答でしたが、投稿IDを読み取れません: "
                f"{response_summary(response)}"
            ) from error
        return str(post_id)
