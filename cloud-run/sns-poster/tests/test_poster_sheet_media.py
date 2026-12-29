import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from poster.errors import PostError
from poster.media import (
    LocalMedia,
    MediaStore,
    extract_drive_file_id,
    parse_gcs_reference,
)
from poster.sheet import (
    REQUIRED_HEADERS,
    SheetClient,
    column_letter,
    header_map,
    parse_datetime,
)
from transformer.core import TransformError, probe_media, run_command

TOKYO = ZoneInfo("Asia/Tokyo")
HEADERS = [
    "datetime",
    "text",
    "image",
    "video",
    "status",
    "post_date",
    "x_post",
    "instagram_post",
    "instagram_stories",
    "error_log",
    "id",
    "x_result",
    "instagram_post_result",
    "instagram_stories_result",
]


class FakeRequest:
    def __init__(self, result):
        self.result = result

    def execute(self):
        return self.result


class FakeSheetsService:
    def __init__(self, rows):
        self.rows = rows
        self.updates = []

    def spreadsheets(self):
        return self

    def values(self):
        return self

    def get(self, **kwargs):
        return FakeRequest({"values": [list(row) for row in self.rows]})

    def batchUpdate(self, **kwargs):
        self.updates.append(kwargs)
        return FakeRequest({})


class SheetTest(unittest.TestCase):
    def test_column_letter(self):
        self.assertEqual(
            [column_letter(i) for i in (0, 10, 25, 26, 27)],
            ["A", "K", "Z", "AA", "AB"],
        )

    def test_header_map_reports_missing_columns(self):
        self.assertEqual(set(REQUIRED_HEADERS), set(HEADERS))
        with self.assertRaisesRegex(PostError, "x_result"):
            header_map(HEADERS[:10])

    def test_datetime_is_read_from_serial_numbers_and_text(self):
        expected = datetime(2026, 12, 4, 23, 0, 0, tzinfo=TOKYO)
        serial = (
            datetime(2026, 12, 4, 23, 0, 0) - datetime(1899, 12, 30)
        ).total_seconds() / 86400
        self.assertEqual(parse_datetime(serial, "Asia/Tokyo"), expected)
        self.assertEqual(
            parse_datetime("2026/12/04 23:00:00", "Asia/Tokyo"), expected
        )
        self.assertEqual(parse_datetime("2026-12-04 23:00", "Asia/Tokyo"), expected)
        self.assertIsNone(parse_datetime("", "Asia/Tokyo"))
        with self.assertRaises(PostError):
            parse_datetime("あした", "Asia/Tokyo")

    def make_client(self, rows):
        service = FakeSheetsService([HEADERS] + rows)
        return SheetClient(service, "sheet-id", "config"), service

    def test_get_row_finds_by_id_and_reads_by_header_name(self):
        client, _ = self.make_client(
            [
                ["2026/12/01 10:00:00", "前の行", "", "", "posted"],
                [
                    "2026/12/04 23:00:00",
                    "本文\n\n2行目",
                    "",
                    "https://drive.google.com/file/d/abc/view",
                    "running",
                    "",
                    True,
                    "FALSE",
                    "TRUE",
                    "",
                    "abc12345",
                    "",
                    "",
                    "error: 前回",
                ],
            ]
        )
        row = client.get_row("abc12345")
        self.assertEqual(row.text, "本文\n\n2行目")
        self.assertEqual(row.status, "running")
        self.assertEqual(
            row.enabled,
            {
                "x_post": True,
                "instagram_post": False,
                "instagram_stories": True,
                # YouTube の列がまだないシートでも、ほかの投稿は止めない
                "youtube_post": False,
            },
        )
        self.assertEqual(row.results["instagram_stories_result"], "error: 前回")
        self.assertEqual(
            row.scheduled_at, datetime(2026, 12, 4, 23, 0, 0, tzinfo=TOKYO)
        )
        self.assertIsNone(client.get_row("nope"))

    def test_youtube_columns_are_read_when_present(self):
        headers = HEADERS + ["youtube_post", "youtube_title", "youtube_result"]
        values = [""] * 10 + ["abc12345", "", "", "", True, " 題名 ", "error: 前回"]
        client = SheetClient(FakeSheetsService([headers, values]), "sheet", "config")
        row = client.get_row("abc12345")
        self.assertTrue(row.enabled["youtube_post"])
        self.assertEqual(row.youtube_title, "題名")
        self.assertEqual(row.results["youtube_result"], "error: 前回")

    def test_write_cells_targets_the_row_that_currently_has_the_id(self):
        row = [""] * 10 + ["abc12345"]
        client, service = self.make_client([[""] * 11, row])
        client.write_cells("abc12345", {"status": "posted", "x_result": "https://x"})
        data = service.updates[0]["body"]["data"]
        self.assertEqual(
            [(item["range"], item["values"]) for item in data],
            [("'config'!E3", [["posted"]]), ("'config'!L3", [["https://x"]])],
        )

        # 実行中に上へ1行挿入されても、id の行を追いかける
        service.rows.insert(1, [""] * 11)
        client.write_cells("abc12345", {"status": "error"})
        self.assertEqual(
            service.updates[1]["body"]["data"][0]["range"], "'config'!E4"
        )

    def test_duplicate_ids_are_rejected(self):
        row = [""] * 10 + ["abc12345"]
        client, _ = self.make_client([list(row), list(row)])
        with self.assertRaisesRegex(PostError, "複数"):
            client.get_row("abc12345")


