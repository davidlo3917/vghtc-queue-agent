#!/usr/bin/env python3
"""Rich Menu：聊天室下方固定的按鈕，按了就送出跟打字一樣的文字（訂閱、查詢、我到了、已叫到、取消、說明）。

    python3 agent/richmenu.py apply      # 建立選單、上傳 agent/richmenu.png、設成所有人的預設；之前用這支程式建的舊選單刪掉
    python3 agent/richmenu.py draw       # 重畫 agent/richmenu.png（要 Pillow；只有改按鈕時才需要）
    python3 agent/richmenu.py --selftest

apply 從專案根目錄的 .env 讀 LINE_CHANNEL_ACCESS_TOKEN（同 deploy.sh），不會把它印出來。
.env 裡有 LIFF_ID 的話，「訂閱」那一格改成開表單（agent/liff.html）；沒有就跟其他按鈕一樣送出文字，走對話的方式。
使用者要重新進聊天室才會看到新的選單，最多慢一分鐘。圖片一旦上傳就不能換，所以改圖是建一個新的選單。
在 LINE Official Account Manager 設的選單優先順序比這裡低，兩邊都設的話會顯示這一個。
"""
import json
import os
import sys
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PNG = os.path.join(HERE, "richmenu.png")
NAME = "vghtc-queue-agent"
W, H, COLS = 2500, 843, 3                       # 小尺寸的選單（寬 2500、高 843），兩列三欄
BUTTONS = (("訂閱", "設定出門提醒", "#06C755"), ("查詢", "看現在叫到幾號", "#2F5D8A"), ("我到了", "到診間後按", "#2F5D8A"),
           ("已叫到", "看完診後按", "#2F5D8A"), ("取消", "取消提醒", "#5F6B76"), ("說明", "怎麼用", "#5F6B76"))


def menu(liff_id=""):
    """LINE 的 rich menu 物件。每個按鈕送出它自己的文字；liff_id 給了，「訂閱」改成開表單。"""
    rows = -(-len(BUTTONS) // COLS)
    w, h = W // COLS, H // rows
    act = lambda text: ({"type": "uri", "label": text, "uri": "https://liff.line.me/" + liff_id} if liff_id and text == "訂閱"
                        else {"type": "message", "label": text, "text": text})
    return {"size": {"width": W, "height": H}, "selected": True, "name": NAME, "chatBarText": "選單",
            "areas": [{"bounds": {"x": (i % COLS) * w, "y": (i // COLS) * h, "width": w, "height": h}, "action": act(text)}
                      for i, (text, _, _) in enumerate(BUTTONS)]}


def draw():
    from PIL import Image, ImageDraw, ImageFont
    font = next(p for p in ("/System/Library/Fonts/STHeiti Medium.ttc", "/System/Library/Fonts/Hiragino Sans GB.ttc",
                            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc") if os.path.exists(p))
    big, small = ImageFont.truetype(font, 150), ImageFont.truetype(font, 64)
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    for a, (text, hint, color) in zip(menu()["areas"], BUTTONS):
        b = a["bounds"]
        d.rectangle([b["x"] + 6, b["y"] + 6, b["x"] + b["width"] - 6, b["y"] + b["height"] - 6], fill=color)
        cx = b["x"] + b["width"] / 2
        d.text((cx, b["y"] + b["height"] * 0.42), text, font=big, fill="white", anchor="mm")
        d.text((cx, b["y"] + b["height"] * 0.78), hint, font=small, fill="#E8EEF3", anchor="mm")
    img.save(PNG, optimize=True)
    print(f"畫好了 {PNG}（{os.path.getsize(PNG) // 1024} KB，上限 1024 KB）")


def env(key):
    """專案根目錄 .env 裡的一個值；沒有回空字串。"""
    with open(os.path.join(HERE, "..", ".env"), encoding="utf-8") as fh:
        for line in fh:
            if line.startswith(key + "="):
                return line.strip().split("=", 1)[1]
    return ""


def call(tok, method, url, body=None, ctype="application/json"):
    """回 (狀態碼, 解開的 JSON)。"""
    data = json.dumps(body).encode() if isinstance(body, dict) else body
    req = urllib.request.Request(url, data, {"Authorization": "Bearer " + tok, "Content-Type": ctype}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {"error": e.read()[:300].decode(errors="replace")}


def apply():
    tok, api, m = env("LINE_CHANNEL_ACCESS_TOKEN"), "https://api.line.me/v2/bot/", menu(env("LIFF_ID"))
    if not tok:
        raise SystemExit("專案根目錄的 .env 還沒填 LINE_CHANNEL_ACCESS_TOKEN。")
    with open(PNG, "rb") as fh:
        png = fh.read()

    def must(what, got):
        if got[0] != 200:
            raise SystemExit(f"{what}失敗：{got[0]} {got[1]}")
        return got[1]

    must("檢查選單", call(tok, "POST", api + "richmenu/validate", m))
    new = must("建立選單", call(tok, "POST", api + "richmenu", m))["richMenuId"]
    must("上傳圖片", call(tok, "POST", f"https://api-data.line.me/v2/bot/richmenu/{new}/content", png, "image/png"))
    must("設成預設", call(tok, "POST", api + f"user/all/richmenu/{new}"))
    old = [m["richMenuId"] for m in must("列出選單", call(tok, "GET", api + "richmenu/list")).get("richmenus", [])
           if m["name"] == NAME and m["richMenuId"] != new]
    for i in old:                                            # 只刪這支程式以前建的
        call(tok, "DELETE", api + "richmenu/" + i)
    how = "開表單" if m["areas"][0]["action"]["type"] == "uri" else "走對話（.env 沒有 LIFF_ID）"
    print(f"選單設好了（{len(BUTTONS)} 個按鈕，「訂閱」{how}），刪掉 {len(old)} 個舊的。重新進聊天室就會看到，最多慢一分鐘。")


def selftest():
    m = menu()
    assert len(m["areas"]) == 6 and len(m["chatBarText"]) <= 14 and W / H >= 1.45 and 800 <= W <= 2500 and H >= 250
    b = [a["bounds"] for a in m["areas"]]
    assert (b[0]["x"], b[0]["y"]) == (0, 0) and (b[5]["x"], b[5]["y"]) == (2 * (W // 3), H // 2)
    assert all(x["x"] + x["width"] <= W and x["y"] + x["height"] <= H for x in b)                 # 按鈕都在圖裡面、互不重疊
    assert len({(x["x"], x["y"]) for x in b}) == 6
    assert [a["action"]["text"] for a in m["areas"]] == ["訂閱", "查詢", "我到了", "已叫到", "取消", "說明"]
    acts = [a["action"] for a in menu("1234-abcd")["areas"]]                                      # 有 LIFF_ID：只有「訂閱」改成開表單
    assert acts[0] == {"type": "uri", "label": "訂閱", "uri": "https://liff.line.me/1234-abcd"} and all(a["type"] == "message" for a in acts[1:])
    if os.path.exists(PNG):                                  # 圖的大小要和選單一樣，檔案不能超過 1 MB
        with open(PNG, "rb") as fh:
            head = fh.read(24)
        assert head[:8] == b"\x89PNG\r\n\x1a\n" and (int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")) == (W, H)
        assert os.path.getsize(PNG) <= 1_000_000
    print("selftest OK")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    {"apply": apply, "draw": draw, "--selftest": selftest}.get(cmd, lambda: sys.exit(__doc__))()
