"""素材の取得（Drive / Cloud Storage）、変換、公開用URLの発行。"""

from __future__ import annotations

import mimetypes
import re
import shutil
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from transformer.core import (
    TransformError,
    build_image_command,
    build_video_command,
    build_video_copy_command,
    can_copy_without_transcoding,
    choose_output_frame_rate,
    normalize_background_color,
    probe_media,
    run_command,
    validate_input_mime_type,
    validate_output_probe,
    validate_video_probe,
)

MAX_INPUT_BYTES = 1024 * 1024 * 1024
X_MAX_OUTPUT_BYTES = 512 * 1024 * 1024


@dataclass(frozen=True)
class LocalMedia:
    path: Path
    kind: str  # image / video
    mime_type: str
    name: str


def extract_drive_file_id(reference: str) -> str:
    value = str(reference or "").strip()
    for pattern in (r"/d/([a-zA-Z0-9_-]+)", r"[?&]id=([a-zA-Z0-9_-]+)"):
        match = re.search(pattern, value)
        if match:
            return match.group(1)
    if re.fullmatch(r"[a-zA-Z0-9_-]{10,}", value):
        return value
    raise TransformError(f"Drive のURLとして読み取れません: {value}")


def parse_gcs_reference(reference: str) -> tuple[str, str] | None:
    match = re.fullmatch(r"gs://([^/]+)/(.+)", str(reference or "").strip())
    return (match.group(1), match.group(2)) if match else None


def transform_file(
    source: LocalMedia,
    target: str,
    output_path: Path,
    background_color: str = "000000",
) -> dict[str, Any]:
    """投稿先の形式へ変換し、出力の検証結果を返す。"""
    if target == "x" and source.kind != "video":
        raise TransformError("X向けの変換は動画だけが対象です。")
    validate_input_mime_type(source.kind, source.mime_type)
    probe = probe_media(source.path)
    can_copy = can_copy_without_transcoding(
        probe, source.kind, source.mime_type, target
    )
    if source.kind == "video":
        validate_video_probe(probe, target)
        command = build_video_command(
            source.path,
            output_path,
            background_color,
            choose_output_frame_rate(probe),
            "4.2" if target in {"reels", "x"} else "4.1",
            target,
            probe,
        )
    else:
        command = build_image_command(source.path, output_path, background_color)

    if can_copy and source.kind == "video":
        run_command(build_video_copy_command(source.path, output_path))
    elif can_copy:
        shutil.copyfile(source.path, output_path)
    else:
        run_command(command)

    limit = X_MAX_OUTPUT_BYTES if target == "x" else MAX_INPUT_BYTES
    if output_path.stat().st_size > limit:
        raise TransformError("変換後のファイルが投稿先のサイズ上限を超えています。")
    return validate_output_probe(probe_media(output_path), source.kind, target)


