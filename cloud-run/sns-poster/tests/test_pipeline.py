import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from poster import pipeline
from poster.errors import AmbiguousPostError, PostError

NOW = datetime(2026, 12, 4, 14, 0, 0, tzinfo=timezone.utc)


def make_row(**overrides):
    values = dict(
        row_id="abc12345",
        scheduled_at=NOW - timedelta(minutes=1),
        text="本文",
        image="",
        video="drive-video",
        status="running",
        enabled={
            "x_post": True,
            "instagram_post": False,
            "instagram_stories": True,
        },
        results={
            "x_result": "",
            "instagram_post_result": "",
            "instagram_stories_result": "",
        },
    )
    values.update(overrides)
    return pipeline.Row(**values)


class FakeSheet:
    def __init__(self, row):
        self.row = row
        self.cells = {}
        self.writes = []

    def get_row(self, row_id):
        if self.row is None or self.row.row_id != row_id:
            return None
        return self.row

    def write_cells(self, row_id, cells):
        self.writes.append(dict(cells))
        self.cells.update(cells)


class FakeMedia:
    def __init__(self, events, fail_fetch=None, fail_transform=None):
        self.events = events
        self.fail_fetch = fail_fetch
        self.fail_transform = fail_transform or {}

    def fetch(self, reference, kind):
        if self.fail_fetch:
            raise self.fail_fetch
        self.events.append(f"fetch:{kind}")
        return f"local:{reference}"

    def transform(self, source, target):
        if target in self.fail_transform:
            raise self.fail_transform[target]
        self.events.append(f"transform:{target}")
        return f"{target}:{source}"

    def to_jpeg(self, source):
        self.events.append("to_jpeg")
        return f"jpeg:{source}"

    def publish_url(self, media, name):
        self.events.append(f"url:{name}")
        return f"https://signed.example/{name}"


class FakeX:
    def __init__(self, events, post_error=None):
        self.events = events
        self.post_error = post_error
        self.posts = []

    def upload_image(self, media):
        self.events.append("x:upload_image")
        self.images = getattr(self, "images", 0) + 1
        return f"img{self.images}"

    def upload_video(self, media):
        self.events.append("x:upload_video")
        return "vid1"

    def create_post(self, text, media_ids):
        self.events.append("x:create_post")
        if self.post_error:
            raise self.post_error
        self.posts.append((text, list(media_ids)))
        return "1999"


class FakeInstagram:
    def __init__(self, events, publish_error=None, permalink=""):
        self.events = events
        self.publish_error = publish_error
        self.permalink_value = permalink
        self.containers = []

    def create_container(self, *, product, kind, url, caption=""):
        self.events.append(f"ig:container:{product}")
        self.containers.append((product, kind, url, caption))
        return f"c-{product}"

    def create_carousel_item(self, url):
        self.events.append(f"ig:item:{url.rsplit('/', 1)[-1]}")
        return f"i-{url.rsplit('/', 1)[-1]}"

    def create_carousel(self, children, caption=""):
        self.events.append("ig:carousel")
        self.carousel = (list(children), caption)
        return "c-CAROUSEL"

    def wait_container(self, container_id):
        self.events.append(f"ig:wait:{container_id}")

    def publish(self, container_id):
        self.events.append(f"ig:publish:{container_id}")
        if self.publish_error:
            raise self.publish_error
        return f"m-{container_id}"

    def permalink(self, media_id):
        return self.permalink_value


class FakeYouTube:
    def __init__(self, events, processed=True, publish_error=None):
        self.events = events
        self.processed = processed
        self.publish_error = publish_error

    def upload_private(self, media, title, description):
        self.events.append("yt:upload")
        self.uploaded = (media, title, description)
        return "yt1"

    def wait_processed(self, video_id, timeout_seconds):
        self.events.append(f"yt:wait:{timeout_seconds:.0f}")
        return self.processed

    def publish(self, video_id):
        self.events.append(f"yt:publish:{video_id}")
        if self.publish_error:
            raise self.publish_error
        return video_id


def make_deps(row, *, now=NOW, **fakes):
    events = []
    clock = {"now": now}

    def sleep(seconds):
        events.append(f"sleep:{seconds:.0f}")
        clock["now"] += timedelta(seconds=seconds)

    deps = pipeline.Deps(
        sheet=FakeSheet(row),
        media=fakes.get("media") or FakeMedia(events),
        x=fakes.get("x") or FakeX(events),
        instagram=fakes.get("instagram") or FakeInstagram(events),
        youtube=fakes.get("youtube") or FakeYouTube(events),
        now=lambda: clock["now"],
        sleep=sleep,
    )
    for fake in (deps.media, deps.x, deps.instagram, deps.youtube):
        fake.events = events
    return deps, events


