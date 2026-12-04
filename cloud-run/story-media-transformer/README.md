# Social Media Transformer

Google Driveの画像・動画をInstagram Stories、Reels、または
X用の配信形式へ変換するCloud Run Jobです。

## 処理内容

- Drive APIで非公開ファイルを取得
- FFmpegで縦横比を維持したまま9:16へ余白付け
- 画像はJPEG、動画はH.264/AAC MP4へ正規化
- 動画のタイムコード・チャプター・データトラックを除去
- 非公開Cloud Storageへ保存
- V4署名URLと変換結果JSONを生成
- Storiesは60秒以内、Reelsは3秒以上15分以内を検証
- Reels動画はCFR、最大10Mbps、AAC 48kHz/2ch/128kbpsへ正規化
- X動画は縦横比と向きを保ったまま1080p上限へ変換
- X動画はH.264 High、YUV420p、AAC-LC、CFR、closed GOPへ正規化
- Xは0.5〜140秒、512MiB以内を検証
- 同じ`MEDIA_JOB_ID`の再実行では既存出力を再利用

## 必要なAPI

- Cloud Run Admin API
- Cloud Build API
- Artifact Registry API
- Cloud Storage API
- IAM Service Account Credentials API
- Google Drive API

## 必要な変数

以下は例である。実際の値へ置き換えること。

```bash
PROJECT_ID="your-project-id"
REGION="asia-northeast1"
JOB_NAME="story-media-transformer"
BUCKET_NAME="${PROJECT_ID}-story-media"
SERVICE_ACCOUNT_NAME="story-media-transformer"
SERVICE_ACCOUNT_EMAIL="${SERVICE_ACCOUNT_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/story-media/transformer:latest"
APPS_SCRIPT_USER="user@example.com"
```

## 初期構築

### 1. APIを有効化

```bash
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  storage.googleapis.com \
  iamcredentials.googleapis.com \
  drive.googleapis.com \
  --project="${PROJECT_ID}"
```

### 2. Artifact Registryを作成

```bash
gcloud artifacts repositories create story-media \
  --repository-format=docker \
  --location="${REGION}" \
  --project="${PROJECT_ID}"
```

### 3. サービスアカウントとGCSバケットを作成

```bash
gcloud iam service-accounts create "${SERVICE_ACCOUNT_NAME}" \
  --display-name="Instagram Stories media transformer" \
  --project="${PROJECT_ID}"

gcloud storage buckets create "gs://${BUCKET_NAME}" \
  --location="${REGION}" \
  --uniform-bucket-level-access \
  --project="${PROJECT_ID}"

gcloud storage buckets update "gs://${BUCKET_NAME}" \
  --lifecycle-file=lifecycle.json

# 3日だけ保持する一時変換データのため、復元期間は設けない
gcloud storage buckets update "gs://${BUCKET_NAME}" \
  --clear-soft-delete
```

### 4. Cloud Runサービスアカウントへ権限を付与

出力バケットへ読み書きできるようにする。

```bash
gcloud storage buckets add-iam-policy-binding "gs://${BUCKET_NAME}" \
  --member="serviceAccount:${SERVICE_ACCOUNT_EMAIL}" \
  --role="roles/storage.objectAdmin"
```

V4署名URLを生成するため、サービスアカウント自身へ
`iam.serviceAccounts.signBlob`を許可する。

```bash
gcloud iam service-accounts add-iam-policy-binding \
  "${SERVICE_ACCOUNT_EMAIL}" \
  --member="serviceAccount:${SERVICE_ACCOUNT_EMAIL}" \
  --role="roles/iam.serviceAccountTokenCreator" \
  --project="${PROJECT_ID}"
```

サービスアカウント鍵ファイルは作成しない。

### 5. Drive入力フォルダを共有

Stories素材を置くGoogle Driveフォルダを
`SERVICE_ACCOUNT_EMAIL`へ閲覧者として共有する。

フォルダ外のファイルはCloud Run Jobから取得できないため、
入力素材は必ずこのフォルダ内へ置く。

### 6. コンテナをビルド

このディレクトリで実行する。

```bash
gcloud builds submit \
  --tag="${IMAGE}" \
  --project="${PROJECT_ID}"
```

### 7. Cloud Run Jobを作成

最大1GBの入力と変換中の出力を同時に保持できるよう、4GiBを割り当てる。

```bash
gcloud run jobs deploy "${JOB_NAME}" \
  --image="${IMAGE}" \
  --region="${REGION}" \
  --service-account="${SERVICE_ACCOUNT_EMAIL}" \
  --cpu=2 \
  --memory=4Gi \
  --task-timeout=15m \
  --max-retries=2 \
  --set-env-vars="SERVICE_ACCOUNT_EMAIL=${SERVICE_ACCOUNT_EMAIL},SIGNED_URL_HOURS=30" \
  --project="${PROJECT_ID}"
```

## Apps Script実行ユーザーのIAM

Apps Scriptのインストール型トリガーを作成するユーザーへ、
次の権限を付与する。

