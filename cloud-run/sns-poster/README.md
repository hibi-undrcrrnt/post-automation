# 投稿ジョブ（sns-poster）

予約シートの1行を、最初から最後まで通しで投稿する Cloud Run Job。
全体の仕組みとシートの列は [../../README.md](../../README.md) を参照。

## 流れ

1. Apps Script の `dispatch()`（`Dispatcher.js`、毎分）が、時刻の来た行に
   `id` を振り、`status` を `running` にして、`ROW_ID` を渡してこのジョブを起動する
2. 素材を1回だけ取得する（Drive または `gs://`）
3. 投稿先ごとの準備を並行に進める
   - X: 動画を変換 → 分割アップロード → X 側の処理待ち
   - Instagram の投稿: 動画はリール向けに変換（画像は JPEG 化）→ 非公開の
     Cloud Storage に置いて署名URLを発行 → コンテナ作成 → 処理待ち
   - ストーリーズ: 9:16 の枠へ余白付きで変換 → 同上
   - YouTube: 元の動画を変換せず「非公開」で上げる → YouTube 側の処理待ち
     （公開のときに「公開」へ切り替える。途中で失敗した動画は非公開のまま残る）
4. 予約時刻まで待つ
5. 投稿先の並び順に公開する。公開の直前に結果列へ `publishing` と書き、
   公開の後に URL か失敗理由へ書き換える
6. 全体の `status` / `error_log` / `post_date` を書く

途中経過はシートの結果列だけに持つ（`poster/pipeline.py` の冒頭を参照）。
公開の呼び出しは再試行しない。通信が途切れるなど結果を断定できないときは
`unknown` として残し、二重投稿を避ける。

## 構成

- `post_main.py` … 入口。環境変数の一覧は冒頭のコメント
- `poster/pipeline.py` … 1行ぶんの流れと判断（外部とのやり取りは引数で受け取る）
- `poster/x_api.py` / `poster/instagram_api.py` / `poster/youtube_api.py` … 各APIの呼び出し
- `poster/media.py` … 素材の取得・変換・署名URL
- `poster/sheet.py` … シートの読み書き（`id` で行を探す）
- `poster/credentials.py` … 鍵の読み込みと Instagram の鍵の自動更新
- `transformer/core.py` … ffmpeg による変換と検証

### 変換の仕様

- 動画は H.264 / AAC の MP4、画像は JPEG へ正規化する。タイムコード・チャプター・
  データトラックは除く
- X: 縦横比と向きを保ったまま 1080p 上限。0.5〜140秒、512MiB 以内
- ストーリーズ: 縦横比を保ったまま 9:16（1080×1920）へ余白付け。60秒以内
- リール: 9:16、CFR、最大 10Mbps、AAC 48kHz。3秒以上15分以内

## 初期構築

```bash
PROJECT_ID="hibi-452314"
REGION="asia-northeast1"
SERVICE_ACCOUNT_EMAIL="story-media-transformer@${PROJECT_ID}.iam.gserviceaccount.com"
BUCKET_NAME="${PROJECT_ID}-story-media"
SECRET_NAME="sns-poster-credentials"

gcloud services enable run.googleapis.com cloudbuild.googleapis.com \
  artifactregistry.googleapis.com drive.googleapis.com \
  sheets.googleapis.com secretmanager.googleapis.com \
  youtube.googleapis.com \
  --project="${PROJECT_ID}"

gcloud artifacts repositories create story-media \
  --repository-format=docker --location="${REGION}" --project="${PROJECT_ID}"

gcloud iam service-accounts create story-media-transformer --project="${PROJECT_ID}"

gcloud storage buckets create "gs://${BUCKET_NAME}" --location="${REGION}" \
  --uniform-bucket-level-access --project="${PROJECT_ID}"
gcloud storage buckets update "gs://${BUCKET_NAME}" --lifecycle-file=lifecycle.json
gcloud storage buckets update "gs://${BUCKET_NAME}" --clear-soft-delete

# バケットの読み書きと、署名URLの発行（鍵ファイルは作らない）
gcloud storage buckets add-iam-policy-binding "gs://${BUCKET_NAME}" \
  --member="serviceAccount:${SERVICE_ACCOUNT_EMAIL}" \
  --role="roles/storage.objectAdmin"
gcloud iam service-accounts add-iam-policy-binding "${SERVICE_ACCOUNT_EMAIL}" \
  --member="serviceAccount:${SERVICE_ACCOUNT_EMAIL}" \
  --role="roles/iam.serviceAccountTokenCreator" --project="${PROJECT_ID}"
```

