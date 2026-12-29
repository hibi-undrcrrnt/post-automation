"""予約シートの読み書き。列は見出しの名前で探し、行は id 列で探す。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .errors import PostError
from .pipeline import TARGETS, Row

BASE_HEADERS = (
    "datetime",
    "text",
    "image",
    "video",
    "status",
    "post_date",
    "error_log",
    "id",
)
REQUIRED_HEADERS = BASE_HEADERS + tuple(
    name
    for target in TARGETS
    if not target.optional
    for name in (target.header, target.result_header)
)
SHEETS_EPOCH = datetime(1899, 12, 30)
DATETIME_FORMATS = (
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
)


def column_letter(index: int) -> str:
    """0始まりの列番号を A, B, ..., Z, AA の表記にする。"""
    if index < 0:
        raise ValueError("column index must not be negative")
    letters = ""
    number = index + 1
    while number:
        number, remainder = divmod(number - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return letters


def header_map(header_row: list[Any]) -> dict[str, int]:
    headers: dict[str, int] = {}
    for index, value in enumerate(header_row):
        name = str(value or "").strip()
        if name and name not in headers:
            headers[name] = index
    missing = [name for name in REQUIRED_HEADERS if name not in headers]
    if missing:
        raise PostError("シートに必要な列見出しがありません: " + ", ".join(missing))
    return headers


def parse_datetime(value: Any, timezone_name: str) -> datetime | None:
    zone = ZoneInfo(timezone_name)
    if value in ("", None):
        return None
    if isinstance(value, bool):
        raise PostError(f"datetime列を日時として読めません: {value}")
    if isinstance(value, (int, float)):
        # 日付として入っているセルは、1899-12-30 からの日数で返ってくる。
        # 小数の誤差で1秒ずれないよう、秒に丸めてから足す。
        naive = SHEETS_EPOCH + timedelta(seconds=round(float(value) * 86400))
        return naive.replace(tzinfo=zone)
    text = str(value).strip()
    for pattern in DATETIME_FORMATS:
        try:
            return datetime.strptime(text, pattern).replace(tzinfo=zone)
        except ValueError:
            continue
    raise PostError(f"datetime列を日時として読めません: {text}")


def parse_bool(value: Any) -> bool:
    return value is True or str(value).strip().upper() == "TRUE"


def cell(row: list[Any], index: int) -> Any:
    return row[index] if index < len(row) else ""


def build_row(values: list[Any], headers: dict[str, int], timezone_name: str) -> Row:
    def value_of(name: str) -> Any:
        return cell(values, headers[name]) if name in headers else ""

    def text(name: str) -> str:
        value = value_of(name)
        return "" if value is None else str(value)

    return Row(
        row_id=text("id").strip(),
        scheduled_at=parse_datetime(
            cell(values, headers["datetime"]), timezone_name
        ),
        text=text("text"),
        image=text("image"),
        video=text("video"),
        status=text("status").strip(),
        enabled={
            target.header: parse_bool(value_of(target.header))
            for target in TARGETS
        },
        results={
            target.result_header: text(target.result_header) for target in TARGETS
        },
        youtube_title=text("youtube_title").strip(),
    )


def find_row_number(rows: list[list[Any]], id_index: int, row_id: str) -> int | None:
    """id が一致する行の番号（1始まり、見出しが1行目）。重複は誤投稿のもとなので拒否する。"""
    matches = [
        number
        for number, values in enumerate(rows, start=1)
        if number > 1 and str(cell(values, id_index) or "").strip() == row_id
    ]
    if len(matches) > 1:
        raise PostError(
            f"id={row_id} の行が複数あります（行 {matches}）。idを付け直してください。"
        )
    return matches[0] if matches else None


class SheetClient:
    def __init__(
        self,
        service: Any,
        spreadsheet_id: str,
        sheet_name: str,
        timezone_name: str = "Asia/Tokyo",
    ) -> None:
        self.values = service.spreadsheets().values()
        self.spreadsheet_id = spreadsheet_id
        self.sheet_name = sheet_name
        self.timezone_name = timezone_name

    def _range(self, a1: str) -> str:
        return "'" + self.sheet_name.replace("'", "''") + "'!" + a1

    def _read(self, a1: str) -> list[list[Any]]:
        result = self.values.get(
            spreadsheetId=self.spreadsheet_id,
            range=self._range(a1),
            valueRenderOption="UNFORMATTED_VALUE",
            dateTimeRenderOption="SERIAL_NUMBER",
        ).execute()
        return result.get("values", [])

    def get_row(self, row_id: str) -> Row | None:
        rows = self._read("A:AZ")
        if not rows:
            raise PostError("シートが空です。")
        headers = header_map(rows[0])
        number = find_row_number(rows, headers["id"], row_id)
        if number is None:
            return None
        return build_row(rows[number - 1], headers, self.timezone_name)

    def write_cells(self, row_id: str, cells: dict[str, Any]) -> None:
        """id で行を探し直してから書く。実行中に行が動いても別の行へ書かない。"""
        rows = self._read("A:AZ")
        headers = header_map(rows[0])
        number = find_row_number(rows, headers["id"], row_id)
        if number is None:
            raise PostError(f"シートに id={row_id} の行がありません。")
        data = [
            {
                "range": self._range(f"{column_letter(headers[name])}{number}"),
                "values": [[value]],
            }
            for name, value in cells.items()
        ]
        self.values.batchUpdate(
            spreadsheetId=self.spreadsheet_id,
            body={"valueInputOption": "RAW", "data": data},
        ).execute()
