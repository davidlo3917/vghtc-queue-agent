#!/usr/bin/env python3
"""Rich Menu：聊天室下方固定的按鈕，按了就送出跟打字一樣的文字（訂閱、查詢、我到了、已叫到、取消、說明）。

    python3 agent/richmenu.py apply      # 建立選單、上傳 agent/richmenu.png、設成所有人的預設；之前用這支程式建的舊選單刪掉
    python3 agent/richmenu.py draw       # 重畫 agent/richmenu.png（要 rsvg-convert：brew install librsvg；只有改按鈕或樣子時才需要）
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
# (按鈕的字, 說明, 顏色)。第一個是主要的動作；其他的顏色只用在圖示上（淡色的圓底是同一個顏色調淡）
BUTTONS = (("訂閱", "設定出門提醒", "#06C755"), ("查詢", "看現在叫到幾號", "#2F5D8A"), ("我到了", "到診間後按", "#B26A00"),
           ("已叫到", "看完診後按", "#0B8A43"), ("取消", "取消提醒", "#C4432F"), ("說明", "怎麼用", "#5F6B76"))


def menu(liff_id=""):
    """LINE 的 rich menu 物件。每個按鈕送出它自己的文字；liff_id 給了，「訂閱」改成開表單。"""
    rows = -(-len(BUTTONS) // COLS)
    w, h = W // COLS, H // rows
    act = lambda text: ({"type": "uri", "label": text, "uri": "https://liff.line.me/" + liff_id} if liff_id and text == "訂閱"
                        else {"type": "message", "label": text, "text": text})
    return {"size": {"width": W, "height": H}, "selected": True, "name": NAME, "chatBarText": "選單",
            "areas": [{"bounds": {"x": (i % COLS) * w, "y": (i // COLS) * h, "width": w, "height": h}, "action": act(text)}
                      for i, (text, _, _) in enumerate(BUTTONS)]}


# 圖示：畫在 24×24 的格子裡，線寬 2、圓頭，同一套畫法。「查詢」是叫號燈的號碼牌，跟大頭貼（avatar.svg）同一個圖
ICONS = {
    "訂閱": '<path d="M6 16.5V11a6 6 0 0 1 12 0v5.5l1.6 2H4.4z"/><path d="M10 21a2.1 2.1 0 0 0 4 0M12 5V3.4"/>',
    "查詢": '<rect x="3" y="5.5" width="18" height="13" rx="3.2"/>'
            '<text x="12" y="12.3" font-family="Helvetica Neue, Arial, sans-serif" font-size="8" font-weight="700" text-anchor="middle" '
            'dominant-baseline="central" fill="currentColor" stroke="none">12</text>',
    "我到了": '<path d="M12 21.2S5.6 15.6 5.6 10.4a6.4 6.4 0 0 1 12.8 0c0 5.2-6.4 10.8-6.4 10.8z"/><circle cx="12" cy="10.4" r="2.3"/>',
    "已叫到": '<circle cx="12" cy="12" r="9"/><path d="M7.9 12.4l2.8 2.8 5.4-5.8"/>',
    "取消": '<circle cx="12" cy="12" r="9"/><path d="M9 9l6 6M15 9l-6 6"/>',
    "說明": '<circle cx="12" cy="12" r="9"/><path d="M9.6 9.6a2.5 2.5 0 1 1 3.7 2.2c-.8.5-1.3 1-1.3 1.9"/>'
            '<circle cx="12" cy="16.8" r=".6" fill="currentColor"/>',
}
CHIP, GAP, LABEL, HINT = 176, 40, 124, 58          # 圖示圓底的直徑、圖示和字的距離、兩種字的大小


def tint(color, k=0.86):
    """調淡：往白色靠 k。"""
    return "#" + "".join(f"{round(int(color[i:i + 2], 16) * (1 - k) + 255 * k):02X}" for i in (1, 3, 5))


def svg():
    """選單的圖（SVG 字串）。一整塊白底的指示牌，格子之間只有細線；每格左邊是淡色圓底的圖示，右邊是按鈕的字和說明，
    整組在格子裡置中（同一欄的圖示對齊）。主要的動作「訂閱」是一塊亮著的綠色牌子，像叫到號的燈。"""
    areas = [a["bounds"] for a in menu()["areas"]]
    wide = lambda i: max(max(len(t) * LABEL, len(h) * HINT) for t, h, _ in BUTTONS[i % COLS::COLS])      # 這一欄最寬的字
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" font-family="PingFang TC, Heiti TC, Noto Sans CJK TC, sans-serif">',
           '<filter id="lit" x="-20%" y="-20%" width="140%" height="150%"><feDropShadow dx="0" dy="8" stdDeviation="12" '
           f'flood-color="{BUTTONS[0][2]}" flood-opacity=".38"/></filter>', f'<rect width="{W}" height="{H}" fill="#fff"/>']
    out += [f'<path d="M{b["x"]} {b["y"] + 44}v{b["height"] - 88}" stroke="#E1E7ED" stroke-width="3"/>' for b in areas[2:] if b["x"]]                # 綠色牌子旁邊那兩段不畫
    out += [f'<path d="M{b["x"] + 44} {b["y"]}h{b["width"] - 88}" stroke="#E1E7ED" stroke-width="3"/>' for b in areas[4:]]
    for i, (b, (text, hint, color)) in enumerate(zip(areas, BUTTONS)):
        x0, cy = b["x"] + (b["width"] - (CHIP + GAP + wide(i))) / 2, b["y"] + b["height"] / 2
        ink, soft, disc, line = ("#fff", "#EAFBF1", "#fff", color) if i == 0 else ("#1c2530", "#5f6b76", tint(color), color)
        if i == 0:
            out.append(f'<rect x="{b["x"] + 26}" y="{b["y"] + 24}" width="{b["width"] - 52}" height="{b["height"] - 52}" rx="56" fill="{color}" filter="url(#lit)"/>')
        out += [f'<circle cx="{x0 + CHIP / 2}" cy="{cy}" r="{CHIP / 2}" fill="{disc}"/>',
                f'<g transform="translate({x0 + CHIP / 2 - 66} {cy - 66}) scale(5.5)" color="{line}" stroke="{line}" fill="none" stroke-width="2.1" '
                f'stroke-linecap="round" stroke-linejoin="round">{ICONS[text]}</g>',
                f'<text x="{x0 + CHIP + GAP}" y="{cy - 38}" font-size="{LABEL}" font-weight="600" fill="{ink}" dominant-baseline="central">{text}</text>',
                f'<text x="{x0 + CHIP + GAP + 3}" y="{cy + 66}" font-size="{HINT}" fill="{soft}" dominant-baseline="central">{hint}</text>']
    return "\n".join(out + ["</svg>"])


def draw():
    import subprocess
    subprocess.run(["rsvg-convert", "-w", str(W), "-h", str(H), "-o", PNG], input=svg().encode(), check=True)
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
    assert set(ICONS) == {t for t, _, _ in BUTTONS} and all(f">{t}</text>" in svg() and f">{h}</text>" in svg() for t, h, _ in BUTTONS)      # 每個按鈕都有圖示、字和說明
    assert tint("#000000", 0.5) == "#808080"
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
