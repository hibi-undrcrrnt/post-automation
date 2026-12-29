# Sheet Contract

Use this reference before changing spreadsheet reads/writes or status behavior.

## Current Spreadsheet

- Spreadsheet ID: `1tv3WyINPLComoybseAXIu-SOJ98DQ2C0NbCxieQEW3c`
- Title: `自動投稿スケジュール`
- Timezone: `Asia/Tokyo`
- Tab: `config`

Always confirm metadata with the Google Sheets connector before relying on these values for live work.

## Columns

Columns are found by header name (row 1), so order may change. Current layout:

| Column | Header | Meaning |
| --- | --- | --- |
| A | `datetime` | Scheduled time in the sheet timezone (`2026/12/05 18:00:00`). Blank rows are never posted. |
| B | `text` | Post body / caption. Preserve newlines. Not used for Stories. |
| C | `image` | Drive file URL or `gs://bucket/object`. Optional. For multiple images, one reference per line in posting order (X: 4, Instagram feed: 10, Stories: 1). |
| D | `video` | Drive file URL or `gs://bucket/object`. Optional. |
| E | `status` | Blank = pending. `running`, `posted`, `partial`, `error`, `unknown`. Written by the system. |
| F | `post_date` | Timestamp of the last successful publish. |
| G | `x_post` | Checkbox: post to X. |
| H | `instagram_post` | Checkbox: Instagram feed (image) or Reel (video). |
| I | `instagram_stories` | Checkbox: Instagram Stories. |
| J | `error_log` | Timestamped summary of problems. |
| K | `id` | Row identifier assigned by the dispatcher. |
| L | `x_result` | Result for X. |
| M | `instagram_post_result` | Result for the Instagram post. |
| N | `instagram_stories_result` | Result for Stories. |
| O | `youtube_post` | Checkbox: YouTube, public, video only. Vertical or square up to 3 minutes becomes a Short. |
| P | `youtube_title` | Optional title (max 100 characters, no `<` or `>`). Blank = first line of `text` up to the first `#`. |
| Q | `youtube_result` | Result for YouTube. |

The three YouTube columns are optional for the job; the dispatcher adds them if missing.

## Result Cells

| Value | Meaning |
| --- | --- |
| blank | Not attempted yet. |
| `publishing` | A publish call has started. Always replaced when the call returns. |
| `https://…` or `posted:<id>` | Posted. Skipped on rerun. |
| `error: …` | Definitely not posted. Retried on rerun. |
| `unknown: …` (or any other text) | Outcome unclear. Never touched by the system until a human edits it. |

## Row Rules

- Row 1 is the header row.
- The dispatcher starts rows whose `status` is blank, with a `datetime` that has arrived and at least one target checked. Rows with media start 5 minutes early (15 when `youtube_post` is checked); the job waits and publishes on time.
- Rows more than 24 hours late are set to `error` instead of being posted.
- Rows stuck in `running` for 60 minutes are set to `error`.
- Overall `status`: `posted` if every checked target is posted, `partial` if some are, `unknown` if any target is unknown, otherwise `error`.
- To retry failed targets: set `datetime` to now and clear `status`. To cancel a pending row: clear `datetime` (or uncheck all targets).

## Connector Read Rules

- Read spreadsheet metadata first.
- Use the exact tab name from metadata.
- Use bounded ranges such as `A1:Q40`, then page if more rows are needed.
- Do not scan whole columns or whole grids unless the cell count is safely bounded.
