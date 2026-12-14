#!/usr/bin/env python3
"""get_drive_token.py - 最初に1回だけ、自宅PC（またはPi 5）で実行して refresh_token を作る。

使い方:
  python3 get_drive_token.py client_secret_xxx.json drive_oauth.json
  → ブラウザが開くのでGoogleにサインインして許可 → drive_oauth.json ができる
  → それを Pi Zero の /home/pi/cariot/secrets/drive_oauth.json にコピー（chmod 600）

要求する権限は drive.file のみ（このアプリが作ったファイルだけ）。
drive_oauth.json は秘密情報。GitHub・チャットに貼らないこと。
"""
import http.server
import json
import secrets
import sys
import threading
import urllib.parse
import urllib.request
import webbrowser

SCOPE = "https://www.googleapis.com/auth/drive.file"


def main(client_file, out_file):
    c = json.load(open(client_file))
    c = c.get("installed") or c.get("web") or c
    port = 8765
    redirect = f"http://127.0.0.1:{port}/"
    state = secrets.token_urlsafe(16)
    got = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if q.get("state", [""])[0] == state and "code" in q:
                got["code"] = q["code"][0]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write("完了しました。このタブは閉じてOKです。".encode())

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.handle_request, daemon=True).start()
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": c["client_id"], "redirect_uri": redirect, "response_type": "code",
        "scope": SCOPE, "access_type": "offline", "prompt": "consent", "state": state})
    print("ブラウザで開きます:\n" + url)
    webbrowser.open(url)
    while "code" not in got:
        threading.Event().wait(0.5)
    body = urllib.parse.urlencode({
        "code": got["code"], "client_id": c["client_id"], "client_secret": c["client_secret"],
        "redirect_uri": redirect, "grant_type": "authorization_code"}).encode()
    tok = json.loads(urllib.request.urlopen("https://oauth2.googleapis.com/token", body).read())
    out = {"client_id": c["client_id"], "client_secret": c["client_secret"],
           "refresh_token": tok["refresh_token"]}
    with open(out_file, "w") as f:
        json.dump(out, f)
    print("保存しました:", out_file)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
