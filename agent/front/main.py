#!/usr/bin/env python3
"""LINE Webhook 的入口，跑在 Cloud Run：把 LINE 送來的請求原封不動轉給 VM 上的 Agent（agent/linebot.py）。

    AGENT_URL=http://10.10.0.2:8080/ python3 main.py      # Cloud Run 上由 Dockerfile 啟動，聽 $PORT
    python3 main.py --selftest

為什麼要有這一層：LINE 的 Webhook 要公開的 HTTPS 網址，但 VM 不對外開放（DESIGN.md §2）。
Cloud Run 提供網址和憑證，經由 VPC 連到 VM 的內部位址。

- body 一個位元組都不能動：簽章是對原始的 body 算的，由 VM 上的 Agent 驗（channel secret 只放在 VM）。
- 這裡只擋明顯不對的請求（沒有簽章、太大），其他都轉；VM 回什麼狀態碼就回什麼，連不上回 502。
- /liff 底下的 GET（訂閱的表單頁面和它要的門診清單）也轉給 VM，內容原樣回給瀏覽器。其他路徑的 GET 只回 200。
- 啟動時先等 VM 連得上再開始聽：Cloud Run 剛開一個新的執行個體時，VPC 的連線可能要等一下才通。
- ponytail: 沒有在這裡驗簽章。亂打的請求會一路送到 VM 才被擋掉；量大到有影響時，把 channel secret
  放進 Secret Manager，在這裡先驗一次。
"""
import os
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

AGENT = os.environ.get("AGENT_URL", "")
MAX_BODY = 1_000_000        # 同 linebot.py
WAIT = 60                   # 啟動時最多等 VM 幾秒


def forward(body, signature, url=None):
    """轉給 VM，回它的狀態碼；連不上回 502。"""
    req = urllib.request.Request(url or AGENT, body, {"Content-Type": "application/json", "x-line-signature": signature})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except OSError as e:
        print(f"連不上 Agent：{e}", flush=True)
        return 502


def fetch(path):
    """GET VM 上同一個路徑，回 (狀態碼, Content-Type, 內容)；連不上回 502。"""
    try:
        with urllib.request.urlopen(AGENT.rstrip("/") + path, timeout=8) as r:
            return r.status, r.headers.get("Content-Type", "text/plain"), r.read()
    except urllib.error.HTTPError as e:
        return e.code, "text/plain", b""
    except OSError as e:
        print(f"連不上 Agent：{e}", flush=True)
        return 502, "text/plain", b""


def reachable(url):
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            return r.status == 200
    except OSError:
        return False


class Hook(BaseHTTPRequestHandler):
    def answer(self, code, ctype="text/plain", body=b""):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/liff" or path.startswith("/liff/"):
            return self.answer(*fetch(path))
        self.answer(200)

    def do_POST(self):
        size, sig = int(self.headers.get("Content-Length") or 0), self.headers.get("x-line-signature")
        if not sig or not 0 < size <= MAX_BODY:
            return self.answer(400)
        self.answer(forward(self.rfile.read(size), sig))

    def log_message(self, *a):
        pass


def selftest():
    import threading
    got = []

    class Fake(BaseHTTPRequestHandler):                      # 假的 Agent：簽章是 good 才回 200
        def do_GET(self):
            Hook.answer(self, 200, "application/json; charset=utf-8", ('{"path": "%s"}' % self.path).encode())

        def do_POST(self):
            got.append((self.rfile.read(int(self.headers["Content-Length"])), self.headers["x-line-signature"]))
            Hook.answer(self, 200 if got[-1][1] == "good" else 403)

        log_message = Hook.log_message

    global AGENT
    servers = [ThreadingHTTPServer(("127.0.0.1", 0), h) for h in (Fake, Hook)]
    for s in servers:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    AGENT, front = (f"http://127.0.0.1:{s.server_address[1]}/" for s in servers)

    def post(body, sig):
        try:
            return urllib.request.urlopen(urllib.request.Request(front, body, {"x-line-signature": sig} if sig else {}), timeout=5).status
        except urllib.error.HTTPError as e:
            return e.code
        except OSError:                                      # 太大的請求：還沒傳完就被拒絕、斷線
            return 400

    body = '{"events":[],"x":"中文 \\u00e9"}'.encode()
    assert reachable(AGENT) and post(body, "good") == 200 and got == [(body, "good")]       # body 原封不動
    assert post(body, "bad") == 403 and post(body, None) == 400 and post(b"x" * (MAX_BODY + 1), "good") == 400 and len(got) == 2
    get = lambda path: urllib.request.urlopen(front.rstrip("/") + path, timeout=5)
    r = get("/liff/options?x=1")                             # 表單的請求：轉給 VM 同一個路徑，內容和 Content-Type 原樣回來
    assert r.read() == b'{"path": "/liff/options"}' and r.headers["Content-Type"].startswith("application/json")
    assert get("/liff/").read() == b'{"path": "/liff/"}' and get("/").read() == b"" and get("/other").read() == b""
    AGENT = "http://127.0.0.1:1/"                            # VM 連不上
    assert post(body, "good") == 502 and not reachable(AGENT) and fetch("/liff/")[0] == 502
    print("selftest OK")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
        sys.exit(0)
    if not AGENT:
        sys.exit("要設定環境變數 AGENT_URL，例如 http://10.10.0.2:8080/")
    t0 = time.time()
    while not reachable(AGENT) and time.time() - t0 < WAIT:
        time.sleep(2)
    print(f"Agent {'連得上' if reachable(AGENT) else '還連不上，先開始聽'}（等了 {time.time() - t0:.0f} 秒）", flush=True)
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Hook).serve_forever()
