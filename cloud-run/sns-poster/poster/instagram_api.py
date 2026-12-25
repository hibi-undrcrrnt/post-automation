"""Instagram へのコンテナ作成・処理待ち・公開。

`session` は requests 互換のセッションを渡す。
"""

from __future__ import annotations

import time
from typing import Any, Callable

from .errors import AmbiguousPostError, PostError

GRAPH_ORIGIN = "https://graph.instagram.com"
DEFAULT_API_VERSION = "v23.0"
CONTAINER_TIMEOUT_SECONDS = 15 * 60
CONTAINER_POLL_SECONDS = 5
REQUEST_TIMEOUT_SECONDS = 120


class InstagramRequestError(PostError):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = status_code in (408, 425, 429) or status_code >= 500


class InstagramClient:
    def __init__(
        self,
        session: Any,
        access_token: str,
        api_version: str = DEFAULT_API_VERSION,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not access_token:
            raise PostError("Instagramのアクセストークンが設定されていません。")
        self.session = session
        self.access_token = access_token
        self.api_version = api_version or DEFAULT_API_VERSION
        self.sleep = sleep

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        url = f"{GRAPH_ORIGIN}/{self.api_version}/{str(path).lstrip('/')}"
        clean = {k: v for k, v in params.items() if v not in ("", None)}
        kwargs: dict[str, Any] = {
            "headers": {"Authorization": f"Bearer {self.access_token}"},
            "timeout": REQUEST_TIMEOUT_SECONDS,
        }
        if method.upper() == "GET":
            kwargs["params"] = clean
        else:
            kwargs["data"] = clean
        response = self.session.request(method.upper(), url, **kwargs)
        status_code = response.status_code
        text = str(response.text or "")
        try:
            result = response.json() if text else {}
        except Exception as error:
            message = (
                f"Instagram APIがJSON以外を返しました ({status_code}): {text[:500]}"
            )
            if 200 <= status_code < 300:
                raise AmbiguousPostError(message) from error
            raise InstagramRequestError(message, status_code) from error
        if not isinstance(result, dict):
            result = {}
        if status_code < 200 or status_code >= 300 or result.get("error"):
            api_error = result.get("error") or {}
            details = ", ".join(
                part
                for part in (
                    str(api_error.get("message") or text or "Unknown error"),
                    f"type={api_error['type']}" if api_error.get("type") else "",
                    (
                        f"code={api_error['code']}"
                        if api_error.get("code") is not None
                        else ""
                    ),
                    (
                        f"subcode={api_error['error_subcode']}"
                        if api_error.get("error_subcode") is not None
                        else ""
                    ),
                    (
                        f"fbtrace_id={api_error['fbtrace_id']}"
                        if api_error.get("fbtrace_id")
                        else ""
                    ),
                )
                if part
            )
            raise InstagramRequestError(
                f"Instagram API request failed ({status_code}): {details}",
                status_code,
            )
        return result

    def create_container(
        self,
        *,
        product: str,
        kind: str,
        url: str,
        caption: str = "",
    ) -> str:
        params: dict[str, Any] = {}
        if kind == "video":
            params["video_url"] = url
        else:
            params["image_url"] = url
        if product == "STORIES":
            params["media_type"] = "STORIES"
        elif product == "REELS":
            params["media_type"] = "REELS"
            params["share_to_feed"] = "true"
            params["caption"] = caption or ""
        else:
            params["caption"] = caption or ""
        result = self._request("POST", "me/media", params)
        if not result.get("id"):
            raise PostError("InstagramのコンテナIDを取得できませんでした。")
        return str(result["id"])

    def create_carousel_item(self, url: str) -> str:
        """カルーセルの1枚ぶん。文面は親のコンテナにだけ付ける。"""
        result = self._request(
            "POST", "me/media", {"image_url": url, "is_carousel_item": "true"}
        )
        if not result.get("id"):
            raise PostError("InstagramのコンテナIDを取得できませんでした。")
        return str(result["id"])

    def create_carousel(self, children: list[str], caption: str = "") -> str:
        """複数枚の投稿。並び順は children の順で、縦横比は1枚目に合わせて切られる。"""
        result = self._request(
            "POST",
            "me/media",
            {
                "media_type": "CAROUSEL",
                "children": ",".join(children),
                "caption": caption or "",
            },
        )
        if not result.get("id"):
            raise PostError("InstagramのコンテナIDを取得できませんでした。")
        return str(result["id"])

    def wait_container(self, container_id: str) -> None:
        waited = 0
        while True:
            result = self._request(
                "GET", container_id, {"fields": "status_code,status"}
            )
            status_code = str(result.get("status_code") or "")
            if status_code == "FINISHED":
                return
            if status_code in ("ERROR", "EXPIRED"):
                raise PostError(
                    "Instagramメディア処理に失敗しました: "
                    f"{result.get('status') or status_code} "
                    f"(containerId={container_id})"
                )
            if waited >= CONTAINER_TIMEOUT_SECONDS:
                raise PostError(
                    "Instagramメディア処理が "
                    f"{CONTAINER_TIMEOUT_SECONDS // 60} 分以内に終わりませんでした "
                    f"(containerId={container_id})"
                )
            self.sleep(CONTAINER_POLL_SECONDS)
            waited += CONTAINER_POLL_SECONDS

    def publish(self, container_id: str) -> str:
        """公開する。ここだけは自動でやり直さない。"""
        try:
            result = self._request(
                "POST", "me/media_publish", {"creation_id": container_id}
            )
        except InstagramRequestError as error:
            if error.retryable:
                # 混雑や一時障害の応答は、公開されたかどうかを断定できない。
                raise AmbiguousPostError(str(error)) from error
            raise
        except AmbiguousPostError:
            raise
        except Exception as error:
            raise AmbiguousPostError(
                f"Instagram公開の通信が途切れ、結果を確認できません: {error}"
            ) from error
        if not result.get("id"):
            raise AmbiguousPostError(
                "Instagram公開は成功応答でしたが、投稿IDを取得できませんでした。"
            )
        return str(result["id"])

    def permalink(self, media_id: str) -> str:
        """投稿のURL。取れなくても投稿自体は成功なので空文字を返す。"""
        try:
            result = self._request("GET", media_id, {"fields": "permalink"})
        except Exception:
            return ""
        return str(result.get("permalink") or "")