サービスアカウントへ共有しておくもの:

- 予約シート（編集者）
- 素材を置く Drive のフォルダ（閲覧者以上）。共有されていないファイルは取得できない

バケットの保存期間（`lifecycle.json`）: 変換後のファイル（`posts/` など）は3日、
手元から上げた素材（`uploads/`）は90日で消える。

### 鍵

X・Instagram・YouTube の鍵は、1つのシークレットにJSONでまとめる。

```json
{
  "x": {
    "consumer_key": "...",
    "consumer_secret": "...",
    "access_token": "...",
    "access_token_secret": "..."
  },
  "instagram": { "access_token": "...", "refreshed_at": "2026-12-05T00:00:00+00:00" },
  "youtube": { "client_id": "...", "client_secret": "...", "refresh_token": "..." }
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
```

Instagram の長期トークンは60日で切れる。ジョブは起動のたびに、前回の更新から
7日以上たっていれば更新して保存し直す。Apps Script が1日1回 `REFRESH_ONLY=1` で
ジョブを起動するので、投稿がない期間も切れない。切れてしまった場合だけ、
Meta の開発者画面で発行し直してシークレットへ登録する。

#### YouTube の許可

`youtube` の欄は手で書かず、`tools/youtube_auth.py` に書かせる。最初に1回だけ行う。

1. YouTube Data API v3 を有効にする（上の `gcloud services enable` に含む）
2. [Google Auth Platform](https://console.cloud.google.com/auth/overview?project=hibi-452314)
   で同意画面を確かめる（なければ作る）。対象は「外部」、公開ステータスは
   **「本番環境」**にする。
   「テスト」のままだと鍵が7日で切れる。自分だけが使うので審査は要らない
3. [クライアント](https://console.cloud.google.com/auth/clients?project=hibi-452314)
   で「デスクトップ アプリ」の OAuth クライアントを作り、JSON をダウンロードする
4. 次を実行し、開いたブラウザで投稿するチャンネルを選んで許可する。
   「確認されていません」の警告は「詳細」から進む

```bash
python3 tools/youtube_auth.py <ダウンロードしたJSON> <チャンネルID>
```

保存したら、ダウンロードした JSON は消してよい。許可は、6か月使わないか、
Google アカウントの設定で取り消すと切れる。切れたら 4 をやり直す。

### Apps Script を動かすユーザーの権限

`dispatch` のトリガーを作ったユーザーが、このジョブを環境変数の上書き付きで
起動できること（`roles/run.jobsExecutorWithOverrides`。プロジェクトのオーナーなら不要）。
Apps Script は、このジョブと同じ Google Cloud プロジェクトにひも付けておく。

## 更新

```bash
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/story-media/transformer:poster-$(git rev-parse --short HEAD)"

gcloud builds submit --tag="${IMAGE}" --project="${PROJECT_ID}"

gcloud run jobs deploy sns-poster \
  --image="${IMAGE}" --region="${REGION}" --project="${PROJECT_ID}" \
  --command=python --args=post_main.py \
  --service-account="${SERVICE_ACCOUNT_EMAIL}" \
  --cpu=4 --memory=4Gi --task-timeout=45m --max-retries=0 \
  --set-env-vars="SPREADSHEET_ID=<シートのID>,SHEET_NAME=config,OUTPUT_BUCKET=${BUCKET_NAME},SERVICE_ACCOUNT_EMAIL=${SERVICE_ACCOUNT_EMAIL},SNS_CREDENTIALS_SECRET=projects/${PROJECT_ID}/secrets/${SECRET_NAME}" \
  --set-secrets="SNS_CREDENTIALS=${SECRET_NAME}:latest"
```

`--max-retries=0` は二重投稿を避けるためである。戻せるよう、イメージには
コミットごとのタグを付ける。

## 手元から1行を今すぐ出す

シートの行に `id` を書き、`status` を `running` にしてから実行する。
`datetime` が空なら、準備が済みしだい公開する。

```bash
gcloud run jobs execute sns-poster --region="${REGION}" --project="${PROJECT_ID}" \
  --update-env-vars="ROW_ID=<行のid>"
```

## ログ

```bash
gcloud logging read \
  'resource.type="cloud_run_job" AND resource.labels.job_name="sns-poster"' \
  --project="${PROJECT_ID}" --freshness=30m --limit=40 \
  --format='value(timestamp,textPayload)'
```

## テスト

```bash
python3 -m unittest discover -s tests -v
```
