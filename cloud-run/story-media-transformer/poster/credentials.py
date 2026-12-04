"""XとInstagramの鍵の読み込みと、Instagramの鍵の自動更新。

Instagramの長期トークンは60日で切れる。切れる前なら更新でき、更新すると
そこから60日延びる。切れてしまうと更新できず、発行し直すしかない。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .errors import PostError

REFRESH_URL = "https://graph.instagram.com/refresh_access_token"
REFRESH_AFTER = timedelta(days=7)
X_FIELDS = (
    "consumer_key",
    "consumer_secret",
    "access_token",
    "access_token_secret",
)


def parse_credentials(raw: str) -> dict[str, Any]:
    try:
        credentials = json.loads(raw)
    except json.JSONDecodeError as error:
        raise PostError("SNS_CREDENTIALS がJSONとして読めません。") from error
    if not isinstance(credentials, dict):
        raise PostError("SNS_CREDENTIALS の形式が不正です。")
    x = credentials.get("x") or {}
    missing = [name for name in X_FIELDS if not x.get(name)]
    if missing:
        raise PostError("SNS_CREDENTIALS の x に不足があります: " + ", ".join(missing))
    return credentials


def instagram_refresh_due(credentials: dict[str, Any], now: datetime) -> bool:
    instagram = credentials.get("instagram") or {}
    if not instagram.get("access_token"):
        return False
    refreshed_at = str(instagram.get("refreshed_at") or "")
    if not refreshed_at:
        return True
    try:
        last = datetime.fromisoformat(refreshed_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return now - last >= REFRESH_AFTER


def request_refreshed_token(session: Any, access_token: str) -> str:
    response = session.request(
        "GET",
        REFRESH_URL,
        params={"grant_type": "ig_refresh_token", "access_token": access_token},
        timeout=60,
    )
    try:
        result = response.json()
    except Exception as error:
        raise PostError(
            f"Instagramの鍵の更新がJSON以外を返しました ({response.status_code})"
        ) from error
    token = result.get("access_token") if isinstance(result, dict) else None
    if response.status_code != 200 or not token:
        message = ""
        if isinstance(result, dict):
            message = str((result.get("error") or {}).get("message") or "")
        raise PostError(
            f"Instagramの鍵を更新できません ({response.status_code}): {message}"
        )
    return str(token)


def refresh_instagram_if_due(
    credentials: dict[str, Any],
    session: Any,
    save: Callable[[dict[str, Any]], None],
    now: datetime,
    log: Callable[[str], None] = lambda message: None,
) -> dict[str, Any]:
    """期限が近づく前に鍵を更新して保存する。失敗しても投稿は今の鍵で続ける。"""
    if not instagram_refresh_due(credentials, now):
        return credentials
    try:
        token = request_refreshed_token(
            session, credentials["instagram"]["access_token"]
        )
        updated = dict(credentials)
        updated["instagram"] = dict(
            credentials["instagram"],
            access_token=token,
            refreshed_at=now.astimezone(timezone.utc).isoformat(),
        )
        save(updated)
    except Exception as error:
        log(f"Instagramの鍵の更新に失敗しました（今の鍵で続けます）: {error}")
        return credentials
    log("Instagramの鍵を更新しました。")
    return updated


def secret_saver(secret_name: str) -> Callable[[dict[str, Any]], None]:
    """Secret Manager へ新しい版を足し、古い版を破棄する関数を返す。"""

    def save(credentials: dict[str, Any]) -> None:
        from google.cloud import secretmanager

        client = secretmanager.SecretManagerServiceClient()
        created = client.add_secret_version(
            parent=secret_name,
            payload={
                "data": json.dumps(credentials, ensure_ascii=False).encode("utf-8")
            },
        )
        for version in client.list_secret_versions(
            request={"parent": secret_name, "filter": "state:ENABLED"}
        ):
            if version.name != created.name:
                client.destroy_secret_version(name=version.name)

    return save