- Cloud Run Jobs Executor With Overrides
- Cloud Run Viewer
- 対象バケットのStorage Object Viewer

```bash
gcloud run jobs add-iam-policy-binding "${JOB_NAME}" \
  --region="${REGION}" \
  --member="user:${APPS_SCRIPT_USER}" \
  --role="roles/run.jobsExecutorWithOverrides" \
  --project="${PROJECT_ID}"

gcloud run jobs add-iam-policy-binding "${JOB_NAME}" \
  --region="${REGION}" \
  --member="user:${APPS_SCRIPT_USER}" \
  --role="roles/run.viewer" \
  --project="${PROJECT_ID}"

gcloud storage buckets add-iam-policy-binding "gs://${BUCKET_NAME}" \
  --member="user:${APPS_SCRIPT_USER}" \
  --role="roles/storage.objectViewer"
```

Apps Scriptは標準Google Cloudプロジェクトへ切り替え、
このCloud Run Jobと同じプロジェクトを利用する。

## Apps Script Properties

```text
STORY_TRANSFORM_MODE=legacy
STORY_TRANSFORM_PROJECT_ID=<PROJECT_ID>
STORY_TRANSFORM_REGION=asia-northeast1
STORY_TRANSFORM_JOB_NAME=story-media-transformer
STORY_TRANSFORM_BUCKET=<BUCKET_NAME>
STORY_TRANSFORM_BACKGROUND_COLOR=000000
STORY_TRANSFORM_LEAD_MINUTES=120
STORY_TRANSFORM_MAX_DELAY_MINUTES=30
```

`STORY_TRANSFORM_MODE`は次の3値を使用する。

- `legacy`: 従来どおり未変換で投稿する
- `enforce`: Storiesを必ず変換し、失敗時は投稿しない
- `pause`: Stories投稿を停止し、予約時刻に到達した対象行を`error`にする

Cloud RunとIAMの確認が完了するまでは`legacy`にしておく。
緊急停止時は`false`へ戻さず`pause`へ変更する。

Reels用の並行Jobでは次を使用する。

```text
REEL_TRANSFORM_MODE=legacy
REEL_TRANSFORM_PROJECT_ID=<PROJECT_ID>
REEL_TRANSFORM_REGION=asia-northeast1
REEL_TRANSFORM_JOB_NAME=instagram-reel-transformer
REEL_TRANSFORM_BUCKET=<BUCKET_NAME>
REEL_TRANSFORM_BACKGROUND_COLOR=000000
REEL_TRANSFORM_LEAD_MINUTES=120
REEL_TRANSFORM_MAX_DELAY_MINUTES=30
```

Jobの固定環境変数へ`MEDIA_TARGET=reels`を設定し、Apps Scriptの
実行overrideでは`MEDIA_JOB_ID`、Drive revision、GCS出力先を渡す。

X用の並行Jobでは次を使用する。

```text
X_TRANSFORM_MODE=enforce
X_TRANSFORM_JOB_NAME=x-video-transformer
MEDIA_TARGET=x
```

`checkAndPost`は予約時刻の120分前からX動画を事前変換する。
変換後の非公開GCSオブジェクトは署名URLのRangeリクエストで
5MiBずつXへチャンク送信される。署名URLはシートやログに出力しない。

X変換の緊急停止は`pauseXVideoTransformForHibi()`、変換を外す場合は
`useLegacyXVideoTransformForHibi()`、再開は`enableXVideoTransformForHibi()`を実行する。

設定後、Apps Scriptエディタから以下を順番に実行する。

1. `configureStoriesTransformForHibi()`で`legacy`設定と接続を確認
2. `prepareInstagramStoryFromSheetRow(rowNumber)`で変換だけを確認
3. `enableStoriesTransformForHibi()`で有効化
4. `createStoriesTransformTrigger()`
5. 横長画像のテスト予約
6. 横長動画のテスト予約

緊急停止は`pauseStoriesTransformForHibi()`、
従来動作へ戻す場合は`useLegacyStoriesTransformForHibi()`を使用する。

シート行を手動で進める場合は、
`postPreparedInstagramStoryFromSheetRow(rowNumber)`を繰り返し実行する。
初回は変換ジョブを開始し、変換完了後の実行でStoriesを投稿する。

`prepareInstagramStoryFromSheetRow(rowNumber)`は投稿を行わず、
過去・将来の予約日時ではなく実行時刻を基準に変換だけを検証する。

hibi環境では`verifyStoriesTransformForHibi()`を実行すると、
画像の行3と横長動画の行5をまとめて投稿なしで準備する。
非同期処理のため、両方の`completed`が`true`になるまで同じ関数を
数回実行する。ログには状態とGCSオブジェクト名だけを出し、
署名URLは出力しない。

## Cloud Run Jobの実行時環境変数

Apps Scriptが実行ごとに次を上書きする。

```text
STORY_JOB_ID
DRIVE_FILE_ID
EXPECTED_SOURCE_MODIFIED_TIME
EXPECTED_SOURCE_SIZE
EXPECTED_SOURCE_MD5
MEDIA_KIND
BACKGROUND_COLOR
OUTPUT_BUCKET
OUTPUT_PREFIX
RESULT_OBJECT
```

