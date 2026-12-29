#!/usr/bin/env python3
"""YouTube への投稿を1回だけ許可し、鍵を Secret Manager へ保存する。

使い方:
    python3 tools/youtube_auth.py <OAuthクライアントのJSON> <チャンネルID>

ブラウザが開くので、投稿したいチャンネルを選んで許可する。許可したチャンネルが
<チャンネルID> と違うときは保存しない。鍵は画面に出さない。
gcloud にログイン済みであること。標準ライブラリだけで動く。
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

PROJECT_ID = "hibi-452314"
SECRET_NAME = "sns-poster-credentials"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true"
# アップロード・状態の確認・公開への切り替えに使う。
SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"


def call_json(request: urllib.request.Request) -> dict:
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:500]
        raise SystemExit(f"Google の応答がエラーでした ({error.code}): {detail}")


def load_client(path: str) -> dict:
    with open(path, encoding="utf-8") as source:
        client = json.load(source).get("installed")
    if not client:
        raise SystemExit(
            "「デスクトップ アプリ」のOAuthクライアントのJSONを渡してください。"
        )
    return client


def receive_code(client: dict) -> tuple[str, str, str]:
    """ブラウザで許可してもらい、(code, redirect_uri, verifier) を返す。"""
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    received: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            query = dict(
                urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query)
            )
            matched = query.get("state") == state
            if matched:
                received.update(query)
            self.send_response(200 if matched else 404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            if matched:
                self.wfile.write("受け取りました。ターミナルに戻ってください。".encode())

        def log_message(self, *args) -> None:
            pass  # URL に許可コードが入るので、何も出さない

    server = HTTPServer(("127.0.0.1", 0), Handler)
    redirect_uri = f"http://127.0.0.1:{server.server_port}"
    url = AUTH_URL + "?" + urllib.parse.urlencode(
        {
            "client_id": client["client_id"],
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": SCOPE,
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    print("ブラウザで次のURLを開いて、投稿するチャンネルを選んで許可してください:\n")
    print(url + "\n", flush=True)
    webbrowser.open(url)
    while "code" not in received and "error" not in received:
        server.handle_request()
    server.server_close()
    if "error" in received:
        raise SystemExit(f"許可されませんでした: {received['error']}")
    return received["code"], redirect_uri, verifier


def exchange(client: dict, code: str, redirect_uri: str, verifier: str) -> dict:
    tokens = call_json(
        urllib.request.Request(
            TOKEN_URL,
            data=urllib.parse.urlencode(
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": client["client_id"],
                    "client_secret": client["client_secret"],
                    "redirect_uri": redirect_uri,
                    "code_verifier": verifier,
                }
            ).encode(),
        )
    )
    if not tokens.get("refresh_token"):
        raise SystemExit("更新用の鍵を受け取れませんでした。もう一度実行してください。")
    if SCOPE not in str(tokens.get("scope") or "").split():
        raise SystemExit("YouTube の許可にチェックが入っていません。もう一度実行してください。")
    return tokens


def check_channel(access_token: str, expected_id: str) -> str:
    result = call_json(
        urllib.request.Request(
            CHANNELS_URL, headers={"Authorization": f"Bearer {access_token}"}
        )
    )
    channels = {
        item["id"]: item["snippet"]["title"] for item in result.get("items") or []
    }
    if expected_id not in channels:
        names = "、".join(channels.values()) or "なし"
        raise SystemExit(
            f"許可したチャンネルが違います（{names}）。保存していません。"
            "もう一度実行して、投稿するチャンネルを選んでください。"
        )
    return channels[expected_id]


def gcloud(*args: str, stdin: str | None = None) -> str:
    done = subprocess.run(
        ["gcloud", *args, f"--project={PROJECT_ID}"],
        input=stdin,
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        raise SystemExit(f"gcloud が失敗しました: {done.stderr.strip()[-800:]}")
    return done.stdout


def save(client: dict, refresh_token: str) -> None:
    current = json.loads(
        gcloud("secrets", "versions", "access", "latest", f"--secret={SECRET_NAME}")
    )
    current["youtube"] = {
        "client_id": client["client_id"],
        "client_secret": client["client_secret"],
        "refresh_token": refresh_token,
    }
    gcloud(
        "secrets",
        "versions",
        "add",
        SECRET_NAME,
        "--data-file=-",
        stdin=json.dumps(current, ensure_ascii=False),
    )


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    client = load_client(sys.argv[1])
    tokens = exchange(client, *receive_code(client))
    title = check_channel(tokens["access_token"], sys.argv[2])
    save(client, tokens["refresh_token"])
    print(f"「{title}」へ投稿できるようにしました。")


if __name__ == "__main__":
    main()
