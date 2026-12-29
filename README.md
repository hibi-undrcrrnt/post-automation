# post-automation

予約シートに1行書くと、X・Instagram（投稿・ストーリーズ）・YouTube へ出す仕組み。

```
予約シート ──(毎分)── Apps Script: dispatch() ──起動──▶ Cloud Run Job: sns-poster
   ▲                                                        │ 素材の取得・変換
   └──────────── 結果（URL / 失敗理由）を書き戻す ◀─────────┘ アップロード・公開
```

- `Dispatcher.js` … Apps Script。毎分シートを見て、時刻の来た行に `id` を振り、
  `status` を `running` にして投稿ジョブを起動する。投稿そのものは行わない
- `cloud-run/sns-poster/` … 投稿ジョブ。1行を最初から最後まで通しで処理する。
  配備の手順は [cloud-run/sns-poster/README.md](cloud-run/sns-poster/README.md)
- `appsscript.json` / `.clasp.json` … Apps Script の設定（`.clasp.json` は git に入れない）

## 予約シート

スプレッドシート `自動投稿スケジュール` のタブ `config`。時間帯は Asia/Tokyo。

| 列 | 見出し | 内容 |
| --- | --- | --- |
| A | `datetime` | 出す日時。空の行は出ない |
| B | `text` | 文面 |
| C | `image` | 画像（Drive のURL、または `gs://バケット/オブジェクト`）。複数枚はセル内で改行して1行に1つ、出す順に書く。X は4枚、Instagram は10枚、ストーリーズは1枚まで。Instagram は全部が1枚目の縦横比で切られる |
| D | `video` | 動画（同上） |
| E | `status` | 空＝未処理 / `running` / `posted` / `partial` / `error` / `unknown` |
| F | `post_date` | 出た日時 |
| G | `x_post` | X に出す（チェックボックス） |
| H | `instagram_post` | Instagram の投稿に出す（動画はリール、画像はフィード） |
| I | `instagram_stories` | ストーリーズに出す |
| J | `error_log` | 失敗の内容 |
| K | `id` | 行の識別子。起動役が振る。行の特定は行番号ではなくこれで行う |
| L〜N | `x_result` / `instagram_post_result` / `instagram_stories_result` | 投稿先ごとの結果 |
| O | `youtube_post` | YouTube に公開で出す（動画のみ。縦か正方形で3分以内ならショートになる） |
| P | `youtube_title` | YouTube の題名。空なら `text` の1行目の、最初の `#` より前。説明文は `text` 全体 |
| Q | `youtube_result` | YouTube の結果 |

列は見出しの名前で引くので、並べ替えや挿入をしてよい。

### 動き

- 時刻が来た行を起動する。画像・動画のある行は5分前に起動し、準備を済ませてから
  予約時刻に公開する。YouTube に出す行は、上げたあとの処理を待つため15分前に起動する
- 予約時刻を24時間以上過ぎた行は出さずに `error` にする
- 60分たっても `running` のままの行は `error` にする

### 結果列

| 値 | 意味 |
| --- | --- |
| 空 | まだ出していない |
| `publishing` | 公開の呼び出しを始めた（終われば必ず書き換わる） |
| `https://…` / `posted:<id>` | 投稿済み |
| `error: …` | 投稿されていない失敗 |
| `unknown: …` | 投稿されたか不明。人が確かめるまで仕組みは触らない |

失敗した投稿先だけ出し直すには、`datetime` を今の時刻に直して `status` を空に戻す。
投稿済みの投稿先は飛ばされるので、二重には出ない。`unknown` は、実際に出たかを
確かめてから、結果列を URL（出ていた）か空（出ていなかった）に直す。

## 止める・動かす

Apps Script エディタで実行する。

- `stopDispatcher()` … 起動役を止める（予約は時刻が来ても出なくなる）
- `switchToDispatcher()` … `dispatch` を毎分動かす

## テスト

```bash
npm test
```

Python 側は `cloud-run/sns-poster/requirements.txt` の依存と ffmpeg が要る。

## 反映

- Apps Script: `npx clasp push`
- 投稿ジョブ: [cloud-run/sns-poster/README.md](cloud-run/sns-poster/README.md) の「更新」
