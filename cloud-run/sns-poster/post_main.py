"""Cloud Run Job の入口: シートの1行を投稿する。

環境変数:
    ROW_ID                 投稿する行の id（REFRESH_ONLY=1 のとき以外は必須）
    REFRESH_ONLY           1 なら Instagram の鍵の更新確認だけをして終わる
    SPREADSHEET_ID         予約シートのID（必須）
    SHEET_NAME             タブ名（既定: config）
    SHEET_TIMEZONE         datetime列の時間帯（既定: Asia/Tokyo）
    OUTPUT_BUCKET          Instagramへ渡す素材を置くバケット（必須）
    SERVICE_ACCOUNT_EMAIL  署名URLを発行するサービスアカウント（必須）
    SNS_CREDENTIALS        X・Instagram・YouTubeの鍵（JSON、Secret Managerから渡す。必須）
    SNS_CREDENTIALS_SECRET 鍵を保存しているシークレットの名前
                           （projects/…/secrets/…）。あれば鍵を自動更新する
    BACKGROUND_COLOR       縦長に合わせるときの余白の色（既定: 000000）
    MAX_WAIT_MINUTES       予約時刻まで待つ上限（既定: 20）
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from poster import pipeline
from poster.credentials import (
    parse_credentials,
    refresh_instagram_if_due,
    secret_saver,
)
from poster.errors import PostError
from poster.instagram_api import InstagramClient
from poster.media import MediaStore
from poster.sheet import SheetClient
from poster.x_api import XClient
from poster.youtube_api import YouTubeClient

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
)
LOGGER = logging.getLogger("poster")


def required_env(name: str) -> str:
    value = str(os.getenv(name, "")).strip()
    if not value:
        raise PostError(f"環境変数がありません: {name}")
    return value


def build_deps(workdir: Path, credentials: dict, session) -> pipeline.Deps:
    import google.auth
    from googleapiclient.discovery import build
    from requests_oauthlib import OAuth1Session

    x = credentials["x"]
    instagram = credentials.get("instagram") or {}

    timezone_name = os.getenv("SHEET_TIMEZONE", "Asia/Tokyo")
    zone = ZoneInfo(timezone_name)
    google_credentials, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/spreadsheets"]
    )
    sheets = build(
        "sheets", "v4", credentials=google_credentials, cache_discovery=False
    )
    return pipeline.Deps(
        sheet=SheetClient(
            sheets,
            required_env("SPREADSHEET_ID"),
            os.getenv("SHEET_NAME", "config"),
            timezone_name,
        ),
        media=MediaStore(
            workdir,
            required_env("OUTPUT_BUCKET"),
            required_env("SERVICE_ACCOUNT_EMAIL"),
            os.getenv("BACKGROUND_COLOR", "000000"),
        ),
        x=XClient(
            OAuth1Session(
                x["consumer_key"],
                client_secret=x["consumer_secret"],
                resource_owner_key=x["access_token"],
                resource_owner_secret=x["access_token_secret"],
            )
        ),
        instagram=_LazyClient(
            lambda: InstagramClient(
                session,
                str(instagram.get("access_token") or ""),
                str(instagram.get("api_version") or ""),
            )
        ),
        youtube=_LazyClient(
            lambda: YouTubeClient(session, credentials.get("youtube") or {})
        ),
        # シートへ書く時刻をシートの時間帯にそろえる。
        now=lambda: datetime.now(zone),
        sleep=time.sleep,
        log=LOGGER.info,
    )


class _LazyClient:
    """使う行でだけ鍵を要求する（ほかの投稿先を、使わない鍵の不備で止めない）。"""

    def __init__(self, create) -> None:
        self._create = create
        self._client = None
        self._lock = threading.Lock()

    def __getattr__(self, name: str):
        # 投稿先ごとの準備が並行に動くので、作るのは1回だけにする。
        with self._lock:
            if self._client is None:
                self._client = self._create()
        return getattr(self._client, name)


def main() -> int:
    import requests

    credentials = parse_credentials(required_env("SNS_CREDENTIALS"))
    session = requests.Session()
    secret_name = str(os.getenv("SNS_CREDENTIALS_SECRET", "")).strip()
    if secret_name:
        credentials = refresh_instagram_if_due(
            credentials,
            session,
            secret_saver(secret_name),
            datetime.now(timezone.utc),
            LOGGER.info,
        )
    if os.getenv("REFRESH_ONLY") == "1":
        return 0

    row_id = required_env("ROW_ID")
    max_wait_seconds = float(os.getenv("MAX_WAIT_MINUTES", "20")) * 60
    with tempfile.TemporaryDirectory(prefix="poster-") as tmp:
        deps = build_deps(Path(tmp), credentials, session)
        try:
            summary = pipeline.run(row_id, deps, max_wait_seconds)
        except Exception as error:
            LOGGER.exception("投稿ジョブが失敗しました: id=%s", row_id)
            # 行を「実行中」のまま残さない。
            try:
                deps.sheet.write_cells(
                    row_id,
                    {
                        "status": pipeline.STATUS_ERROR,
                        "error_log": (
                            f"[{pipeline.format_timestamp(deps.now())}] "
                            + pipeline.shorten(str(error))
                        ),
                    },
                )
            except Exception:
                LOGGER.exception("失敗をシートへ書けませんでした: id=%s", row_id)
            return 1
    LOGGER.info(
        "id=%s status=%s %s",
        row_id,
        summary.status or "(未処理に戻した)",
        summary.note,
    )
    for header, outcome in summary.outcomes.items():
        LOGGER.info("  %s: %s", header, outcome.state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