class ReferenceTest(unittest.TestCase):
    def test_drive_references(self):
        for reference in (
            "https://drive.google.com/file/d/abcDEF_123-xyz/view?usp=sharing",
            "https://drive.google.com/open?id=abcDEF_123-xyz",
            "abcDEF_123-xyz",
        ):
            self.assertEqual(extract_drive_file_id(reference), "abcDEF_123-xyz")
        with self.assertRaises(TransformError):
            extract_drive_file_id("https://example.com/video.mp4")

    def test_gcs_references(self):
        self.assertEqual(
            parse_gcs_reference("gs://bucket/uploads/a b.mp4"),
            ("bucket", "uploads/a b.mp4"),
        )
        self.assertIsNone(parse_gcs_reference("https://drive.google.com/x"))


@unittest.skipUnless(
    shutil.which("ffmpeg") and shutil.which("ffprobe"),
    "ffmpeg and ffprobe are required",
)
class MediaStoreTransformTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workdir = Path(self.temp.name)
        self.store = MediaStore(self.workdir, "bucket", "sa@example.com")

    def make_video(self):
        path = self.workdir / "source.mp4"
        run_command(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=30",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
                "-t", "4", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", str(path),
            ]
        )
        return LocalMedia(path, "video", "video/mp4", "source.mp4")

    def dimensions(self, path):
        stream = next(
            s for s in probe_media(path)["streams"] if s["codec_type"] == "video"
        )
        return stream["width"], stream["height"]

    def test_one_video_is_converted_per_target_and_reused(self):
        source = self.make_video()
        for_x = self.store.transform(source, "x")
        for_stories = self.store.transform(source, "stories")
        for_reels = self.store.transform(source, "reels")

        # X向けは向きを保ったまま1080pの枠に合わせる（今の変換と同じ動作）
        self.assertEqual(self.dimensions(for_x.path), (1920, 1080))
        self.assertEqual(self.dimensions(for_stories.path), (1080, 1920))
        self.assertEqual(self.dimensions(for_reels.path), (1080, 1920))
        self.assertEqual(for_x.mime_type, "video/mp4")
        self.assertIs(self.store.transform(source, "x"), for_x)

    def test_feed_image_is_converted_to_jpeg_only_when_needed(self):
        png = self.workdir / "source.png"
        run_command(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=size=800x800:rate=1",
                "-frames:v", "1", str(png),
            ]
        )
        converted = self.store.to_jpeg(
            LocalMedia(png, "image", "image/png", "source.png")
        )
        self.assertEqual(converted.mime_type, "image/jpeg")
        self.assertEqual(self.dimensions(converted.path), (800, 800))

        jpeg = LocalMedia(converted.path, "image", "image/jpeg", "a.jpg")
        self.assertIs(self.store.to_jpeg(jpeg), jpeg)

    def test_image_cannot_be_sent_to_x_transform(self):
        with self.assertRaises(TransformError):
            self.store.transform(
                LocalMedia(self.workdir / "a.jpg", "image", "image/jpeg", "a.jpg"),
                "x",
            )


if __name__ == "__main__":
    unittest.main()