class ClassifyTest(unittest.TestCase):
    def test_result_cell_states(self):
        self.assertEqual(pipeline.classify_result(""), "pending")
        self.assertEqual(pipeline.classify_result("publishing"), "publishing")
        self.assertEqual(
            pipeline.classify_result("https://x.com/i/status/1"), "posted"
        )
        self.assertEqual(pipeline.classify_result("posted:123"), "posted")
        self.assertEqual(pipeline.classify_result("error: だめ"), "error")
        self.assertEqual(pipeline.classify_result("unknown: 不明"), "unknown")
        # 人が書いた覚え書きは勝手に出し直さない
        self.assertEqual(pipeline.classify_result("あとで確認"), "unknown")

    def test_overall_status(self):
        self.assertEqual(pipeline.overall_status(["posted", "posted"]), "posted")
        self.assertEqual(pipeline.overall_status(["posted", "error"]), "partial")
        self.assertEqual(pipeline.overall_status(["error", "error"]), "error")
        self.assertEqual(pipeline.overall_status(["posted", "unknown"]), "unknown")


class RunTest(unittest.TestCase):
    def test_video_to_x_and_stories_posts_both_and_records_urls(self):
        deps, events = make_deps(make_row())
        summary = pipeline.run("abc12345", deps)

        self.assertEqual(summary.status, "posted")
        self.assertEqual(deps.sheet.cells["x_result"], "https://x.com/i/status/1999")
        # ストーリーズはURLが取れないことがあるので、IDで残す
        self.assertEqual(
            deps.sheet.cells["instagram_stories_result"], "posted:m-c-STORIES"
        )
        self.assertEqual(deps.sheet.cells["status"], "posted")
        self.assertEqual(deps.sheet.cells["error_log"], "")
        self.assertIn("post_date", deps.sheet.cells)
        self.assertEqual(deps.x.posts, [("本文", ["vid1"])])
        # 素材の取得は1回だけ
        self.assertEqual(events.count("fetch:video"), 1)
        # すべての準備が終わってから、公開が始まる
        self.assertLess(
            events.index("ig:wait:c-STORIES"), events.index("x:create_post")
        )

    def youtube_row(self, **overrides):
        values = dict(
            text='(hibi) "omega" #guitarcore #dtm',
            enabled={"youtube_post": True},
            results={"youtube_result": ""},
        )
        values.update(overrides)
        return make_row(**values)

    def test_youtube_uploads_early_and_goes_public_on_time(self):
        deps, events = make_deps(
            self.youtube_row(scheduled_at=NOW + timedelta(minutes=10))
        )
        summary = pipeline.run("abc12345", deps)

        self.assertEqual(summary.status, "posted")
        self.assertEqual(
            events,
            ["fetch:video", "yt:upload", "yt:wait:600", "sleep:600", "yt:publish:yt1"],
        )
        # 元の動画を変換せずに上げる。題名はハッシュタグより前
        self.assertEqual(
            deps.youtube.uploaded,
            ("local:drive-video", '(hibi) "omega"', '(hibi) "omega" #guitarcore #dtm'),
        )
        self.assertEqual(
            deps.sheet.cells["youtube_result"], "https://www.youtube.com/watch?v=yt1"
        )

    def test_youtube_title_column_wins_and_late_rows_still_wait_a_little(self):
        deps, events = make_deps(self.youtube_row(youtube_title="別の題名"))
        pipeline.run("abc12345", deps)
        self.assertEqual(deps.youtube.uploaded[1], "別の題名")
        self.assertIn("yt:wait:60", events)

    def test_youtube_needs_a_video_and_a_title(self):
        for overrides in ({"video": "", "image": "img"}, {"text": "#dtm"}):
            deps, events = make_deps(self.youtube_row(**overrides))
            self.assertEqual(pipeline.run("abc12345", deps).status, "error")
            self.assertNotIn("yt:upload", events)

    def test_youtube_failure_does_not_stop_x(self):
        deps, _ = make_deps(
            self.youtube_row(
                enabled={"x_post": True, "youtube_post": True},
                results={"x_result": "", "youtube_result": ""},
            ),
            youtube=FakeYouTube([], publish_error=AmbiguousPostError("途切れた")),
        )
        self.assertEqual(pipeline.run("abc12345", deps).status, "unknown")
        self.assertEqual(deps.sheet.cells["x_result"], "https://x.com/i/status/1999")
        self.assertTrue(deps.sheet.cells["youtube_result"].startswith("unknown: "))

    def images_row(self, count, **enabled):
        targets = dict(x_post=False, instagram_post=False, instagram_stories=False)
        targets.update(enabled)
        return make_row(
            video="",
            image="\n".join(f"img-{n}" for n in range(1, count + 1)) + "\n",
            enabled=targets,
        )

    def test_multiple_images_keep_order_on_x_and_instagram(self):
        deps, events = make_deps(
            self.images_row(3, x_post=True, instagram_post=True)
        )
        summary = pipeline.run("abc12345", deps)

        self.assertEqual(summary.status, "posted")
        self.assertEqual(deps.x.posts, [("本文", ["img1", "img2", "img3"])])
        self.assertEqual(
            deps.instagram.carousel, (["i-feed-1", "i-feed-2", "i-feed-3"], "本文")
        )
        # 素材の取得は1枚1回だけ。親のコンテナは全部の子の処理が終わってから作る
        self.assertEqual(events.count("fetch:image"), 3)
        self.assertLess(events.index("ig:wait:i-feed-3"), events.index("ig:carousel"))
        self.assertIn("ig:publish:c-CAROUSEL", events)

    def test_single_image_is_not_a_carousel(self):
        deps, events = make_deps(self.images_row(1, instagram_post=True))
        pipeline.run("abc12345", deps)
        self.assertIn("ig:container:FEED", events)
        self.assertNotIn("ig:carousel", events)

    def test_too_many_images_are_rejected_per_target(self):
        deps, _ = make_deps(self.images_row(5, x_post=True, instagram_post=True))
        summary = pipeline.run("abc12345", deps)
        self.assertEqual(summary.status, "partial")
        self.assertIn("4枚まで", deps.sheet.cells["x_result"])
        self.assertEqual(deps.x.posts, [])

        deps, _ = make_deps(self.images_row(11, instagram_post=True))
        self.assertEqual(pipeline.run("abc12345", deps).status, "error")

        deps, _ = make_deps(self.images_row(2, instagram_stories=True))
        self.assertEqual(pipeline.run("abc12345", deps).status, "error")

    def test_targets_are_prepared_at_the_same_time(self):
        deps, _ = make_deps(make_row())
        barrier = threading.Barrier(2, timeout=5)
        transform = deps.media.transform

        def waiting_transform(source, target):
            # 2つの投稿先がそろうまで進めない。順番に準備していると時間切れで失敗する。
            barrier.wait()
            return transform(source, target)

        deps.media.transform = waiting_transform
        summary = pipeline.run("abc12345", deps)

        self.assertEqual(summary.status, "posted")
        # 公開の順番は、並行に準備しても投稿先の並びどおり
        results = [
            next(k for k in w if k.endswith("_result"))
            for w in deps.sheet.writes
            if any(k.endswith("_result") for k in w)
        ]
        self.assertEqual(
            results,
            ["x_result", "x_result", "instagram_stories_result",
             "instagram_stories_result"],
        )

    def test_publishing_marker_is_written_before_each_publish(self):
        deps, _ = make_deps(make_row())
        pipeline.run("abc12345", deps)
        x_writes = [w["x_result"] for w in deps.sheet.writes if "x_result" in w]
        self.assertEqual(x_writes, ["publishing", "https://x.com/i/status/1999"])

    def test_one_target_failing_does_not_stop_the_other(self):
        events = []
        media = FakeMedia(
            events, fail_transform={"stories": RuntimeError("60秒を超えています")}
        )
        deps, _ = make_deps(make_row(), media=media)
        summary = pipeline.run("abc12345", deps)

        self.assertEqual(summary.status, "partial")
        self.assertEqual(deps.sheet.cells["x_result"], "https://x.com/i/status/1999")
        self.assertTrue(
            deps.sheet.cells["instagram_stories_result"].startswith("error: ")
        )
        self.assertIn("Stories", deps.sheet.cells["error_log"])
        self.assertIn("60秒", deps.sheet.cells["error_log"])

    def test_rerun_only_posts_targets_that_failed(self):
        row = make_row(
            status="",
            results={
                "x_result": "https://x.com/i/status/1999",
                "instagram_post_result": "",
                "instagram_stories_result": "error: 前回の失敗",
            },
        )
        deps, events = make_deps(row)
        summary = pipeline.run("abc12345", deps)

        self.assertEqual(summary.status, "posted")
        self.assertNotIn("x:create_post", events)
        self.assertNotIn("x:upload_video", events)
        self.assertIn("ig:publish:c-STORIES", events)
        self.assertNotIn("x_result", deps.sheet.cells)

    def test_interrupted_publish_is_never_repeated(self):
        row = make_row(
            results={
                "x_result": "publishing",
                "instagram_post_result": "",
                "instagram_stories_result": "",
            },
        )
        deps, events = make_deps(row)
        summary = pipeline.run("abc12345", deps)

        self.assertEqual(summary.status, "unknown")
        self.assertNotIn("x:create_post", events)
        self.assertTrue(deps.sheet.cells["x_result"].startswith("unknown: "))
        # もう一方の投稿先は進める
        self.assertEqual(
            deps.sheet.cells["instagram_stories_result"], "posted:m-c-STORIES"
        )

    def test_ambiguous_publish_becomes_unknown_and_clear_failure_becomes_error(self):
        events = []
        deps, _ = make_deps(
            make_row(),
            x=FakeX(events, post_error=AmbiguousPostError("通信が途切れました")),
            instagram=FakeInstagram(events, publish_error=PostError("権限がありません")),
        )
        summary = pipeline.run("abc12345", deps)

        self.assertEqual(summary.status, "unknown")
        self.assertTrue(deps.sheet.cells["x_result"].startswith("unknown: "))
        self.assertTrue(
            deps.sheet.cells["instagram_stories_result"].startswith("error: ")
        )
        self.assertNotIn("post_date", deps.sheet.cells)

    def test_unexpected_error_during_publish_is_treated_as_unknown(self):
        events = []
        deps, _ = make_deps(
            make_row(enabled={"x_post": True}),
            x=FakeX(events, post_error=ValueError("想定外")),
        )
        summary = pipeline.run("abc12345", deps)
        self.assertEqual(summary.status, "unknown")

    def test_far_future_row_is_handed_back_untouched(self):
        row = make_row(scheduled_at=NOW + timedelta(hours=3))
        deps, events = make_deps(row)
        summary = pipeline.run("abc12345", deps, max_wait_seconds=20 * 60)

        self.assertEqual(summary.status, "")
        self.assertEqual(deps.sheet.writes, [{"status": ""}])
        self.assertEqual(events, [])

    def test_waits_until_scheduled_time_after_preparing(self):
        row = make_row(
            scheduled_at=NOW + timedelta(minutes=5), enabled={"x_post": True}
        )
        deps, events = make_deps(row)
        pipeline.run("abc12345", deps)

        self.assertEqual(
            events,
            [
                "fetch:video",
                "transform:x",
                "x:upload_video",
                "sleep:300",
                "x:create_post",
            ],
        )

    def test_image_and_video_together_fail_only_for_x(self):
        row = make_row(image="drive-image")
        deps, events = make_deps(row)
        summary = pipeline.run("abc12345", deps)

        self.assertEqual(summary.status, "partial")
        self.assertIn("同時", deps.sheet.cells["x_result"])
        self.assertNotIn("x:create_post", events)
        # ストーリーズは動画を優先する
        self.assertEqual(deps.instagram.containers[0][:2], ("STORIES", "video"))

    def test_media_fetch_failure_marks_every_pending_target(self):
        events = []
        deps, _ = make_deps(
            make_row(), media=FakeMedia(events, fail_fetch=RuntimeError("404"))
        )
        summary = pipeline.run("abc12345", deps)

        self.assertEqual(summary.status, "error")
        self.assertIn("素材を取得できません", deps.sheet.cells["x_result"])
        self.assertIn(
            "素材を取得できません", deps.sheet.cells["instagram_stories_result"]
        )

    def test_already_posted_row_does_nothing(self):
        deps, events = make_deps(make_row(status="posted"))
        summary = pipeline.run("abc12345", deps)
        self.assertEqual(summary.status, "posted")
        self.assertEqual(deps.sheet.writes, [])
        self.assertEqual(events, [])

    def test_missing_row_and_no_targets_are_errors(self):
        deps, _ = make_deps(make_row())
        with self.assertRaises(PostError):
            pipeline.run("zzz", deps)
        deps, _ = make_deps(make_row(enabled={}))
        with self.assertRaises(PostError):
            pipeline.run("abc12345", deps)

    def test_text_only_post_to_x(self):
        row = make_row(video="", enabled={"x_post": True})
        deps, events = make_deps(row)
        summary = pipeline.run("abc12345", deps)
        self.assertEqual(summary.status, "posted")
        self.assertEqual(deps.x.posts, [("本文", [])])
        self.assertEqual(events, ["x:create_post"])

    def test_feed_image_and_reel_use_the_right_containers(self):
        row = make_row(
            image="drive-image", video="", enabled={"instagram_post": True}
        )
        deps, events = make_deps(
            row, instagram=FakeInstagram([], permalink="https://www.instagram.com/p/x/")
        )
        pipeline.run("abc12345", deps)
        self.assertEqual(
            deps.instagram.containers,
            [("FEED", "image", "https://signed.example/abc12345/feed", "本文")],
        )
        self.assertEqual(
            deps.sheet.cells["instagram_post_result"],
            "https://www.instagram.com/p/x/",
        )

        deps, events = make_deps(make_row(enabled={"instagram_post": True}))
        pipeline.run("abc12345", deps)
        self.assertEqual(deps.instagram.containers[0][:2], ("REELS", "video"))
        self.assertIn("transform:reels", events)


if __name__ == "__main__":
    unittest.main()