class MediaStore:
    def __init__(
        self,
        workdir: Path,
        bucket_name: str,
        service_account_email: str,
        background_color: str = "000000",
        signed_url_hours: int = 6,
    ) -> None:
        self.workdir = Path(workdir)
        self.bucket_name = bucket_name
        self.service_account_email = service_account_email
        self.background_color = normalize_background_color(background_color)
        self.signed_url_hours = signed_url_hours
        self._counter = 0
        # 投稿先ごとの準備が並行に呼ぶので、番号とクライアントの生成を守る。
        self._lock = threading.Lock()
        self._transformed: dict[tuple[str, str], LocalMedia] = {}
        self._storage = None

    def _new_path(self, suffix: str) -> Path:
        with self._lock:
            self._counter += 1
            return self.workdir / f"media-{self._counter}{suffix}"

    def _storage_client(self):
        if self._storage is None:
            from google.cloud import storage

            self._storage = storage.Client()
        return self._storage

    # ---------- 取得 ----------

    def fetch(self, reference: str, kind: str) -> LocalMedia:
        gcs = parse_gcs_reference(reference)
        if gcs:
            return self._fetch_gcs(gcs[0], gcs[1], kind)
        return self._fetch_drive(extract_drive_file_id(reference), kind)

    def _fetch_gcs(self, bucket_name: str, object_name: str, kind: str) -> LocalMedia:
        blob = self._storage_client().bucket(bucket_name).get_blob(object_name)
        if blob is None:
            raise TransformError(
                f"Cloud Storage に素材がありません: gs://{bucket_name}/{object_name}"
            )
        if not blob.size or blob.size > MAX_INPUT_BYTES:
            raise TransformError(f"素材のサイズが不正です: {blob.size}")
        name = object_name.rsplit("/", 1)[-1]
        mime_type = blob.content_type or ""
        if not mime_type or mime_type == "application/octet-stream":
            mime_type = mimetypes.guess_type(name)[0] or ""
        path = self._new_path(Path(name).suffix)
        blob.download_to_filename(str(path))
        return LocalMedia(path, kind, mime_type, name)

    def _fetch_drive(self, file_id: str, kind: str) -> LocalMedia:
        import google.auth
        from googleapiclient.discovery import build
        from googleapiclient.http import MediaIoBaseDownload

        credentials, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/drive.readonly"]
        )
        drive = build("drive", "v3", credentials=credentials, cache_discovery=False)
        metadata = (
            drive.files()
            .get(
                fileId=file_id,
                supportsAllDrives=True,
                fields="id,name,mimeType,size,capabilities(canDownload)",
            )
            .execute()
        )
        if metadata.get("capabilities", {}).get("canDownload") is False:
            raise TransformError("Drive のファイルはダウンロードが禁止されています。")
        size = int(metadata.get("size") or 0)
        if size <= 0 or size > MAX_INPUT_BYTES:
            raise TransformError(f"Drive の素材のサイズが不正です: {size}")
        name = str(metadata.get("name") or file_id)
        path = self._new_path(Path(name).suffix)
        request = drive.files().get_media(fileId=file_id, supportsAllDrives=True)
        with path.open("wb") as output:
            downloader = MediaIoBaseDownload(
                output, request, chunksize=8 * 1024 * 1024
            )
            done = False
            while not done:
                _, done = downloader.next_chunk(num_retries=3)
        if path.stat().st_size != size:
            raise TransformError("Drive から取得したサイズが一致しません。")
        return LocalMedia(path, kind, str(metadata.get("mimeType") or ""), name)

    # ---------- 変換 ----------

    def transform(self, source: LocalMedia, target: str) -> LocalMedia:
        key = (str(source.path), target)
        if key not in self._transformed:
            suffix = ".mp4" if source.kind == "video" else ".jpg"
            output_path = self._new_path(suffix)
            transform_file(source, target, output_path, self.background_color)
            self._transformed[key] = LocalMedia(
                output_path,
                source.kind,
                "video/mp4" if source.kind == "video" else "image/jpeg",
                f"{target}-{Path(source.name).stem}{suffix}",
            )
        return self._transformed[key]

    def to_jpeg(self, source: LocalMedia) -> LocalMedia:
        """Instagram のフィード画像は JPEG しか受け付けない。"""
        if source.mime_type == "image/jpeg":
            return source
        validate_input_mime_type("image", source.mime_type)
        output_path = self._new_path(".jpg")
        run_command(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(source.path),
                "-frames:v",
                "1",
                "-q:v",
                "2",
                str(output_path),
            ]
        )
        return LocalMedia(
            output_path, "image", "image/jpeg", f"{Path(source.name).stem}.jpg"
        )

    # ---------- 公開用URL ----------

    def publish_url(self, media: LocalMedia, name: str) -> str:
        """非公開の Cloud Storage へ置き、期限付きの署名URLを返す。"""
        import google.auth
        from google.auth.transport.requests import Request

        suffix = Path(media.path).suffix
        blob = self._storage_client().bucket(self.bucket_name).blob(
            f"posts/{name}{suffix}"
        )
        blob.upload_from_filename(str(media.path), content_type=media.mime_type)
        credentials, _ = google.auth.default()
        credentials.refresh(Request())
        return blob.generate_signed_url(
            version="v4",
            expiration=datetime.now(timezone.utc)
            + timedelta(hours=self.signed_url_hours),
            method="GET",
            service_account_email=self.service_account_email,
            access_token=credentials.token,
        )
