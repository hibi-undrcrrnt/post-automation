"""1行ぶんの投稿の流れ。

外部とのやり取り（シート・素材・X・Instagram・YouTube・時計）はすべて引数で受け取り、
ここには判断だけを書く。途中経過はシートの結果列だけに持つ。

結果列（投稿先ごとに1セル）の値:
    空            まだ出していない
    publishing    公開の呼び出しを始めた（終わったら必ず書き換える）
    https://...   投稿済み（URL が取れないときは posted:<id>）
    error: ...    投稿されていない失敗。status を空に戻せば出し直す
    unknown: ...  投稿されたか不明。人が確認するまで触らない
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from .errors import AmbiguousPostError, PostError
from .youtube_api import check_description, check_title, title_from_text


@dataclass(frozen=True)
class Target:
    header: str
    label: str
    result_header: str
    # True なら、シートに列がまだなくても動く（選ばれていない扱いにする）。
    optional: bool = False


TARGETS = (
    Target("x_post", "X", "x_result"),
    Target("instagram_post", "Instagram", "instagram_post_result"),
    Target("instagram_stories", "Stories", "instagram_stories_result"),
    Target("youtube_post", "YouTube", "youtube_result", optional=True),
)

STATUS_RUNNING = "running"
STATUS_POSTED = "posted"
STATUS_PARTIAL = "partial"
STATUS_ERROR = "error"
STATUS_UNKNOWN = "unknown"

PUBLISHING = "publishing"
MAX_CELL_TEXT = 1500
X_MAX_IMAGES = 4
INSTAGRAM_MAX_IMAGES = 10
# 予約時刻を過ぎて準備したときも、YouTube側の処理をこれだけは待つ。
YOUTUBE_MIN_PROCESSING_WAIT_SECONDS = 60


@dataclass
class Row:
    row_id: str
    scheduled_at: datetime | None
    text: str
    image: str
    video: str
    status: str
    enabled: dict[str, bool]
    results: dict[str, str]
    youtube_title: str = ""


@dataclass
class Deps:
    sheet: Any
    media: Any
    x: Any
    instagram: Any
    youtube: Any
    now: Callable[[], datetime]
    sleep: Callable[[float], None]
    log: Callable[[str], None] = lambda message: None


@dataclass
class Outcome:
    """投稿先1つの結末。"""

    state: str  # posted / error / unknown
    cell: str


@dataclass
class Summary:
    status: str
    outcomes: dict[str, Outcome] = field(default_factory=dict)
    note: str = ""


def classify_result(value: str) -> str:
    text = str(value or "").strip()
    lowered = text.lower()
    if not text:
        return "pending"
    if lowered == PUBLISHING:
        return "publishing"
    if lowered.startswith("http") or lowered.startswith("posted"):
        return "posted"
    if lowered.startswith("error"):
        return "error"
    # unknown: で始まるもの、人が書き込んだ覚え書きなどは触らない。
    return "unknown"


def shorten(message: str) -> str:
    text = " ".join(str(message or "").split())
    if len(text) > MAX_CELL_TEXT:
        return text[: MAX_CELL_TEXT - 1] + "…"
    return text


def error_cell(error: BaseException) -> str:
    return "error: " + shorten(str(error) or type(error).__name__)


def unknown_cell(error: BaseException | str) -> str:
    return "unknown: " + shorten(str(error))


def posted_cell(post_id: str, url: str) -> str:
    return url or f"posted:{post_id}"


def overall_status(states: list[str]) -> str:
    if not states:
        return STATUS_ERROR
    if "unknown" in states:
        return STATUS_UNKNOWN
    if all(state == "posted" for state in states):
        return STATUS_POSTED
    if any(state == "posted" for state in states):
        return STATUS_PARTIAL
    return STATUS_ERROR


def format_timestamp(value: datetime) -> str:
    return value.strftime("%Y/%m/%d %H:%M:%S")


# ---------- 投稿先ごとの準備 ----------
# 準備は「公開の直前まで」を済ませ、公開だけを行う関数を返す。
# 公開の関数は (投稿ID, URL) を返す。


def split_references(cell: str) -> list[str]:
    """image列の参照を並び順に返す。複数枚はセル内の改行で区切る。"""
    return [line.strip() for line in str(cell or "").splitlines() if line.strip()]


def prepare_x(row: Row, media: dict[str, Any], deps: Deps):
    images = media.get("images") or []
    if images and media.get("video"):
        raise PostError(
            "Xには画像と動画を同じポストへ同時に付けられません。"
            "image列かvideo列のどちらか一方にしてください。"
        )
    if len(images) > X_MAX_IMAGES:
        raise PostError(
            f"Xに付けられる画像は{X_MAX_IMAGES}枚までです（{len(images)}枚）。"
        )
    media_ids: list[str] = [deps.x.upload_image(image) for image in images]
    if media.get("video"):
        converted = deps.media.transform(media["video"], "x")
        media_ids.append(deps.x.upload_video(converted))
    if not row.text.strip() and not media_ids:
        raise PostError("Xへ出す本文もメディアもありません。")

    def publish() -> tuple[str, str]:
        post_id = deps.x.create_post(row.text, media_ids)
        return post_id, f"https://x.com/i/status/{post_id}"

    return publish


def _instagram_publisher(deps: Deps, container_id: str):
    def publish() -> tuple[str, str]:
        media_id = deps.instagram.publish(container_id)
        return media_id, deps.instagram.permalink(media_id)

    return publish


def prepare_instagram_post(row: Row, media: dict[str, Any], deps: Deps):
    images = media.get("images") or []
    if media.get("video"):
        converted = deps.media.transform(media["video"], "reels")
        url = deps.media.publish_url(converted, f"{row.row_id}/reels")
        container_id = deps.instagram.create_container(
            product="REELS", kind="video", url=url, caption=row.text
        )
    elif len(images) > INSTAGRAM_MAX_IMAGES:
        raise PostError(
            f"Instagramに付けられる画像は{INSTAGRAM_MAX_IMAGES}枚までです"
            f"（{len(images)}枚）。"
        )
    elif len(images) > 1:
        children: list[str] = []
        for number, image in enumerate(images, start=1):
            converted = deps.media.to_jpeg(image)
            url = deps.media.publish_url(converted, f"{row.row_id}/feed-{number}")
            children.append(deps.instagram.create_carousel_item(url))
        for child in children:
            deps.instagram.wait_container(child)
        container_id = deps.instagram.create_carousel(children, caption=row.text)
    elif images:
        converted = deps.media.to_jpeg(images[0])
        url = deps.media.publish_url(converted, f"{row.row_id}/feed")
        container_id = deps.instagram.create_container(
            product="FEED", kind="image", url=url, caption=row.text
        )
    else:
        raise PostError("Instagram投稿用の画像または動画がありません。")
    deps.instagram.wait_container(container_id)
    return _instagram_publisher(deps, container_id)


def prepare_instagram_stories(row: Row, media: dict[str, Any], deps: Deps):
    images = media.get("images") or []
    if len(images) > 1 and not media.get("video"):
        raise PostError("Storiesに出せる画像は1枚だけです。行を分けてください。")
    source = media.get("video") or (images[0] if images else None)
    if not source:
        raise PostError("Stories投稿用の画像または動画がありません。")
    kind = "video" if media.get("video") else "image"
    converted = deps.media.transform(source, "stories")
    url = deps.media.publish_url(converted, f"{row.row_id}/stories")
    container_id = deps.instagram.create_container(
        product="STORIES", kind=kind, url=url, caption=""
    )
    deps.instagram.wait_container(container_id)
    return _instagram_publisher(deps, container_id)


def prepare_youtube(row: Row, media: dict[str, Any], deps: Deps):
    if not media.get("video"):
        raise PostError("YouTubeへ出す動画がありません。")
    title = check_title(row.youtube_title or title_from_text(row.text))
    description = check_description(row.text)
    # 変換はYouTube側が行うので、元のファイルをそのまま上げる。
    video_id = deps.youtube.upload_private(media["video"], title, description)
    remaining = 0.0
    if row.scheduled_at is not None:
        remaining = (row.scheduled_at - deps.now()).total_seconds()
    if not deps.youtube.wait_processed(
        video_id, max(remaining, YOUTUBE_MIN_PROCESSING_WAIT_SECONDS)
    ):
        deps.log("YouTube: 処理が終わる前に公開します（画質は後から上がります）")

    def publish() -> tuple[str, str]:
        deps.youtube.publish(video_id)
        return video_id, f"https://www.youtube.com/watch?v={video_id}"

    return publish


PREPARERS = {
    "x_post": prepare_x,
    "instagram_post": prepare_instagram_post,
    "instagram_stories": prepare_instagram_stories,
    "youtube_post": prepare_youtube,
}


# ---------- 全体の流れ ----------


def run(row_id: str, deps: Deps, max_wait_seconds: float = 20 * 60) -> Summary:
    row = deps.sheet.get_row(row_id)
    if row is None:
        raise PostError(f"シートに id={row_id} の行がありません。")
    if row.status == STATUS_POSTED:
        return Summary(STATUS_POSTED, note="すでに投稿済みの行です。")

    outcomes: dict[str, Outcome] = {}
    pending: list[Target] = []
    for target in TARGETS:
        if not row.enabled.get(target.header):
            continue
        current = row.results.get(target.result_header, "")
        state = classify_result(current)
        if state == "posted":
            outcomes[target.header] = Outcome("posted", current)
        elif state == "publishing":
            # 前回の実行が公開の途中で止まった。結果を断定できない。
            cell = unknown_cell(
                "公開の途中で処理が止まりました。"
                f"{target.label}上の投稿有無を確認してください。"
            )
            deps.sheet.write_cells(row_id, {target.result_header: cell})
            outcomes[target.header] = Outcome("unknown", cell)
        elif state == "unknown":
            outcomes[target.header] = Outcome("unknown", current)
        else:
            pending.append(target)

    if not outcomes and not pending:
        raise PostError("投稿先が1つも選ばれていません。")

    if pending and row.scheduled_at is not None:
        wait = (row.scheduled_at - deps.now()).total_seconds()
        if wait > max_wait_seconds:
            # まだ早すぎる。行を未処理に戻して、時刻が近づいたら起動し直す。
            deps.sheet.write_cells(row_id, {"status": ""})
            return Summary("", note="予約時刻まで間があるため未処理に戻しました。")

    plans: list[tuple[Target, Callable[[], tuple[str, str]]]] = []
    if pending:
        media, media_error = _fetch_media(row, deps)

        def prepare(target: Target) -> Callable[[], tuple[str, str]]:
            if media_error is not None:
                raise media_error
            deps.log(f"{target.label}: 準備を始めます")
            return PREPARERS[target.header](row, media, deps)

        # 準備（変換・アップロード・処理待ち）は投稿先どうしで独立なので並行に進める。
        # シートへの書き込みは、このスレッドだけで行う。
        with ThreadPoolExecutor(max_workers=len(pending)) as pool:
            futures = [(target, pool.submit(prepare, target)) for target in pending]
        for target, future in futures:
            try:
                plans.append((target, future.result()))
            except Exception as error:  # 準備の失敗は、まだ何も出していない
                cell = error_cell(error)
                deps.sheet.write_cells(row_id, {target.result_header: cell})
                outcomes[target.header] = Outcome("error", cell)
                deps.log(f"{target.label}: 準備に失敗しました: {error}")

    if plans and row.scheduled_at is not None:
        wait = (row.scheduled_at - deps.now()).total_seconds()
        if wait > 0:
            deps.log(f"予約時刻まで {wait:.0f} 秒待ちます")
            deps.sleep(wait)

    for target, publish in plans:
        deps.sheet.write_cells(row_id, {target.result_header: PUBLISHING})
        try:
            post_id, url = publish()
        except PostError as error:
            outcome = Outcome("error", error_cell(error))
        except Exception as error:
            # 公開を始めた後の想定外の失敗は、出たかどうか断定しない。
            outcome = Outcome("unknown", unknown_cell(error))
        else:
            outcome = Outcome("posted", posted_cell(post_id, url))
        deps.sheet.write_cells(row_id, {target.result_header: outcome.cell})
        outcomes[target.header] = outcome
        deps.log(f"{target.label}: {outcome.state}")

    status = overall_status([item.state for item in outcomes.values()])
    labels = {target.header: target.label for target in TARGETS}
    problems = [
        f"{labels[header]}: {item.cell}"
        for header, item in outcomes.items()
        if item.state != "posted"
    ]
    cells: dict[str, Any] = {
        "status": status,
        "error_log": (
            f"[{format_timestamp(deps.now())}] " + " / ".join(problems)
            if problems
            else ""
        ),
    }
    if any(item.state == "posted" for item in outcomes.values()):
        cells["post_date"] = format_timestamp(deps.now())
    deps.sheet.write_cells(row_id, cells)
    return Summary(status, outcomes)


def _fetch_media(row: Row, deps: Deps):
    media: dict[str, Any] = {}
    try:
        references = split_references(row.image)
        if references:
            media["images"] = [
                deps.media.fetch(reference, "image") for reference in references
            ]
        if row.video.strip():
            media["video"] = deps.media.fetch(row.video.strip(), "video")
    except Exception as error:
        return {}, PostError(f"素材を取得できません: {error}")
    return media, None
