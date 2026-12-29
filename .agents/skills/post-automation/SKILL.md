---
name: post-automation
description: Work on the /home/kyhrysk/post-automation project that reads a Google Sheet schedule and posts text, images, or videos to X/Twitter, Instagram (feed/Reels and Stories), and YouTube (Shorts/videos). Use when asked to inspect, debug, modify, deploy, or explain this repository, its Apps Script dispatcher (Dispatcher.js, clasp, appsscript.json), the Cloud Run job sns-poster, or the backing Google Sheet named 自動投稿スケジュール.
---

# Post Automation

## Purpose

Use this skill for the scheduled-post automation in `/home/kyhrysk/post-automation`. A row in the schedule sheet is posted by a Cloud Run job; Apps Script only starts that job.

## Project Map

- `Dispatcher.js`: Apps Script. Runs every minute, finds due rows, assigns an `id`, sets `status` to `running`, and starts the Cloud Run job `sns-poster` with `ROW_ID`. It never talks to X, Instagram, or YouTube.
- `cloud-run/sns-poster/`: the job. `post_main.py` is the entry point; `poster/pipeline.py` holds the row flow; `poster/x_api.py`, `poster/instagram_api.py`, `poster/youtube_api.py`, `poster/media.py`, `poster/sheet.py`, `poster/credentials.py` are the edges; `transformer/core.py` is the ffmpeg logic.
- `README.md` and `cloud-run/sns-poster/README.md`: architecture, sheet columns, setup, deploy commands.
- `tools/youtube_auth.py`: one-time YouTube consent; the user runs it, and it stores the refresh token in Secret Manager.
- `appsscript.json`: Apps Script manifest and OAuth scopes.
- `.clasp.json`: clasp project binding. Do not expose script IDs in final answers unless the user asks.
- `.env`: local secrets. Treat as sensitive; never print contents.
- `tests/dispatcher.test.cjs`, `cloud-run/sns-poster/tests/`: run with `npm test`.

## Default Workflow

1. Inspect the relevant local files before editing. Prefer `rg`, `sed`, and `git status --short`.
2. If sheet behavior matters, use the Google Sheets connector to read metadata first, then bounded ranges. Do not guess tab names.
3. Read `references/sheet-contract.md` before changing sheet columns, status semantics, or row-processing logic.
4. Secrets live in Secret Manager (`sns-poster-credentials`), not in code, the sheet, or Apps Script.
5. Keep `Dispatcher.js` small and Apps Script compatible (V8; `SpreadsheetApp`, `UrlFetchApp`, `PropertiesService`, `ScriptApp`, `LockService`). Posting logic belongs in the job.
6. After edits, run `npm test`. Ask before network, deploy, or live-sheet actions.

## Google Sheet Grounding

The production spreadsheet has ID `1tv3WyINPLComoybseAXIu-SOJ98DQ2C0NbCxieQEW3c`, title `自動投稿スケジュール`, timezone `Asia/Tokyo`, and a tab named `config`. Columns are looked up by header name.

## Implementation Rules

- Rows are identified by the `id` column, never by row number. Re-find the row before every write.
- The only state is in the sheet: `status` plus one result cell per target. Do not add state elsewhere.
- Never retry a publish call (X create post, Instagram media_publish, the YouTube switch to public). If the outcome cannot be determined, write `unknown: …` and stop; a human resolves it. Uploads and polling may be retried.
- Write `publishing` to the result cell before a publish call and replace it afterwards.
- A target that already has a URL / `posted:<id>` is skipped on rerun; this is what makes retries safe.
- Targets are independent: one failing must not block the others.
- Target preparation runs in parallel threads. Sheet writes stay on the main thread.
- Avoid logging secrets, OAuth headers, access tokens, or signed URLs.

## Validation

- `npm test` (Node test for the dispatcher plan, Python unittest for the job; ffmpeg needed for media tests)
- `git diff --check`
- `npx clasp status` to inspect local/remote drift when clasp auth is available.

## Deployment Safety

- Do not run `clasp push`, create/delete Apps Script triggers, deploy the Cloud Run job, change secrets, or modify the live Google Sheet unless the user explicitly requests that action.
- Writing a row with a `datetime` and a checked target to the live sheet publishes a real post. Confirm text, targets, time, and media with the user first.
- Ask for approval before commands that require network access, Google auth, or deployment.
- In final answers, state whether changes were only local or also deployed.