静的設定としてJobへ設定する。

```text
SERVICE_ACCOUNT_EMAIL
SIGNED_URL_HOURS
```

## ローカルテスト

```bash
python3 -m unittest discover -s tests -v
```

FFmpegを含むコンテナの動作確認は、実ファイル用の環境変数と
Google Application Default Credentialsが必要になる。

## 更新

コード変更時は新しいイメージタグでビルドし、Cloud Run Jobを更新する。
ロールバックできるよう、`latest`だけでなくGit SHAタグも保持する。

---

# 投稿ジョブ（sns-poster）

同じイメージに入っている `post_main.py` は、シートの1行を最初から最後まで
通しで投稿する Cloud Run Job の入口である。上の変換ジョブ群を置き換える。

## 流れ

1. Apps Script の `dispatch()`（`Dispatcher.js`、毎分）が、時刻の来た行に
   `id` を振り、`status` を `running` にしてこのジョブを起動する
2. ジョブが素材を取得（Drive または `gs://`）→ 投稿先ごとに変換 →
   X へアップロード / Instagram のコンテナ作成 → 予約時刻まで待つ → 公開
3. 投稿先ごとの結果（URL か失敗理由）と全体の `status` をシートへ書く

途中経過はシートの結果列だけに持つ（`poster/pipeline.py` の冒頭を参照）。
失敗した投稿先だけ出し直すには、その行の `status` を空に戻す。

## 配備

```bash
PROJECT_ID="hibi-452314"
REGION="asia-northeast1"
SERVICE_ACCOUNT_EMAIL="story-media-transformer@${PROJECT_ID}.iam.gserviceaccount.com"
BUCKET_NAME="${PROJECT_ID}-story-media"
SECRET_NAME="sns-poster-credentials"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/story-media/transformer:poster-$(git rev-parse --short HEAD)"

gcloud services enable sheets.googleapis.com secretmanager.googleapis.com \
  --project="${PROJECT_ID}"
```

鍵は1つのシークレットにJSONでまとめる。

```json
{
  "x": {
    "consumer_key": "...",
    "consumer_secret": "...",
    "access_token": "...",
    "access_token_secret": "..."
  },
  "instagram": { "access_token": "..." }
}
```

```bash
gcloud secrets create "${SECRET_NAME}" --replication-policy=automatic \
  --project="${PROJECT_ID}"
gcloud secrets versions add "${SECRET_NAME}" --data-file=- \
  --project="${PROJECT_ID}"   # 上のJSONを標準入力から渡す

# 読み取りと、Instagramの鍵を自動更新するための版の追加・破棄
for ROLE in roles/secretmanager.secretAccessor \
            roles/secretmanager.secretVersionManager; do
  gcloud secrets add-iam-policy-binding "${SECRET_NAME}" \
    --member="serviceAccount:${SERVICE_ACCOUNT_EMAIL}" --role="${ROLE}" \
    --project="${PROJECT_ID}"
done

gcloud builds submit --tag="${IMAGE}" --project="${PROJECT_ID}"

gcloud run jobs deploy sns-poster \
  --image="${IMAGE}" --region="${REGION}" --project="${PROJECT_ID}" \
  --command=python --args=post_main.py \
  --service-account="${SERVICE_ACCOUNT_EMAIL}" \
  --cpu=2 --memory=4Gi --task-timeout=45m --max-retries=0 \
  --set-env-vars="SPREADSHEET_ID=<シートのID>,SHEET_NAME=config,OUTPUT_BUCKET=${BUCKET_NAME},SERVICE_ACCOUNT_EMAIL=${SERVICE_ACCOUNT_EMAIL},SNS_CREDENTIALS_SECRET=projects/${PROJECT_ID}/secrets/${SECRET_NAME}" \
  --set-secrets="SNS_CREDENTIALS=${SECRET_NAME}:latest"

gcloud storage buckets update "gs://${BUCKET_NAME}" --lifecycle-file=lifecycle.json
```

`--max-retries=0` は二重投稿を避けるためである。予約シートはサービス
アカウントへ編集者として共有しておく。

## 手元から1行を今すぐ出す

シートの行に `id` を書き、`status` を `running` にしてから実行する。

```bash
gcloud run jobs execute sns-poster --region="${REGION}" --project="${PROJECT_ID}" \
  --update-env-vars="ROW_ID=<行のid>"
```

## Instagramの鍵

長期トークンは60日で切れる。ジョブは起動のたびに、前回の更新から7日以上
たっていれば更新して保存し直す。Apps Script が1日1回 `REFRESH_ONLY=1` で
ジョブを起動するので、投稿がない期間も切れない。切れてしまった場合だけ、
Meta の開発者画面で発行し直してシークレットへ登録する。

## 切り替え

Apps Script エディタで `switchToDispatcher()` を実行すると、旧来の定時処理
（`checkAndPost` / `prepareStories` / `prepareInstagramReels`）を止めて
`dispatch` を毎分動かす。止めるときは `stopDispatcher()`。
