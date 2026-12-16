#!/usr/bin/env python3
"""常駐服務：LINE 上的對話，加上每分鐘一輪的監看迴圈（DESIGN.md §2 S2／S3、§4.2、Algorithm 1）。

    python3 agent/linebot.py serve <收集器 db> <bundle.pkl> <agent db> [--port 8080]     # 上線用，要兩個環境變數（見下）
    python3 agent/linebot.py chat <收集器 db> <bundle.pkl> --at "2026-11-25 07:50"       # 不連 LINE，在終端機把過去某一天當現場對話
    python3 agent/linebot.py --selftest

只用標準函式庫（LINE 的 API 用 urllib 直接呼叫，沒有用 SDK）。規則都在 monitor.tick，這裡只負責問、存、送。

使用者能說的話（Rich Menu 的按鈕送出同樣的文字）
- 訂閱：一步一步問 哪一天哪個午別 → 哪位醫師或哪個診間 →（同診間有兩個科別時）哪一科 → 號碼 → 路程 →（第一次）提醒方式。
  病人記得的是醫師，不是診間號碼，所以可以打醫師的名字（打一部分也行）：官網上看得到這位醫師的診次就直接用；
  還看不到（訂明天的、或還沒開診）就用他過去同一個星期幾、同一個午別最近一次的診間。用 12/11 以前的資料算，
  這樣猜對的比例是 98.5%；猜錯的時候，當天診間出現的醫師名字不一樣，監看迴圈會發「看診醫師換成…」提醒。
  問完立刻判斷一次，該出門就直接寫在回覆裡。一個人可以同時有好幾個訂閱（最多 MAX_SUBS 個）；
  同一個診次再訂一次 = 改號碼或路程，會取代原本那一筆。
- 表單（LIFF，agent/liff.html）：Rich Menu 的「訂閱」、卡片上的「訂閱」按鈕、快速回覆的「訂閱」都開同一頁表單（action()），日期、科別、醫師、號碼、路程、提醒方式一個畫面填完。
  送出時表單用 liff.sendMessages 以使用者的身分在聊天室送一行「訂閱 今天下午 吳尚儒 2327診 5號 路程30分 不過號」，Bot 當成一般訊息收下來處理
  （Bot.form），所以不用另外驗證身分，檢查和對話的訂閱共用。同一頁加 ?board=1 是「查即時叫號」：不用訂閱，選醫師看那個診間現在叫到幾號
  （GET /liff/board，Bot.board），每分鐘自己更新；沒有訂閱時按「查詢」會給這一頁的按鈕。只回官網本來就公開的燈號，所以不驗證身分。表單要的清單由 GET /liff/options 提供（Bot.options），
  只有官網本來就公開的科別、醫師、診間，沒有任何使用者資料。打字的對話方式照舊能用。
- 查詢：目前叫到幾號、還差幾號、預估幾點到幾點輪到（monitor.window）。回覆不算推播則數，想看幾次都可以。在 LINE 上是一張卡片（card()）：
  上面一條顏色講現在該做什麼，中間是號碼和進度條；文字版（status()）留給終端機和通知預覽。「說明」也是卡片（help_card()）。
- 我到了：不再發出門通知，燈號到了會說。　已叫到：結束訂閱，當成回報的真值。
- 取消、換模式（所有訂閱一起換）、刪除我的資料、說明。
- 我到了、已叫到、取消：只有一筆可能的對象就直接做，有好幾筆才問是哪一個。我到了、已叫到只看今天的，
  而且包含今天剛結束的（燈號到了訂閱就結束，使用者看完診才按「已叫到」，不能把它算到下午那一筆頭上）。
- 每一則通知前面都標午別、診間、科別和醫師（whom()：盡量找，找不到的不寫），有好幾個訂閱時才分得出來；查詢的文字和卡片也帶。
  官網的資料沒有護理師的名字，所以沒辦法帶。

監看迴圈（step）
- 收集器每完成一輪就跑一輪，「現在」用那一輪完成的時間。超過 STALE_MIN 分鐘沒有新的一輪 = 資料延遲（monitor.tick 規則 1）。
- 收集器本來就沒在跑的時段（07:30 前、22:30 後、週日）不算延遲：用牆上的時鐘每分鐘跑一輪，
  這時候只有開診前的出門規則會成立（路程很長的人 07:30 前就該出門）。
- 只看今天的訂閱。通知用推播送；送不出去（網路、LINE 5xx）就不存狀態，下一輪會再判斷一次。

環境變數（serve）：LINE_CHANNEL_SECRET、LINE_CHANNEL_ACCESS_TOKEN。不要寫進程式或版本庫。

假設與限制
- 只支援週一到週五的上午、下午診（模型和開診前的規則都只驗證過這些）。
- ponytail: 對話問到哪一步只放在記憶體，服務重開就忘了，使用者要重按「訂閱」。常重開再存進資料庫。
- 訂閱結束後資料庫裡就沒有使用者 ID 了。為了讓結束之後才按的「我到了」「已叫到」還能記成回報，
  記憶體裡留一份「這個人今天結束了哪幾筆、回報過什麼」（recent），不寫進資料庫，服務重開就沒了。
- ponytail: 推播和整輪判斷都在同一把鎖裡，LINE 回應慢的時候 Webhook 會跟著等。訂閱多了再把推播移到鎖外面。
- 每月推播額度（免費方案有上限，回覆不算）：訂閱時查 LINE 這個月還剩幾則，不到 LOW_QUOTA 就在回覆裡講，
  請使用者自己按「查詢」。額度真的用完時 LINE 回 429，那一則通知就送不到，只記在 log。
- 重送的 Webhook（isRedelivery）直接略過：原本那次已經處理過，回覆用的 token 也不能再用。
"""
import argparse
import base64
import hashlib
import hmac
import itertools
import json
import os
import re
import sys
import threading
import time
import traceback
import unicodedata
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import estimate as es        # noqa: E402  （它會把 collector/analysis 加進路徑）
import first_look as fl      # noqa: E402
import monitor as mo         # noqa: E402
import preopen as po         # noqa: E402
import store as st           # noqa: E402

TZ = timezone(timedelta(hours=8))                 # 台北時間，沒有日光節約
WINDOW = (7 * 60 + 30, 22 * 60 + 30)              # 收集器每天輪詢的時段，週一到週六（vghtc_collector.py 的預設值）
MAX_N, MAX_TRAVEL = 500, 180                      # 號碼和路程分鐘數的上限（資料裡最大的最末號是 372）
MAX_SUBS = 5                                      # 一個人同時最多幾個訂閱（每個訂閱最多 4 則推播，免費方案每月 200 則）
LOW_QUOTA = 20                                    # 這個月剩不到幾則推播就在訂閱時提醒
FEEDBACK = {"我到了": "arrived", "已叫到": "called"}
TRAVELS = (10, 15, 20, 30, 45, 60)                # 問路程時給的按鈕
AP = {"A": "上午", "P": "下午"}
MENU = ["訂閱", "查詢", "我到了", "已叫到", "取消"]
API = "https://api.line.me/v2/bot/message/"
NOCTX = {"pace": {}, "hist": {}}                  # 醫師歷史還沒算好時給 observe 用
LOOKBACK = 35                                     # 用醫師名字找診間時，往回看幾天的紀錄
ASK_ROOM = "看哪一位醫師？請輸入醫師的名字（例如 王小明），也可以輸入診間號碼（例如 127）。"
ASK_N = "你的看診號是幾號？（掛號單、掛號成功的簡訊或醫院 App 上的號碼）"

WELCOME = ("你好，這裡可以在臺中榮總門診看診當天提醒你什麼時候出門。\n\n"
           "按「訂閱」，告訴我診間、看診號和路程要幾分鐘，該出門的時候會通知你。\n\n"
           "這不是臺中榮總的官方服務。資料來自醫院官網公開的看診進度，估計可能不準，請以現場為準。\n\n"
           "只會記錄你的 LINE ID、提醒方式和訂閱內容（日期、診間、號碼、路程），不需要姓名、身分證或病歷號。"
           "訂閱結束後那筆紀錄就認不出是誰；輸入「刪除我的資料」可以全部刪除。")
MODE_TEXT = {"少等": "晚一點叫你出門，到場後等得比較短；大約 10 次有 1 次到的時候已經過號。",
             "不過號": "早一點叫你出門，大約 20 次有 1 次過號；到場後通常多等 5 到 10 分鐘。"}
REQUEUE = "過號的話，重新插卡報到後要再等兩個順號（通常 15 分鐘左右）。"
ASK_MODE = "要用哪一種提醒方式？\n\n" + "\n\n".join(f"{k}：{v}" for k, v in MODE_TEXT.items()) + "\n\n" + REQUEUE

# 卡片（Flex Message）的顏色，跟選單（richmenu.py）同一組
BLUE, GREEN, AMBER, RED, SLATE, INK, SOFT, LINE_GREEN = "#2F5D8A", "#0B8A43", "#B26A00", "#C4432F", "#5F6B76", "#1C2530", "#5F6B76", "#06C755"

# 說明的內容。純文字版和卡片版都從這裡來，改一個地方就好
HELP_INTRO = "看診當天，依診間的叫號進度估計你的號碼什麼時候輪到，該出門的時候用 LINE 通知你。"
HELP_STEPS = (("訂閱", "選看診的時段和醫師，填看診號，還有從出門到診間門口要幾分鐘。今天和下一個看診日都可以訂。", LINE_GREEN),
              ("等通知", "收到「該出門了」再出發。想知道進度隨時按「查詢」，不限次數。", BLUE),
              ("我到了", f"到診間門口按一下，就不會再催你出門；還差 {mo.NEAR} 號和燈號到你的號碼時會再通知。", AMBER),
              ("已叫到", "看完診按一下，提醒就結束。", GREEN))
HELP_NOTES = (REQUEUE,
              "只支援週一到週五的上午、下午診。",
              "有些診間不照表定時間開診，開始叫號之前不會有出門通知，請自己留意。",
              "主動通知每個月有則數上限。沒收到通知時請按「查詢」，查詢不受限制。",
              "這不是臺中榮總的官方服務。進度來自醫院官網公開的叫號資料，大約每分鐘更新；估計可能不準，請以現場為準。")
HELP_MORE = ("取消：取消提醒。換模式：改提醒方式。刪除我的資料：全部刪除。"
             "只會記錄你的 LINE ID、提醒方式和訂閱內容，不需要姓名、身分證或病歷號。")


class Rich(str):
    """有卡片版本的一則回覆。本身是純文字（終端機、通知預覽、畫不出卡片的 LINE 看到的），flex 是 LINE 上顯示的卡片。"""
    flex = None


def rich(text, flex):
    t = Rich(text)
    t.flex = flex
    return t


def T(text, **kw):
    """卡片裡的一段字。scaling：跟著使用者在 LINE 設定的字體大小放大。"""
    return {"type": "text", "text": str(text), "wrap": True, "scaling": True, "color": INK, **kw}


def box(layout, contents, **kw):
    return {"type": "box", "layout": layout, "contents": contents, **kw}


LIFF_ID = os.environ.get("LIFF_ID", "")             # 訂閱表單（liff.html）的編號，不是機密；沒設定就沒有表單


PAGES = {"訂閱": "", "查即時叫號": "?board=1", "查其他診間": "?board=1"}      # 開表單頁面的按鈕 → 網址後面接什麼（liff.html 看 board=1 決定是哪一種）


def action(label, text=None):
    """按了會怎樣（卡片的按鈕和快速回覆共用）：替使用者送出 text（沒給就是按鈕上的字）。
    PAGES 裡的例外：有表單就開表單。「訂閱」跟選單的「訂閱」（richmenu.py）同一個動作，不要同一個字有兩種結果；自己打「訂閱」兩個字還是走對話。"""
    if label in PAGES and LIFF_ID:
        return {"type": "uri", "label": label, "uri": "https://liff.line.me/" + LIFF_ID + PAGES[label]}
    return {"type": "message", "label": label, "text": text or label}


def button(label, text=None, **kw):
    return {"type": "button", "style": "secondary", "height": "sm", "scaling": True, "action": action(label, text), **kw}


def bubble(color, title, subs, body, foot):
    """一張卡片：上面一條有顏色的標題（下面幾行小字），中間內容，下面按鈕。"""
    head = [T(title, color="#FFFFFF", weight="bold", size="xl")] + [T(x, color="#FFFFFFE6", size="sm") for x in subs if x]
    return {"type": "bubble", "size": "mega", "header": box("vertical", head, backgroundColor=color, paddingAll="18px"),
            "body": box("vertical", body, spacing="md", paddingAll="18px"),
            **({"footer": box("horizontal", foot, spacing="sm", paddingAll="14px")} if foot else {})}


def row(k, val):
    """左邊是項目、右邊是內容的一列。"""
    return box("horizontal", [T(k, size="sm", color=SOFT, flex=3, wrap=False), T(val, size="sm", weight="bold", align="end", flex=6)])


def text_card(color, title, subs, body, buttons):
    """幾句話的卡片：有顏色的標題、內文（字串或做好的元件）、按鈕（第一個是主要的）。"""
    foot = [button(b, style="primary", color=color) if i == 0 else button(b) for i, b in enumerate(buttons)]
    return bubble(color, title, subs, [T(x, size="md") if isinstance(x, str) else x for x in body if x], foot)


def mode_boxes():
    return [box("vertical", [T(k, weight="bold", size="sm", color=BLUE), T(v, size="sm", color=SOFT)], backgroundColor="#EEF3F8", cornerRadius="10px", paddingAll="12px")
            for k, v in MODE_TEXT.items()]


# 每一種通知的卡片：(標題, 顏色, 按鈕)。內文就是 monitor.tick 寫的那一句，一個字都不改
KINDS = {"leave": ("該出門了", AMBER, ("我到了", "查詢")), "near": ("快輪到了", AMBER, ("查詢",)), "called": ("叫到你的號碼了", GREEN, ("已叫到",)), "passed": ("已經過號", RED, ("我到了", "查詢")),
         "ended": ("提醒結束", SLATE, ("訂閱",)), "stale": ("資料延遲中", SLATE, ("查詢",)), "doctor": ("看診醫師換人", BLUE, ("查詢",)),
         "drift": ("看診速度和平常不一樣", BLUE, ("查詢",)), "closing": ("診間快結束了", RED, ("我到了", "查詢"))}


def note_card(kind, sub, tag, text):
    """一則通知的卡片。標題已經講了「該出門了」，內文開頭那一句就不重複。"""
    title, color, buttons = KINDS.get(kind, ("通知", BLUE, ("查詢",)))
    return text_card(color, title, [tag, label(sub)], [text.removeprefix(title + "。")], buttons)


AWAY_MIN = 15       # ponytail: 人在現場，最快還要不到幾分鐘就不說可以離開。憑常識訂的，沒有量過


def away(v):
    """「還可以離開多久」那一句（查詢的文字和卡片共用），沒得講回 None。
    - 人已經在現場：還差 SHOW_GAP 號以上、而且最快還要 AWAY_MIN 分鐘以上，講最晚幾點回到診間（現在 + 最快還要多久）；
      不然就請他留在附近（2026-12-15 有人在現場收到「請在 2 分鐘後回到診間」）。
    - 還沒出門：講預計幾點該出門。還沒開始叫號用開診前的表（表定開診 + 表上的分鐘 − 路程，就是規則會通知的那一刻）；
      開始叫號後用 現在 + 最快還要多久 − 路程。
    推測：「最快還要多久」是照出門那一刻的過號率調的，拿來講更久以後的事沒有另外量過，所以只說「預計」「左右」，而且時間到還是會通知。"""
    sub, state, at = v["sub"], v["sub"]["state"], v["at"]
    if v["stale"] or state.get("left") and not state.get("arrived"):
        return None
    if state.get("arrived"):
        if v["phase"] != "waiting":
            return None
        if v["k"] >= mo.SHOW_GAP and v["eta"] is None:
            return None
        if v["k"] < mo.SHOW_GAP or v["eta"] < AWAY_MIN:       # 不說「快輪到了」：這個數字是最早的可能，實際常常晚很多
            shown = v["k"] < mo.SHOW_GAP and v["eta"] is not None      # 這時上面那一行已經寫「隨時可能輪到」，不重複
            return "請留在診間附近。" if shown else "隨時可能輪到，請留在診間附近。"
        return f"要離開一下的話，請在 {at + timedelta(minutes=int(v['eta'])):%H:%M} 前回到診間。"
    if v["phase"] in ("future", "nodata", "preopen"):
        when = v["pre"]                                      # 從 0 點起算的分鐘；開診前的規則不適用是 None
        if when is not None and v["dl"] is not None:         # 公告的最晚報到時間比較早：規則會在那之前叫人出門
            when = min(when, v["dl"] - sub["travel"])
        late = v["phase"] != "future" and when is not None and v["wall"].hour * 60 + v["wall"].minute >= when
        return None if when is None or late else f"預計 {mo.hhmm(when)} 左右該出門，會依實際進度調整，時間到會通知你。"
    if v["phase"] == "waiting" and v["eta"] is not None and v["k"] >= mo.SHOW_GAP and v["eta"] > sub["travel"]:
        when = at.hour * 60 + at.minute + int(v["eta"] - sub["travel"])
        if v["dl"] is not None:
            when = min(when, v["dl"] - sub["travel"])
        return f"預計 {mo.hhmm(when)} 左右該出門，會依實際進度調整，時間到會通知你。"
    return None


def help_card():
    dot = lambda i, color: box("vertical", [T(i, color="#FFFFFF", weight="bold", size="sm", align="center", scaling=False)], width="28px", height="28px",
                               cornerRadius="14px", backgroundColor=color, justifyContent="center", flex=0)
    head = lambda text: T(text, weight="bold", size="md", margin="lg")
    steps = [box("horizontal", [dot(i, color), box("vertical", [T(name, weight="bold", size="md"), T(desc, size="sm", color=SOFT)], spacing="xs")], spacing="md")
             for i, (name, desc, color) in enumerate(HELP_STEPS, 1)]
    modes = mode_boxes()
    notes = [box("horizontal", [T("・", size="sm", color=SOFT, flex=0), T(x, size="sm", color=SOFT)]) for x in HELP_NOTES]
    body = ([T(HELP_INTRO, size="md")] + steps + [{"type": "separator", "margin": "lg"}, head("兩種提醒方式")] + modes + [T("輸入「換模式」可以改。", size="xs", color=SOFT)]
            + [{"type": "separator", "margin": "lg"}, head("要注意")] + notes + [{"type": "separator", "margin": "lg"}, T(HELP_MORE, size="xs", color=SOFT)])
    return bubble(BLUE, "怎麼用", ["門診出門提醒"], body, [button("訂閱", style="primary", color=LINE_GREEN), button("查詢")])


HELP = rich(HELP_INTRO + "\n\n" + "\n".join(f"{i}. {name}：{desc}" for i, (name, desc, _) in enumerate(HELP_STEPS, 1))
            + "\n\n兩種提醒方式（輸入「換模式」可以改）\n" + "\n".join(f"{k}：{v}" for k, v in MODE_TEXT.items())
            + "\n\n要注意\n" + "\n".join("・" + x for x in HELP_NOTES) + "\n\n" + HELP_MORE, help_card())


WELCOME = rich(WELCOME, text_card(BLUE, "歡迎使用", ["門診出門提醒"], WELCOME.split("\n\n"), ["訂閱", "說明"]))
ASK_MODE = rich(ASK_MODE, bubble(BLUE, "要用哪一種提醒方式？", [], mode_boxes() + [T(REQUEUE, size="sm", color=SOFT)],
                                 [button(k, style="primary", color=BLUE) for k in MODE_TEXT]))


def card(v):
    """查詢的卡片。上面一條顏色講現在該做什麼（下面是科別、醫師和診次），中間是目前叫到幾號、你的號碼和進度條，下面是細節。v 是 Bot.view() 的結果；
    每一句話都跟 Bot.status() 的文字版同一個意思。"""
    sub, ph, n, opens = v["sub"], v["phase"], v["sub"]["n"], v["opens"]
    if v["stale"]:
        title, color = "資料延遲中", SLATE
    elif ph in ("future", "nodata"):
        title, color = {"future": "看診當天開始監看", "nodata": "還沒有叫號資料"}[ph], SLATE
    elif ph == "reached":
        title, color = ("叫到你的號碼了", GREEN) if v["k"] == 0 else ("已經過號", RED)
    elif sub["state"].get("arrived"):
        title, color = "已到現場，等叫號", GREEN
    elif sub["state"].get("left"):
        title, color = "該出門了", AMBER
    else:
        title, color = ("還沒開始叫號", SLATE) if ph == "preopen" else ("還不用出門", BLUE)
    num = lambda cap, val, c: box("vertical", [T(cap, size="sm", color=SOFT, align="center"),
                                               T(val, size="4xl", weight="bold", align="center", color=c, wrap=False, adjustMode="shrink-to-fit")])
    note = lambda text, c=SOFT: T(text, size="sm", color=c)
    tip = [box("vertical", [T(away(v), size="sm", weight="bold", color=color)], backgroundColor="#EEF3F8", cornerRadius="10px", paddingAll="12px")] if away(v) else []
    where = [row("診間位置", v["place"])] if v["place"] else []
    if ph in ("future", "nodata"):
        body = [num("你的號碼", n, INK), *tip, *where, note(f"看診當天才會開始監看（表定 {opens} 開診）。" if ph == "future" else f"官網上還沒有這個診間的叫號資料（表定 {opens} 開診）。")]
    else:
        pct = 0 if ph == "preopen" else max(1, min(100, round(100 * v["cur"] / n)))
        fill = [box("vertical", [{"type": "filler"}], width=f"{pct}%", height="10px", backgroundColor=color, cornerRadius="5px")] if pct else [{"type": "filler"}]
        body = [box("horizontal", [num("目前叫到", "—" if ph == "preopen" else v["cur"], color), num("你的號碼", n, INK)]),
                box("vertical", fill, height="10px", backgroundColor="#E1E7ED", cornerRadius="5px"),
                T({"preopen": "診間還沒開始叫號", "waiting": f"還差 {v['k']} 號", "reached": f"已經到或過了 {n} 號"}[ph], weight="bold", align="center")]
        if v["eta"] is not None and v["k"] >= mo.SHOW_GAP:       # 預估的時間放在號碼正下方、字放大：這是大家最想知道的
            body += [T(f"預估 {mo.window(v['at'], v['eta'], v['late'])} 輪到", size="lg", weight="bold", align="center", color=color),
                     T(f"最快 {max(v['eta'], 1):.0f} 分鐘後就可能輪到", size="sm", color=SOFT, align="center")]
        elif v["eta"] is not None:
            body.append(T("隨時可能輪到", size="lg", weight="bold", align="center", color=color))
        body += tip
        if v["dl"] is not None:
            body.append(row("最晚報到", mo.hhmm(v["dl"]) + " 前"))
        body += where + [row("路程", f"{sub['travel']} 分鐘"), row("提醒方式", sub["mode"])]
        if v["pace"]:
            body.append(row("看診速度", f"每號約 {v['pace'][0]:.1f} 分鐘（平常 {v['pace'][1]:.1f}）"))
        if ph == "reached" and v["k"] < 0:
            body.append(note("到場後請重新插卡報到，要再等兩個順號。", RED))
        if v["gone"]:
            body.append(note("這個診次已經從官網消失，可能已經結束。", RED))
    if v["stale"]:
        body.append(note(f"資料停在 {v['stale']:%H:%M}，可能不是最新的。", RED))
    elif v["at"]:
        body.append(T(f"資料時間 {v['at']:%H:%M}", size="xs", color=SOFT, align="end"))
    foot = [button("更新", "查詢", style="primary", color=BLUE)]
    if ph != "future":
        foot.append(button("已叫到" if ph == "reached" or sub["state"].get("arrived") else "我到了"))
    if LIFF_ID:                                              # 有訂閱的人按「查詢」只會看到自己的；想看別的診間從這裡進去
        body.append(button("查其他診間", style="link"))
    return bubble(color, title, [v["who"], label(sub)], body, foot)

def iso(t):
    return t.isoformat(timespec="seconds")


def norm(text):
    """全形轉半形、去頭尾空白。"""
    return unicodedata.normalize("NFKC", text or "").strip()


def number(text, hi):
    """文字裡的第一個整數，要在 1 到 hi 之間；不是就回 None。"""
    m = re.search(r"\d+", text)
    return int(m[0]) if m and 1 <= int(m[0]) <= hi else None


def whens(wall):
    """可以訂閱的診次 {按鈕文字: (日期, 午別)}：今天（週一到週五才有）和下一個週一到週五。"""
    today, nxt = wall.date(), wall.date() + timedelta(days=1)
    while nxt.weekday() > 4:
        nxt += timedelta(days=1)
    days = [("今天", today)] if today.weekday() < 5 else []
    days.append(("明天" if nxt == today + timedelta(days=1) else f"{nxt.month}/{nxt.day}（{'一二三四五'[nxt.weekday()]}）", nxt))
    return {name + ap: (d.isoformat(), flag) for name, d in days for flag, ap in AP.items()}


def label(sub):
    d = datetime.fromisoformat(sub["clinic_date"])
    return f"{d.month}/{d.day}（{'一二三四五六日'[d.weekday()]}）{AP[sub['time_flag']]} 第 {sub['room']} 診 {sub['n']} 號"


def named(section, doctor):
    """「科別 某某醫師」，缺哪一項就不寫。官網上沒指定醫師的診，醫師那一欄本來就寫「不指定醫師」，不要再加一次「醫師」。"""
    return " ".join(x for x in (section, doctor and (doctor if doctor.endswith("醫師") else doctor + "醫師")) if x)


def who(r):
    return "（" + named(r["section_name"], r["doctor"]) + "）"


def whom(conn, sub, wall):
    """這筆訂閱的 (科別, 醫師)，盡量找；找不到的那一項是 None。
    官網上這個診次已經出現：用它的（代診時醫師會變，收集器每一輪都更新）。還沒出現：醫師用訂閱時記下的；
    科別看這個診間（知道醫師就限這位醫師）同一個午別過去 LOOKBACK 天掛過哪些科，只有一種才寫。
    只知道診間號碼時不猜醫師：寫錯比不寫糟。"""
    rows = find(conn, sub["clinic_date"], sub["time_flag"], sub["room"], wall, sub["section"])
    if rows:
        return rows[0]["section_name"], rows[0]["doctor"]
    doctor, since = sub["state"].get("doctor"), (datetime.fromisoformat(sub["clinic_date"]) - timedelta(days=LOOKBACK)).date().isoformat()
    past = conn.execute("SELECT DISTINCT section_name FROM sessions WHERE room=?1 AND time_flag=?2 AND clinic_date>=?3 AND clinic_date<=?4 "
                        "AND (?5 IS NULL OR section=?5) AND (?6 IS NULL OR doctor=?6)",
                        (sub["room"], sub["time_flag"], since, sub["clinic_date"], sub["section"], doctor)).fetchall()
    return past[0][0] if len(past) == 1 else None, doctor


def short(sub):
    """按鈕上的字（LINE 最多 20 個字）。"""
    d = datetime.fromisoformat(sub["clinic_date"])
    return f"{d.month}/{d.day}{AP[sub['time_flag']]} {sub['room']}診 {sub['n']}號"


def choose(choices, text):
    """使用者按的按鈕是哪一個。text 已經轉成半形（norm），所以按鈕上的字也轉了再比（按鈕上有全形括號）。"""
    return {norm(k): v for k, v in choices.items()}.get(text)


def candidates(conn, date, flag, wall, now, like="%"):
    """這個時段可以訂閱的診次 [{room, section, section_name, doctor, guess}]，like 是醫師名字的條件。
    官網上看得到、還沒結束的（guess=False）；再加上還沒出現的，用同一位醫師過去 LOOKBACK 天內同一個星期幾、
    同一個午別最近一次的診間（guess=True）。今天已經開診超過 NOTFOUND_MIN 分鐘的時段不猜：沒出現就是沒有。"""
    seen = conn.execute("SELECT room, section, section_name, doctor, last_seen FROM sessions WHERE clinic_date=? AND time_flag=? "
                        "AND first_seen<=? AND doctor LIKE ? ORDER BY id", (date, flag, iso(wall), like)).fetchall()
    out = [dict(r, guess=False) for r in seen if (now - datetime.fromisoformat(r["last_seen"])).total_seconds() <= mo.GONE_MIN * 60]
    if date == wall.date().isoformat() and wall.hour * 60 + wall.minute >= fl.OPENS[flag] + mo.NOTFOUND_MIN:
        return out
    day, have = datetime.fromisoformat(date), {(r["doctor"], r["section"]) for r in seen}
    since, dow = (day - timedelta(days=LOOKBACK)).date().isoformat(), str((day.weekday() + 1) % 7)       # strftime('%w')：週日是 0
    return out + [dict(r, guess=True) for r in conn.execute(
        "SELECT room, section, section_name, doctor, max(clinic_date) FROM sessions WHERE time_flag=? AND strftime('%w', clinic_date)=? "
        "AND clinic_date<? AND clinic_date>=? AND doctor LIKE ? GROUP BY doctor, section ORDER BY doctor", (flag, dow, date, since, like))
        if (r["doctor"], r["section"]) not in have]


def find(conn, date, flag, room, wall, section=None):
    """官網上到 wall 為止出現過的診次（同一個診間偶爾會掛兩個科別）。"""
    return conn.execute("SELECT id, section, section_name, doctor, last_seen FROM sessions WHERE clinic_date=?1 AND time_flag=?2 AND room=?3 "
                        "AND first_seen<=?4 AND (?5 IS NULL OR section=?5) ORDER BY id", (date, flag, room, iso(wall), section)).fetchall()


class Bot:
    def __init__(self, cdb, B, sdb, push=None, quota=None):
        self.cdb, self.B, self.db = cdb, B, st.open_db(sdb)
        self.cache = None if sdb == ":memory:" else sdb + ".context"      # 今天的醫師歷史存一份，服務重開不用重算
        self.push = push or (lambda to, texts: True)
        self.quota = quota or (lambda: None)                 # 這個月還能推播幾則；None = 沒有上限或查不到
        self.lock = threading.RLock()
        self.talk = {}             # {使用者: 訂閱問到哪一步}
        self.recent = {}           # {使用者: {今天結束的訂閱編號: 結束後回報過的種類}}，只放記憶體，每天清掉
        self.ctx = None            # 今天的醫師歷史（estimate.context_of），每天第一輪重算
        self.done = None           # 上一輪的「現在」，同一輪不跑兩次
        self.opts = (None, b"")    # 表單要的清單，同一分鐘內只算一次
        self.live = (None, b"")    # 即時叫號頁要的燈號，同一分鐘內只算一次

    # ---------- 讀收集器的資料 ----------

    def clock(self, conn, wall):
        """(現在, 資料是不是新的, 收集器最後一輪完成的時間)。"""
        r = conn.execute("SELECT max(finished_at) FROM polls WHERE finished_at<=?", (iso(wall),)).fetchone()[0]
        poll = datetime.fromisoformat(r) if r else None
        if poll and (wall - poll).total_seconds() <= mo.STALE_MIN * 60:
            return poll, True, poll
        mins = wall.hour * 60 + wall.minute                  # 收集器本來就沒在跑的時段不算延遲
        return wall, not (wall.isoweekday() <= 6 and WINDOW[0] + mo.STALE_MIN <= mins < WINDOW[1]), poll

    def round(self, subs, wall):
        """替這些訂閱判斷一輪。回傳 (現在, [(訂閱, 新狀態, 通知, 結束了沒)])。"""
        conn, cache = es.ro(self.cdb), {}
        now, fresh, _ = self.clock(conn, wall)

        def get(sub):
            rows = find(conn, sub["clinic_date"], sub["time_flag"], sub["room"], wall, sub["section"])
            if not rows:
                return None
            sid = rows[0]["id"]      # ponytail: 訂閱時診次還沒出現、之後這個診間掛了兩個科別，就用先出現的那個
            if sid not in cache:
                cache[sid] = es.load_session(conn, sid, wall)
            return cache[sid]

        return now, mo.round_(self.B, self.ctx, subs, get, now, fresh)

    def apply(self, res, now, send):
        """存結果、送通知。send(使用者, [文字]) 回 False = 沒送出去，那個訂閱這一輪當作沒跑。"""
        sent = 0
        for sub, state, notes, done in res:
            try:
                tag = named(*whom(es.ro(self.cdb), sub, now)) if notes else ""      # 每一則通知開頭標午別、診間、科別、醫師
            except Exception:                                # 查不到就不標，通知照送，也不拖累後面的人
                traceback.print_exc()
                tag = ""
            head = f"【{AP[sub['time_flag']]} 第 {sub['room']} 診{' ' + tag if tag else ''}】"
            if notes and not send(sub["line_id"], [rich(head + t, note_card(k, sub, tag, t)) for k, t in notes]):
                continue
            st.save(self.db, sub["id"], state, notes, iso(now), done)
            if done:
                self.recent.setdefault(sub["line_id"], {})[sub["id"]] = set()
            sent += len(notes)
        return sent

    # ---------- 監看迴圈 ----------

    def step(self, wall):
        """一輪：今天的訂閱該通知的推播出去。回傳推播了幾則。"""
        today = wall.date().isoformat()
        if self.ctx is None or self.ctx["today"] != today:
            ctx = es.context_of(self.cdb, today, self.cache)      # VM 上約 5 秒，算好會存檔；不佔鎖，對話照常回
            with self.lock:
                self.ctx, self.recent = ctx, {}              # 換日：昨天結束的不用再記
        with self.lock:
            subs = st.active(self.db)
            for sub in subs:
                if sub["clinic_date"] < today:               # 過期的（服務停過一陣子）：直接結束
                    st.save(self.db, sub["id"], sub["state"], [], iso(wall), done=True)
            subs = [x for x in subs if x["clinic_date"] == today]
            now, fresh, _ = self.clock(es.ro(self.cdb), wall)
            key = (now.replace(second=0, microsecond=0), fresh)
            if not subs or key == self.done:
                return 0
            self.done = key
            try:
                res = self.round(subs, wall)[1]
            except Exception:                                # 一個訂閱出錯不要拖累其他人：改成一個一個跑
                traceback.print_exc()
                res = []
                for sub in subs:
                    try:
                        res += self.round([sub], wall)[1]
                    except Exception:
                        print(f"訂閱 {sub['id']} 這一輪失敗", flush=True)
            return self.apply(res, now, self.push)

    # ---------- 對話 ----------

    def handle(self, uid, text, wall):
        """使用者說了一句話。回傳 ([回覆的文字], [快速回覆的按鈕])。"""
        with self.lock:
            return self._handle(uid, norm(text), wall)

    def _handle(self, uid, text, wall):
        mine, today = st.active(self.db, uid), wall.date().isoformat()
        if text in ("訂閱", "開始", "重新訂閱") or text.startswith("訂閱 "):
            self.talk.pop(uid, None)
            if len(mine) >= MAX_SUBS:
                return [f"同時最多 {MAX_SUBS} 個訂閱。請先「取消」一個再訂閱。"], MENU
            if text.startswith("訂閱 "):                   # 表單送出的那一行
                return self.form(uid, text, wall)
            opts = whens(wall)
            self.talk[uid] = {"step": "when"}
            note = "" if wall.weekday() < 5 else "今天沒有支援的門診（目前只支援週一到週五的上午、下午診）。\n"
            return [note + "要訂閱哪一個診次？"], list(opts)
        if text == "取消" and uid in self.talk:               # 問到一半：只是不問了，訂閱不動
            return ["好。" if self.talk.pop(uid)["step"] == "pick" else "好，這次先不訂閱。"], MENU
        if text in ("查詢", "狀態", "我到了", "已叫到", "換模式", "刪除我的資料", "說明"):
            self.talk.pop(uid, None)
        elif uid in self.talk:
            return self.ask(uid, self.talk[uid], text, wall)
        if text == "刪除我的資料":
            self.forget(uid, wall)
            return ["已經刪除你的資料，進行中的提醒也取消了。"], ["訂閱"]
        if text == "換模式":
            self.talk[uid] = {"step": "mode", "only": True}
            return [ASK_MODE], list(es.MODES)
        if text in ("查詢", "狀態"):
            if not mine and LIFF_ID:                          # 沒有訂閱也可以看各診間現在叫到幾號（Bot 只能回訊息，頁面要使用者自己點開）
                say = "目前沒有進行中的訂閱。可以先看各診間現在叫到幾號，或訂閱出門提醒。"
                return [rich(say, text_card(BLUE, "還沒有訂閱", [], [say.split("。", 1)[1]], ["查即時叫號", "訂閱"]))], ["訂閱"]
            if not mine:
                return ["目前沒有進行中的訂閱。按「訂閱」開始。"], ["訂閱"]
            views = [self.view(x, wall) for x in mine]        # 文字版和卡片版；好幾個訂閱就左右滑
            cards = [card(v) for v in views]
            return [rich("\n\n".join(self.status(v["sub"], wall, v) for v in views),
                         cards[0] if len(cards) == 1 else {"type": "carousel", "contents": cards})], MENU
        if text in ("取消", "我到了", "已叫到"):                # 可能是在講哪幾筆：只有一筆就直接做，好幾筆才問
            subs = mine
            if text in FEEDBACK:
                kind = FEEDBACK[text]
                subs = [x for x in mine if x["clinic_date"] == today and not (kind == "arrived" and x["state"].get("arrived"))]
                subs += [x for x in (st.one(self.db, i) for i, said in self.recent.get(uid, {}).items() if not said & {kind, "called"})
                         if x["clinic_date"] == today]
            if not subs:
                return ["目前沒有進行中的訂閱。按「訂閱」開始。" if not mine else "今天沒有可以回報的訂閱。"], ["訂閱", "查詢"]
            if len(subs) == 1:
                return self.act(uid, text, subs[0], wall)
            self.talk[uid] = {"step": "pick", "cmd": text, "choices": {short(x): x["id"] for x in subs}}
            return ["是哪一個？"], list(self.talk[uid]["choices"]) + ["取消"]
        return [HELP], MENU

    def act(self, uid, text, sub, wall):
        """對一筆訂閱做 取消／我到了／已叫到。"""
        if text == "取消":
            st.save(self.db, sub["id"], sub["state"], [], iso(wall), done=True)
            return [f"已取消 {label(sub)} 的提醒。"], MENU
        st.feedback(self.db, sub["id"], FEEDBACK[text], iso(wall))
        if not sub["active"]:                                # 今天剛結束的那一筆：照樣記成回報
            self.recent[uid][sub["id"]].add(FEEDBACK[text])
            return [f"謝謝回報。{label(sub)} 的燈號已經到你的號碼，這筆提醒已經結束了。"], MENU
        if text == "我到了":
            sub = dict(sub, state=dict(sub["state"], arrived=True))      # 下面的進度要用按了之後的狀態（不然還在講幾點該出門）
            st.save(self.db, sub["id"], sub["state"], [], iso(wall))
            v = self.view(sub, wall)
            near = "" if v["k"] is not None and v["k"] <= mo.NEAR else f"還差 {mo.NEAR} 號和"      # 已經在 NEAR 號以內就不會有「快輪到了」，不要說會通知
            return [f"收到，不會再提醒你出門。{near}燈號到 {sub['n']} 號的時候會通知你；看完診請按「已叫到」。", rich(self.status(sub, wall, v), card(v))], ["查詢", "已叫到"]
        st.save(self.db, sub["id"], sub["state"], [], iso(wall), done=True)
        return [f"謝謝回報，{label(sub)} 的提醒結束了。"], MENU

    def forget(self, uid, wall):
        """刪除這個人的資料：資料庫裡的，和記憶體裡的。"""
        with self.lock:
            self.talk.pop(uid, None)
            self.recent.pop(uid, None)
            st.forget(self.db, uid, iso(wall))

    def ask(self, uid, t, text, wall):
        """訂閱的問答，一次一步。答得不對就再問同一題。"""
        conn, step, today = es.ro(self.cdb), t["step"], wall.date().isoformat()
        if step in ("pick", "doctor", "section"):
            got = choose(t["choices"], text)
            if got is None:
                return ["請從下面選一個。"], list(t["choices"]) + ["取消"]
            if step == "pick":
                del self.talk[uid]
                return self.act(uid, t["cmd"], st.one(self.db, got), wall)
            if step == "doctor":
                return self.picked(t, got)
            t.update(step="n", section=got["section"], who=who(got))
            return [f"第 {t['room']} 診{t['who']}。{ASK_N}"], []
        if step == "when":
            opts = whens(wall)
            got = choose({k: (k, v) for k, v in opts.items()}, text)
            if got is None:
                return ["請從下面選一個診次。"], list(opts)
            t.update(step="room", date=got[1][0], flag=got[1][1], when=got[0])
            return [f"{got[0]}。{ASK_ROOM}"], []
        if step == "room":
            room = re.sub(r"\s|第|診間|診|號", "", text).upper()
            if not re.fullmatch(r"[0-9A-Z]+", room):             # 不是診間號碼：當成醫師的名字
                return self.by_doctor(t, text, wall)
            if not conn.execute("SELECT 1 FROM sessions WHERE room=? LIMIT 1", (room,)).fetchone():
                return [f"找不到第 {room} 診。請再輸入一次醫師的名字或診間號碼；不訂閱了請輸入「取消」。"], ["取消"]
            rows, now = find(conn, t["date"], t["flag"], room, wall), self.clock(conn, wall)[0]
            live = [r for r in rows if (now - datetime.fromisoformat(r["last_seen"])).total_seconds() <= mo.GONE_MIN * 60]
            late = t["date"] == today and wall.hour * 60 + wall.minute >= fl.OPENS[t["flag"]] + mo.NOTFOUND_MIN
            if rows and not live or not rows and late:
                why = "已經結束了" if rows else "官網上沒有叫號資料"
                return [f"{t['when']}第 {room} 診{why}。診間號碼不對的話請再輸入一次；不訂閱了請輸入「取消」。"], ["取消"]
            t.update(room=room, section=None, who="", doctor=None, guess=False)
            if len(live) > 1:                                # 同一個診間掛了兩個科別：問是哪一科
                t.update(step="section", choices={who(r)[1:-1][:20]: r for r in live})
                return [f"第 {room} 診{t['when']}有兩個科別，你掛的是哪一個？"], list(t["choices"])
            if live:
                t["who"] = who(live[0])
            t["step"] = "n"
            return [f"第 {room} 診{t['who']}。{ASK_N}"], []
        if step == "n":
            n = number(text, MAX_N)
            if n is None:
                return ["請輸入看診號，例如 35。"], []
            rows, t["note"] = find(conn, t["date"], t["flag"], t["room"], wall, t["section"]), ""
            if rows:
                s = es.load_session(conn, rows[0]["id"], wall)
                o = mo.observe(self.ctx or NOCTX, s, self.clock(conn, wall)[0])
                tot = s["obs"][-1]["tot"] if s["obs"] else None
                if tot and n > tot:
                    t["note"] = f"官網上這個診間目前的最末號是 {tot} 號，請確認你的號碼是 {n} 號。"
                if o["cur"] is not None and o["cur"] >= n:
                    return [f"目前已經叫到 {o['cur']} 號，過了 {n} 號。到場後請重新插卡報到，要再等兩個順號。\n\n"
                            "號碼打錯的話請再輸入一次；不訂閱了請輸入「取消」。"], ["取消"]
            t.update(step="travel", n=n)
            return [f"{n} 號。從出門到診間門口大約要幾分鐘？（包含停車、走路；也可以直接輸入數字）"], [f"{x} 分鐘" for x in TRAVELS]
        if step == "travel":
            travel = None if re.search(r"時|[.:點]", text) else number(text, MAX_TRAVEL)       # 「1.5 小時」不要當成 1 分鐘
            if travel is None:
                return [f"請輸入 1 到 {MAX_TRAVEL} 之間的分鐘數，例如 30。"], [f"{x} 分鐘" for x in TRAVELS]
            t.update(step="mode", travel=travel)
            mode = st.mode_of(self.db, uid)
            if mode:
                t["note"] += f"\n提醒方式用上次選的「{mode}」，要改請輸入「換模式」。"
                return self.subscribe(uid, t, mode, wall)
            return [ASK_MODE], list(es.MODES)
        if text not in es.MODES:                             # step == "mode"
            return ["請選「少等」或「不過號」。"], list(es.MODES)
        if t.get("only"):                                    # 換模式
            del self.talk[uid]
            st.set_mode(self.db, uid, text, iso(wall))
            return [f"提醒方式改成「{text}」，進行中的訂閱也一起改。"], MENU
        return self.subscribe(uid, t, text, wall)

    def by_doctor(self, t, text, wall):
        """用醫師的名字找診間（規則見檔案開頭）。"""
        conn, name = es.ro(self.cdb), re.sub(r"醫師|醫生|大夫|\W|_", "", text)
        if not name:
            return [ASK_ROOM], ["取消"]
        day, like = datetime.fromisoformat(t["date"]), f"%{name}%"
        since = (day - timedelta(days=LOOKBACK)).date().isoformat()
        rows = candidates(conn, t["date"], t["flag"], wall, self.clock(conn, wall)[0], like)
        if not rows:
            seen = conn.execute("SELECT DISTINCT strftime('%w', clinic_date) w, time_flag FROM sessions WHERE time_flag IN ('A','P') AND clinic_date<=? "
                                "AND clinic_date>=? AND doctor LIKE ? AND w BETWEEN '1' AND '5' ORDER BY w, time_flag LIMIT 8", (t["date"], since, like)).fetchall()
            hint = ("最近的門診在：" + "、".join(f"週{'日一二三四五六'[int(w)]}{AP[f]}" for w, f in seen) + "。") if seen else "請確認名字有沒有打錯。"
            return [f"找不到「{name}」醫師{t['when']}的門診。{hint}\n請再輸入一次醫師的名字或診間號碼；不訂閱了請輸入「取消」。"], ["取消"]
        if len(rows) > 12:
            return [f"名字裡有「{name}」的醫師太多了，請輸入完整的名字。"], ["取消"]
        if len(rows) > 1:
            t.update(step="doctor", choices={f"{r['doctor']} {r['section_name'] or ''} {r['room']}診"[:20]: r for r in rows})
            return ["是哪一位？"], list(t["choices"]) + ["取消"]
        return self.picked(t, rows[0])

    def picked(self, t, r):
        """用名字找到的那一個診次。官網上看得到的就認定那個科別；用過去的紀錄猜的只記診間，並記下醫師的名字，
        當天診間出現別的醫師時監看迴圈會提醒。"""
        t.update(step="n", room=r["room"], section=None if r["guess"] else r["section"], who=who(r), doctor=r["doctor"], guess=r["guess"])
        if r["guess"]:
            return [f"{r['doctor']}醫師（{r['section_name']}），依過去的紀錄，{t['when']}在第 {r['room']} 診。\n{ASK_N}"], []
        return [f"第 {r['room']} 診{t['who']}。{ASK_N}"], []

    def options(self, wall):
        """表單要的清單（JSON 的位元組）：每個可以訂閱的時段有哪些醫師、在哪個診間。沒有醫師可選的時段不列。"""
        key = wall.replace(second=0, microsecond=0)
        if self.opts[0] != key:
            conn = es.ro(self.cdb)
            now, group = self.clock(conn, wall)[0], dict(conn.execute("SELECT code, group_name FROM sections").fetchall())
            slots = [{"label": label, "doctors": [
                {"d": r["doctor"], "s": r["section_name"] or "", "g": group.get(r["section"]) or "其他", "r": r["room"], "guess": r["guess"]}
                for r in candidates(conn, date, flag, wall, now) if r["doctor"]]} for label, (date, flag) in whens(wall).items()]
            body = {"slots": [x for x in slots if x["doctors"]], "travels": TRAVELS, "modes": list(es.MODES)}
            self.opts = (key, json.dumps(body, ensure_ascii=False).encode())
        return self.opts[1]

    def board(self, wall):
        """即時叫號頁要的燈號（JSON 的位元組）：{"at": 資料時間, "stale": 資料是不是停住了, "live": {"今天上午|診間|科別": 那個診次}}。
        診次的鍵和 options() 的清單對得起來（時段、診間 r、科別 s）。只有官網本來就公開的資料，誰來問都是同一份；
        這個路徑不用登入，所以一分鐘只算一次，其餘回同一份。叫到幾號、速度的算法同查詢（first_look.real_calls、pace）。"""
        key = wall.replace(second=0, microsecond=0)
        if self.live[0] != key:
            conn, today = es.ro(self.cdb), wall.date().isoformat()
            _, fresh, poll = self.clock(conn, wall)
            slot, live = {flag: label for label, (date, flag) in whens(wall).items() if date == today}, {}
            rows = conn.execute("SELECT s.id, s.time_flag, s.room, s.section_name, s.room_place, o.ts, o.cur_seq cur, o.tot_seq tot, o.cur_waiting wait "
                                "FROM sessions s JOIN observations o ON o.session_id=s.id WHERE s.clinic_date=? AND o.ts<=? ORDER BY s.id, o.ts", (today, iso(wall)))
            for _, obs in itertools.groupby(rows, key=lambda r: r["id"]):
                obs = [dict(r, ts=datetime.fromisoformat(r["ts"])) for r in obs]
                o, calls = obs[-1], fl.real_calls(obs)
                if o["time_flag"] in slot:
                    pace = fl.pace(calls)
                    live[f"{slot[o['time_flag']]}|{o['room']}|{o['section_name'] or ''}"] = {
                        "cur": calls[-1][1] if calls else 0, "t": f"{calls[-1][0]:%H:%M}" if calls else None, "tot": o["tot"], "wait": o["wait"],
                        "over": bool(o["tot"] and (o["cur"] or 0) > o["tot"]),      # 燈號超過最末號：看診號都叫過一輪了（DESIGN.md §5.2）
                        "pace": pace and round(pace, 1), "place": o["room_place"] or ""}
            body = {"at": f"{poll:%H:%M}" if poll else "", "stale": not fresh or poll is None or (wall - poll).total_seconds() > mo.STALE_MIN * 60, "live": live}
            self.live = (key, json.dumps(body, ensure_ascii=False).encode())
        return self.live[1]

    def form(self, uid, text, wall):
        """表單送出的訂閱（liff.html 的 message()）。一行，用空白隔開：
            訂閱 今天下午 吳尚儒 2327診 5號 路程30分 不過號
        這一行會以使用者自己的訊息出現在聊天室，所以盡量短。同一個時段、同一位醫師在同一個診間掛兩個科別時，
        表單會在醫師後面加（科別）。這是使用者送來的文字，每一項都重新檢查；診次要在現在的清單裡，號碼的檢查和對話共用。"""
        bad = ["表單的內容看不懂。請重新開啟表單再送一次，或輸入「訂閱」用對話的方式。"], MENU
        w = text.split() if len(text) <= 80 else []          # 先擋長度：正常的最長不到 50 個字
        m = re.fullmatch(r"([^()]+)(?:\(([^()]*)\))?", "".join(w[2:-4])) if len(w) >= 7 and w[-4].endswith("診") else None      # 全形括號已經被 norm 轉成半形
        if not m:
            return bad
        got, room, n, travel, mode = choose({k: (k, v) for k, v in whens(wall).items()}, w[1]), w[-4][:-1], number(w[-3], MAX_N), number(w[-2], MAX_TRAVEL), w[-1]
        if got is None or n is None or travel is None or mode not in es.MODES:
            return bad
        conn, (when, (date, flag)) = es.ro(self.cdb), got
        flat = lambda x: "".join(norm(x or "").split())
        rows = [r for r in candidates(conn, date, flag, wall, self.clock(conn, wall)[0])
                if (flat(r["doctor"]), r["room"]) == (m[1], room) and m[2] in (None, flat(r["section_name"]))]
        if not rows:
            return ["這個診次現在不在清單裡（可能已經結束，或換了診間）。請重新開啟表單再選一次。"], MENU
        t = self.talk[uid] = {"date": date, "flag": flag, "when": when}
        self.picked(t, rows[0])
        out = self.ask(uid, t, str(n), wall)                 # 號碼那一步：已經過號就停在這裡，使用者可以接著用對話回答
        if t["step"] != "travel":
            return out
        t["travel"] = travel
        return self.subscribe(uid, t, mode, wall)

    def subscribe(self, uid, t, mode, wall):
        del self.talk[uid]
        old = [x for x in st.active(self.db, uid)             # 同一個診次再訂一次 = 改號碼或路程，取代原本那一筆
               if (x["clinic_date"], x["time_flag"], x["room"], x["section"]) == (t["date"], t["flag"], t["room"], t["section"])]
        for x in old:
            st.save(self.db, x["id"], x["state"], [], iso(wall), done=True)
        sid = st.subscribe(self.db, uid, t["date"], t["flag"], t["room"], t["n"], t["travel"], mode, iso(wall), t["section"])
        if t["doctor"]:                                      # 記下醫師：診間出現的醫師不一樣時 monitor.tick 會發「看診醫師換成…」
            st.save(self.db, sid, {"doctor": t["doctor"]}, [], iso(wall))
        sub = next(x for x in st.active(self.db, uid) if x["id"] == sid)
        lines = [f"已訂閱：{label(sub)}{t['who']}，路程 {t['travel']} 分鐘，{mode}。", "該出門的時候會通知你。到診間後請按「我到了」，看完診按「已叫到」。"]
        if old:
            lines.append(f"原本 {label(old[-1])} 的提醒已經取消。")
        if t["note"].strip():
            lines.append(t["note"].strip())
        if t["guess"]:
            lines.append(f"診間是依 {t['doctor']} 醫師過去的門診推測的。當天如果第 {t['room']} 診不是這位醫師，會通知你。")
        if po.arrive(sub) is None:
            lines.append("這個診間不一定照表定時間開診（或你的號碼比較後面），開始叫號之前不會有出門通知，請自己留意。")
        if not 5 <= t["travel"] <= 60:
            lines.append("路程不在 5 到 60 分鐘之間，出門時間的估計比較粗略。")
        left = self.quota()
        if left is not None and left < LOW_QUOTA:
            lines.append(f"注意：這個帳號本月能主動發的通知只剩 {max(left, 0)} 則，可能收不到出門通知。請自己按「查詢」看進度（查詢不受限制）。")
        notes = []
        if t["date"] == wall.date().isoformat() and self.ctx and self.ctx["today"] == t["date"]:
            now, res = self.round([sub], wall)               # 馬上判斷一次：該出門就直接寫在回覆裡（回覆不算推播則數）
            self.apply(res, now, lambda to, texts: notes.extend(texts) or True)
        if not notes:                                        # 沒有要通知的：順便講目前的進度（不重複第一行）
            lines += self.status(sub, wall).split("\n")[1:]
        done = text_card(GREEN, "訂閱成功", [t["who"][1:-1], label(sub)], [row("路程", f"{t['travel']} 分鐘"), row("提醒方式", mode)] +
                         [T(x, size="sm") for x in lines[1:]], ["查詢"])
        return [rich("\n".join(lines), done)] + notes, ["查詢", "我到了", "取消"]

    def view(self, sub, wall):
        """查詢要的東西整理成一個 dict：status() 把它寫成文字，card() 畫成卡片，兩邊是同一份數字。
        phase：future 不是今天／nodata 官網還沒有這個診次／preopen 還沒開始叫號／waiting 還沒輪到／reached 已經到或過了。"""
        conn = es.ro(self.cdb)
        v = {"sub": sub, "who": named(*whom(conn, sub, wall)), "opens": mo.hhmm(fl.OPENS[sub["time_flag"]]), "phase": "future", "cur": None, "k": None,
             "eta": None, "late": None, "dl": None, "gone": False, "stale": None, "at": None, "pace": None}
        place = conn.execute("SELECT room_place FROM sessions WHERE room=? AND clinic_date<=? AND room_place<>'' ORDER BY clinic_date DESC, id DESC LIMIT 1",
                             (sub["room"], sub["clinic_date"])).fetchone()      # 診間位置：這個診間最近一次有寫的（同一個診間不會搬）
        v["place"] = place[0] if place else None
        pre = po.arrive(sub)                                 # 開診前的規則：表定開診 + 表上的分鐘 − 路程 = 會通知出門的那一刻
        v["pre"], v["wall"] = None if pre is None else fl.OPENS[sub["time_flag"]] + pre - sub["travel"], wall
        if sub["clinic_date"] != wall.date().isoformat():
            return v
        now, fresh, poll = self.clock(conn, wall)
        rows = find(conn, sub["clinic_date"], sub["time_flag"], sub["room"], wall, sub["section"])
        s = es.load_session(conn, rows[0]["id"], wall) if rows else None
        o = mo.observe(self.ctx or NOCTX, s, now) if s else {"cur": None}
        if o["cur"] is None:
            return dict(v, phase="nodata")
        n, k = sub["n"], sub["n"] - o["cur"]
        v.update(phase="waiting" if k > 0 else "reached", cur=o["cur"], k=k, dl=o["dl"], gone=o["gone"], at=poll,
                 pace=(o["today"], o["usual"]) if o["today"] and o["usual"] else None)
        if not o["called"]:
            v["phase"] = "preopen"
        elif k > 0 and self.ctx and self.ctx["today"] == sub["clinic_date"]:
            got = es.earliest(self.B, self.ctx, s, now, n, sub["mode"], sub["travel"])
            v["eta"], v["late"] = (got[0], got[2]) if got else (None, None)
        if not fresh or (wall - poll).total_seconds() > mo.STALE_MIN * 60:
            v["stale"], v["eta"], v["late"] = poll, None, None      # 資料停住了就不估：估計是從現在算的，燈號卻是 poll 那時候的
        return v

    def status(self, sub, wall, v=None):
        v = v or self.view(sub, wall)
        head, ph, n = label(sub) + (f"（{v['who']}）" if v["who"] else ""), v["phase"], sub["n"]
        place, tip = [f"診間位置：{v['place']}"] if v["place"] else [], [away(v)] if away(v) else []
        if ph == "future":
            return "\n".join([head, f"看診當天才會開始監看（表定 {v['opens']} 開診）。"] + tip + place)
        if ph == "nodata":
            return "\n".join([head, f"官網上還沒有這個診間的叫號資料（表定 {v['opens']} 開診）。"] + tip + place)
        lines = [head, {"preopen": "診間還沒開始叫號。", "waiting": f"目前叫到 {v['cur']} 號，還差 {v['k']} 號。",
                        "reached": f"目前叫到 {v['cur']} 號，已經到或過了 {n} 號。"}[ph]]
        if v["eta"] is not None:
            lines.append(f"預估 {mo.window(v['at'], v['eta'], v['late'])} 之間輪到（最快 {max(v['eta'], 1):.0f} 分鐘後就可能輪到）。"
                         if v["k"] >= mo.SHOW_GAP else "隨時可能輪到。")
        lines += tip
        if v["dl"] is not None:
            lines.append(f"診間公告請在 {mo.hhmm(v['dl'])} 前報到。")
        lines += place
        if v["gone"]:
            lines.append("這個診次已經從官網消失，可能已經結束。")
        if v["stale"]:
            lines.append(f"（資料停在 {v['stale']:%H:%M}，可能不是最新的）")
        return "\n".join(lines)

# ---------- LINE ----------

def valid(secret, body, signature):
    """Webhook 的簽章：用 channel secret 對原始的 body 做 HMAC-SHA256，再 Base64。"""
    want = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()
    return hmac.compare_digest(want, signature or "")


def messages(texts, quick=()):
    """LINE 的訊息物件。一次最多 5 則，多的併進最後一則；快速回覆掛在最後一則，按鈕文字最多 20 個字。
    有卡片版本的（rich()）送卡片，原本的文字當成替代文字（通知預覽用，最多 400 個字）。"""
    texts = texts[:4] + ["\n\n".join(texts[4:])] if len(texts) > 5 else texts
    out = [{"type": "flex", "altText": t[:400], "contents": t.flex} if getattr(t, "flex", None) else {"type": "text", "text": t[:5000]} for t in texts]
    if quick and out:
        out[-1]["quickReply"] = {"items": [{"type": "action", "action": dict(action(q), label=q[:20])} for q in quick[:13]]}
    return out


def call(token, path, body, retry_key=None):
    """呼叫 LINE。回 HTTP 狀態碼；連不上回 0。"""
    head = {"Content-Type": "application/json", "Authorization": "Bearer " + token}
    if retry_key:
        head["X-Line-Retry-Key"] = retry_key
    try:
        with urllib.request.urlopen(urllib.request.Request(API + path, json.dumps(body).encode(), head), timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        print(f"LINE {path} 回 {e.code}：{e.read()[:300].decode(errors='replace')}", flush=True)
        return e.code
    except OSError as e:
        print(f"LINE {path} 連不上：{e}", flush=True)
        return 0


def pusher(token, call=call, wait=time.sleep):
    def push(to, texts):
        """推播。回 True = 送出去了，或是重試也沒用（4xx：被封鎖、額度用完）；False = 下一輪再試。"""
        key = str(uuid.uuid4())                              # 同一個 key 重試，LINE 不會重複送（409 = 之前那次其實有送到）
        for i in range(3):
            code = call(token, "push", {"to": to, "messages": messages(texts)}, key)
            if code == 400 and any(getattr(t, "flex", None) for t in texts):      # LINE 不收這張卡片：改送純文字，通知不能因此掉了
                texts, key = [str(t) for t in texts], str(uuid.uuid4())
                code = call(token, "push", {"to": to, "messages": messages(texts)}, key)
            if code in (200, 409) or 400 <= code < 500:
                return True
            wait(1 + i)
        return False
    return push


def quota(token, fetch=None, ttl=600):
    """回傳一個函式：這個月還能推播幾則（沒有上限或查不到是 None）。查到的結果留 ttl 秒，不要每次訂閱都問 LINE。"""
    def ask(path):
        with urllib.request.urlopen(urllib.request.Request(API + path, headers={"Authorization": "Bearer " + token}), timeout=5) as r:
            return json.load(r)
    fetch, seen = fetch or ask, [0.0, None]

    def left():
        if time.time() - seen[0] > ttl:
            seen[0] = time.time()
            try:
                q = fetch("quota")
                seen[1] = q["value"] - fetch("quota/consumption")["totalUsage"] if q.get("type") == "limited" else None
            except Exception as e:
                print(f"查不到推播額度：{e}", flush=True)
                seen[1] = None
        return seen[1]
    return left


def serve(cdb, bundle, sdb, port):
    secret, token = os.environ.get("LINE_CHANNEL_SECRET"), os.environ.get("LINE_CHANNEL_ACCESS_TOKEN")
    if not (secret and token):
        raise SystemExit("要先設定環境變數 LINE_CHANNEL_SECRET 和 LINE_CHANNEL_ACCESS_TOKEN。")
    bot = Bot(cdb, es.load(bundle), sdb, pusher(token), quota(token))
    with open(os.path.join(HERE, "liff.html"), encoding="utf-8") as fh:      # 表單頁面；LIFF_ID 不是機密，只是 LINE 給這個表單的編號
        page = fh.read().replace("__LIFF_ID__", LIFF_ID).encode()

    def on_event(ev):
        src = ev.get("source", {})
        if ev.get("mode") != "active" or src.get("type") != "user" or ev.get("deliveryContext", {}).get("isRedelivery"):
            return
        uid, wall, kind = src["userId"], datetime.now(TZ), ev.get("type")
        if kind == "unfollow":                               # 封鎖或刪除好友：資料一起刪
            return bot.forget(uid, wall)
        if kind == "follow":
            texts, quick = [WELCOME], ["訂閱", "說明"]
        elif kind == "message":
            msg = ev.get("message", {})
            texts, quick = bot.handle(uid, msg.get("text", "") if msg.get("type") == "text" else "", wall)
        else:
            return
        if call(token, "reply", {"replyToken": ev["replyToken"], "messages": messages(texts, quick)}) == 400:      # 卡片不被接受：改送純文字
            call(token, "reply", {"replyToken": ev["replyToken"], "messages": messages([str(t) for t in texts], quick)})

    class Hook(BaseHTTPRequestHandler):
        def answer(self, code, body=b"", ctype="text/plain"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()

        def do_GET(self):
            path = self.path.split("?")[0].rstrip("/")
            if path == "/liff":
                return self.answer(200, page, "text/html; charset=utf-8")
            if path == "/liff/options":
                return self.answer(200, bot.options(datetime.now(TZ)), "application/json; charset=utf-8")
            if path == "/liff/board":
                return self.answer(200, bot.board(datetime.now(TZ)), "application/json; charset=utf-8")
            self.answer(200)

        def do_POST(self):
            size = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(size) if 0 < size <= 1_000_000 else b""
            ok = valid(secret, body, self.headers.get("x-line-signature"))
            self.answer(200 if ok else 403)                  # 先回 LINE，再慢慢處理
            for ev in json.loads(body).get("events", []) if ok else ():
                try:
                    on_event(ev)
                except Exception:
                    traceback.print_exc()

        def log_message(self, *a):
            pass

    def loop():
        while True:
            try:
                n = bot.step(datetime.now(TZ))
                if n:
                    print(f"{datetime.now(TZ):%H:%M} 推播 {n} 則", flush=True)
            except Exception:
                traceback.print_exc()
            time.sleep(5)

    threading.Thread(target=loop, daemon=True).start()
    print(f"聽 {port} 埠；收集器資料庫 {cdb}，自己的資料庫 {sdb}", flush=True)
    ThreadingHTTPServer(("", port), Hook).serve_forever()


def chat(cdb, bundle, at):
    """在終端機對話，把資料庫備份裡的某一天當現場。每說一句話過 1 分鐘；空白行 = 等 1 分鐘；+30 = 等 30 分鐘。"""
    wall = datetime.fromisoformat(at).replace(tzinfo=TZ)
    bot = Bot(cdb, es.load(bundle), ":memory:")
    bot.push = lambda to, texts: [print(f"  【推播 {wall:%H:%M}】{t}") for t in texts] is not None
    print("訂閱、查詢、我到了、已叫到、取消、換模式、刪除我的資料。空白行 = 等 1 分鐘，+30 = 等 30 分鐘，Ctrl-D 結束。")
    while True:
        try:
            line = input(f"[{wall:%m/%d %H:%M}] ").strip()
        except EOFError:
            return print()
        skip = re.fullmatch(r"\+(\d+)", line)
        if line and not skip:
            texts, quick = bot.handle("chat", line, wall)
            print("\n".join("  " + x for t in texts for x in t.split("\n")) + (f"\n  〔{'｜'.join(quick)}〕" if quick else ""))
        for _ in range(int(skip[1]) if skip else 1):
            wall += timedelta(minutes=1)
            bot.step(wall)


# ---------- 自我檢查 ----------

def selftest():
    import sqlite3
    import tempfile
    assert valid("secret", b'{"events":[]}', base64.b64encode(hmac.new(b"secret", b'{"events":[]}', hashlib.sha256).digest()).decode())
    assert not valid("secret", b'{"events":[1]}', "x") and not valid("secret", b"", None)
    m = messages(["a"] * 7, ["訂閱", "查" * 30])
    assert len(m) == 5 and m[4]["text"] == "a\n\na\n\na" and len(m[4]["quickReply"]["items"][1]["action"]["label"]) == 20 and "quickReply" not in m[0]
    # 卡片：有卡片版本的送 flex，原本的文字當替代文字（最多 400 字）；快速回覆照樣掛在最後一則
    m = messages([HELP], ["訂閱"])
    assert m[0]["type"] == "flex" and m[0]["contents"]["type"] == "bubble" and len(m[0]["altText"]) == 400 and "quickReply" in m[0]
    assert all(x in HELP for x in ("1. 訂閱", "4. 已叫到", "少等", "不過號", "重新插卡", "不是臺中榮總的官方服務", "刪除我的資料")) and json.dumps(m)
    # 查詢的卡片：標題和顏色跟著狀態走，進度條是 目前叫到／你的號碼
    V = lambda phase, state=None, **kw: dict({"sub": {"clinic_date": "2026-11-23", "time_flag": "A", "room": "127", "n": 40, "travel": 20, "mode": "少等", "state": state or {}},
                                              "who": "心臟內科 王小明醫師", "place": "門診大樓前棟三樓", "pre": None, "wall": datetime(2026, 11, 23, 9, 0, tzinfo=TZ), "opens": "08:30", "phase": phase, "cur": None, "k": None, "eta": None, "late": None, "dl": None, "gone": False, "stale": None, "at": None, "pace": None}, **kw)
    head = lambda v: (card(v)["header"]["contents"][0]["text"], card(v)["header"]["backgroundColor"])
    wait = V("waiting", cur=10, k=30, eta=42.4, late=70.2, dl=11 * 60 + 30, pace=(4.2, 3.5), at=datetime(2026, 11, 23, 9, 0, tzinfo=TZ))
    assert head(wait) == ("還不用出門", BLUE) and head(V("waiting", {"left": True}, cur=30, k=10)) == ("該出門了", AMBER)
    assert head(V("waiting", {"left": True, "arrived": True}, cur=30, k=10)) == ("已到現場，等叫號", GREEN) and head(V("preopen", cur=0, k=40)) == ("還沒開始叫號", SLATE)
    assert head(V("reached", cur=40, k=0)) == ("叫到你的號碼了", GREEN) and head(V("reached", cur=45, k=-5)) == ("已經過號", RED)
    assert head(V("future")) == ("看診當天開始監看", SLATE) and head(V("nodata")) == ("還沒有叫號資料", SLATE) and head(dict(wait, stale=wait["at"])) == ("資料延遲中", SLATE)
    flat = json.dumps(card(wait), ensure_ascii=False)
    assert all(x in flat for x in ('"width": "25%"', "還差 30 號", "預估 09:42～10:15 輪到", "最快 42 分鐘後就可能輪到", "11:30 前", "每號約 4.2 分鐘（平常 3.5）", "資料時間 09:00", "我到了", "心臟內科 王小明醫師", "診間位置", "門診大樓前棟三樓", "11/23（一）上午 第 127 診 40 號"))
    near = json.dumps(card(V("waiting", cur=36, k=4, eta=3, late=20.0, at=wait["at"])), ensure_ascii=False)
    assert "隨時可能輪到" in near and "預估" not in near and "分鐘後就可能" not in near          # 不到 SHOW_GAP 號不講時間
    assert '"width"' not in json.dumps(card(V("preopen", cur=0, k=40))["body"]["contents"][1]) and "已叫到" in json.dumps(card(V("reached", cur=45, k=-5)), ensure_ascii=False)
    # 還可以離開多久：人在現場講最晚幾點回來（不到 SHOW_GAP 號就請他留著）；還沒出門講預計幾點該出門；已經在路上不講
    assert away(wait) == "預計 09:22 左右該出門，會依實際進度調整，時間到會通知你。" and "預計 09:22" in flat           # 9:00 + 42 − 路程 20
    assert away(dict(wait, sub=dict(wait["sub"], state={"left": True, "arrived": True}))) == "要離開一下的話，請在 09:42 前回到診間。"
    assert away(V("waiting", {"left": True, "arrived": True}, cur=36, k=4, eta=3, at=wait["at"])) == "請留在診間附近。"
    assert away(V("waiting", {"left": True, "arrived": True}, cur=36, k=4, at=wait["at"])) == "隨時可能輪到，請留在診間附近。"      # 沒有估計時上面沒有那一行
    assert away(V("waiting", {"left": True, "arrived": True}, cur=32, k=8, eta=2.9, at=wait["at"])) == "隨時可能輪到，請留在診間附近。"      # 還差 8 號但最快只要 3 分鐘
    assert away(V("waiting", {"left": True}, cur=30, k=10, eta=20, at=wait["at"])) is None and away(dict(wait, stale=wait["at"])) is None
    assert "預計 09:10 左右該出門" in away(dict(wait, dl=9 * 60 + 30))                # 公告 09:30 前報到、路程 20 分：不能講比 09:10 晚
    assert away(V("future", pre=8 * 60 + 5)) == "預計 08:05 左右該出門，會依實際進度調整，時間到會通知你。" and away(V("future")) is None
    assert away(V("preopen", cur=0, k=40, pre=9 * 60 + 30)) and away(V("preopen", cur=0, k=40, pre=8 * 60 + 5)) is None      # 時間已經過了就不講
    # 通知、歡迎、問提醒方式都是卡片；文字一個字不改，當替代文字
    nc = note_card("leave", wait["sub"], "心臟內科 王小明醫師", "該出門了。目前叫到 58 號，你是 62 號。")
    assert [x["text"] for x in nc["header"]["contents"]] == ["該出門了", "心臟內科 王小明醫師", "11/23（一）上午 第 127 診 40 號"] and nc["header"]["backgroundColor"] == AMBER
    assert nc["body"]["contents"][0]["text"] == "目前叫到 58 號，你是 62 號。" and [b["action"]["text"] for b in nc["footer"]["contents"]] == ["我到了", "查詢"]
    assert set(KINDS) == {"leave", "near", "called", "passed", "ended", "stale", "doctor", "drift", "closing"} and WELCOME.flex and ASK_MODE.flex and "少等：" in ASK_MODE
    # 「訂閱」：有表單時，快速回覆和卡片的按鈕都開表單（跟選單一樣）；其他按鈕照舊送文字；沒有表單就送文字
    global LIFF_ID
    assert messages(["a"], ["訂閱", "查詢"])[0]["quickReply"]["items"][0]["action"] == {"type": "message", "label": "訂閱", "text": "訂閱"}
    LIFF_ID = "1234-abcd"
    q = messages(["a"], ["訂閱", "查詢"])[0]["quickReply"]["items"]
    assert q[0]["action"] == {"type": "uri", "label": "訂閱", "uri": "https://liff.line.me/1234-abcd"} and q[1]["action"]["type"] == "message"
    assert button("訂閱")["action"]["type"] == "uri" and button("更新", "查詢")["action"] == {"type": "message", "label": "更新", "text": "查詢"}
    assert button("查即時叫號")["action"]["uri"] == "https://liff.line.me/1234-abcd?board=1" and "查其他診間" in json.dumps(card(wait), ensure_ascii=False)
    assert help_card()["footer"]["contents"][0]["action"]["type"] == "uri" and note_card("ended", wait["sub"], "", "x")["footer"]["contents"][0]["action"]["type"] == "uri"
    LIFF_ID = ""
    # 卡片被 LINE 拒絕（400）：同一則改用純文字再送一次，通知不能掉
    sent = []
    fake = lambda token, path, body, key: sent.append(body["messages"][0]["type"]) or (400 if body["messages"][0]["type"] == "flex" else 200)
    assert pusher("tok", fake, lambda s: None)("U", [rich("文字", nc)]) and sent == ["flex", "text"]
    assert norm(" １２７診 ") == "127診" and number("第 35 號", 500) == 35 and number("0", 500) is None and number("abc", 500) is None
    at = lambda h, m, d=23: datetime(2026, 11, d, h, m, tzinfo=TZ)           # 11/23 是週一
    assert list(whens(at(8, 0))) == ["今天上午", "今天下午", "明天上午", "明天下午"]
    assert whens(at(8, 0, 27))["11/30（一）下午"] == ("2026-11-30", "P") and list(whens(at(8, 0, 28))) == ["11/30（一）上午", "11/30（一）下午"]
    # 推播：5xx 重試、同一個 key；4xx 不重試；一直失敗回 False
    seen, codes = [], [500, 0, 200]
    push = pusher("tok", lambda token, path, body, key: seen.append(key) or codes.pop(0), lambda s: None)
    assert push("U", ["x"]) and len(seen) == 3 and len(set(seen)) == 1
    assert pusher("tok", lambda *a: 429, lambda s: None)("U", ["x"]) and not pusher("tok", lambda *a: 500, lambda s: None)("U", ["x"])

    # 推播額度：有上限就回剩幾則，結果會留著不重問；沒有上限或查不到是 None
    asked = []
    left = quota("tok", lambda path: asked.append(path) or {"quota": {"type": "limited", "value": 200}, "quota/consumption": {"totalUsage": 190}}[path])
    assert left() == 10 and left() == 10 and asked == ["quota", "quota/consumption"]
    import contextlib
    import io
    with contextlib.redirect_stdout(io.StringIO()):                          # 查不到的那一次會印一行，這裡不用看
        assert quota("tok", lambda path: {"type": "none"})() is None and quota("tok", lambda path: 1 / 0)() is None

    # 假的收集器資料庫：127 診以前出現過；2892 診今天掛了兩個科別
    path = os.path.join(tempfile.mkdtemp(), "c.db")
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE sessions (id INTEGER PRIMARY KEY, clinic_date, time_flag, room, section, section_name, room_place, doctor, notice, first_seen, last_seen);
        CREATE TABLE observations (id INTEGER PRIMARY KEY, session_id, ts, seen_since, cur_seq, tot_seq, cur_waiting, delay_waiting, max_delay_seq, doctor, reg_seq, case_no, finish_code);
        CREATE TABLE notice_changes (id INTEGER PRIMARY KEY, session_id, ts, notice);
        CREATE TABLE polls (id INTEGER PRIMARY KEY, started_at, finished_at, sections_ok, sections_fail, records, changes, failed_sections);
        CREATE TABLE sections (code TEXT PRIMARY KEY, name, group_name, updated_at);
        INSERT INTO sections VALUES ('GI', '胃腸肝膽科', '內科系門診', NULL);""")
    poll = lambda t: c.execute("INSERT INTO polls (started_at, finished_at, records) VALUES (?,?,1)", (iso(t), iso(t))) and c.commit()
    sess = lambda sid, room, sec, t0, t1, d="2026-11-23": c.execute(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?)", (sid, d, "A", room, sec, sec + "科", "", "王" + sec, None, iso(t0), iso(t1))) and c.commit()
    obs = lambda sid, t, cur: c.execute("INSERT INTO observations (session_id, ts, cur_seq, tot_seq, cur_waiting, doctor) VALUES (?,?,?,?,?,?)",
                                        (sid, iso(t), cur, 40, 5, "王")) and c.commit()
    sess(1, "127", "CV", at(8, 0, 20), at(12, 0, 20), "2026-11-20")
    sess(2, "2892", "ORT", at(8, 0), at(12, 0))
    sess(3, "2892", "PEDO", at(8, 0), at(12, 0))
    doc = lambda sid, room, name, t0, d: c.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                                   (sid, d, "A", room, "GI", "胃腸肝膽科", "", name, None, iso(t0), iso(t0 + timedelta(hours=4)))) and c.commit()
    doc(20, "301", "陳大文", at(8, 0, 16), "2026-11-16")                         # 上週一上午：陳大文在 301，陳小華在 302
    doc(21, "302", "陳小華", at(8, 0, 16), "2026-11-16")
    doc(22, "305", "陳大文", at(8, 0, 19), "2026-11-19")                         # 週四上午他在別的診間
    pushed = []
    bot = Bot(path, None, ":memory:", lambda to, texts: pushed.append((to, texts)) or True)
    bot.ctx = dict(NOCTX, today="2026-11-23")
    say = lambda text, t, uid="U1": bot.handle(uid, text, t)
    subs = lambda uid="U1": st.active(bot.db, uid)

    # 訂閱：一步一步問，答錯再問同一題；第一次要問提醒方式
    assert say("你好", at(7, 20))[0] == [HELP] and "沒有進行中" in say("查詢", at(7, 20))[0][0]
    LIFF_ID = "1234-abcd"                                                    # 有表單：沒訂閱按「查詢」給一張可以開即時叫號頁的卡片
    got = say("查詢", at(7, 20))[0][0]
    assert "沒有進行中" in got and [x["action"]["uri"][-8:] for x in got.flex["footer"]["contents"]] == ["?board=1", "234-abcd"]
    LIFF_ID = ""
    assert say("訂閱", at(7, 20))[1][0] == "今天上午" and "請從下面" in say("後天", at(7, 20))[0][0]
    assert "診間號碼" in say("今天上午", at(7, 20))[0][0] and "找不到第 9999 診" in say("9999", at(7, 20))[0][0]
    # 用醫師的名字找診間。找不到：講他最近在哪幾個時段；名字只打一部分、有好幾位：問是哪一位
    texts, _ = say("王CV 醫師", at(7, 20))
    assert "找不到「王CV」醫師今天上午的門診。最近的門診在：週五上午。" in texts[0] and "請確認名字" in say("張三", at(7, 20))[0][0]
    texts, quick = say("陳", at(7, 20))
    assert texts == ["是哪一位？"] and quick == ["陳大文 胃腸肝膽科 301診", "陳小華 胃腸肝膽科 302診", "取消"]
    assert "請從下面選" in say("第一個", at(7, 20))[0][0]
    texts, _ = say(quick[0], at(7, 20))                                      # 官網上還看不到：用上週一上午的診間（不是週四的 305）
    assert "陳大文醫師（胃腸肝膽科），依過去的紀錄，今天上午在第 301 診" in texts[0] and bot.talk["U1"]["step"] == "n"
    for text in ("訂閱", "今天上午"):                                        # 重來一次，下面改用診間號碼訂閱
        say(text, at(7, 20))
    assert "看診號" in say("第１２７診", at(7, 20))[0][0] and "請輸入看診號" in say("不知道", at(7, 20))[0][0]
    assert say("8號", at(7, 20))[1][3] == "30 分鐘" and "1 到 180" in say("很遠", at(7, 20))[0][0] and "1 到 180" in say("1.5小時", at(7, 20))[0][0]
    assert say("120", at(7, 20)) == ([ASK_MODE], ["少等", "不過號"]) and "請選" in say("隨便", at(7, 20))[0][0]
    texts, quick = say("少等", at(7, 20))        # 路程 120 分鐘：照表 06 點多就該出門，訂閱的回覆裡直接講，不用推播
    assert "已訂閱：11/23（一）上午 第 127 診 8 號，路程 120 分鐘，少等" in texts[0] and "比較粗略" in texts[0]
    assert len(texts) == 2 and "叫號資料" not in texts[0] and "該出門了" in texts[1] and subs()[0]["state"]["left"] and not pushed and "U1" not in bot.talk
    assert "還沒有這個診間" in say("查詢", at(7, 21))[0][0]
    # 再訂閱一次會取代原本的；第二次不問提醒方式。路程 30 分鐘、8 號：08:0x 才該出門
    for text in ("訂閱", "今天上午", "127", "8", "30 分鐘"):
        texts, _ = say(text, at(6, 50))
    assert "原本 11/23（一）上午 第 127 診 8 號 的提醒已經取消" in texts[0] and "上次選的「少等」" in texts[0] and len(texts) == 1 and len(subs()) == 1
    assert "還沒有這個診間的叫號資料" in texts[0]
    # 監看：07:30 前收集器沒在跑，不算延遲，也還不到出門時間
    assert bot.step(at(6, 55)) == 0 and not pushed
    due = fl.OPENS["A"] + po.arrive(subs()[0]) - 30                          # 規則成立的時間（從 0 點起算的分鐘）
    t1 = at(0, 0) + timedelta(minutes=int(due) + 1)
    poll(t1 - timedelta(minutes=2))
    assert bot.step(t1 - timedelta(minutes=2)) == 0
    poll(t1)                                                                 # 診次還沒出現在官網，照樣通知；同一輪不重複
    assert bot.step(t1) == 1 and pushed[-1][0] == "U1" and "還沒開始叫號" in pushed[-1][1][0] and bot.step(t1) == 0
    # 推播送不出去：狀態不存，下一輪再判斷
    bot.push = lambda to, texts: False
    for text in ("訂閱", "今天上午", "127", "8", "30", "少等"):
        say(text, at(7, 0), "U2")
    poll(t1 + timedelta(minutes=1))
    bot.step(t1 + timedelta(minutes=1))
    assert not subs("U2")[0]["state"].get("left")
    bot.push = lambda to, texts: pushed.append((to, texts)) or True
    poll(t1 + timedelta(minutes=2))
    assert bot.step(t1 + timedelta(minutes=2)) == 1 and pushed[-1][0] == "U2" and subs("U2")[0]["state"]["left"]
    # 我到了 → 燈號到了通知進診間，訂閱結束，使用者 ID 清掉
    assert "不會再提醒你出門" in say("我到了", at(8, 20))[0][0] and subs()[0]["state"]["arrived"]
    sess(4, "127", "CV", at(8, 5), at(8, 40))
    obs(4, at(8, 30), 3), obs(4, at(8, 40), 8), poll(at(8, 30)), poll(at(8, 40))
    keep, es.earliest = es.earliest, lambda *a: (12.0, 5, 30.0)                    # 這裡沒有模型；只看查詢怎麼講
    got = say("查詢", at(8, 31), "U2")[0][0]
    assert "還差 5 號。\n隨時可能輪到。" in got and got.flex["type"] == "bubble" and "還差 5 號" in json.dumps(got.flex, ensure_ascii=False)       # 文字和卡片是同一份數字
    late = say("查詢", at(8, 37), "U2")[0][0]                                  # 資料停在 08:30：不估，只講資料可能不是最新的
    assert "隨時可能輪到" not in late and "資料停在 08:30" in late
    view, bot.view = bot.view, lambda sub, wall: V("waiting", {"left": True, "arrived": True}, cur=40 - gap, k=gap, eta=3.0, late=9.0, at=wait["at"])
    sid = subs("U2")[0]
    for gap, want in ((1, False), (mo.NEAR, False), (mo.NEAR + 1, True)):      # 已經在 5 號以內按「我到了」：不說還差 5 號會通知
        assert ("還差 5 號和" in bot.act("U2", "我到了", sid, at(8, 37))[0][0]) is want
    st.save(bot.db, sid["id"], sid["state"], [], iso(at(8, 37)))
    bot.view = view
    es.earliest = keep
    # 即時叫號頁的燈號：鍵和表單的清單對得起來，一分鐘只算一次；資料停住會標出來
    b = json.loads(bot.board(at(8, 31)))
    assert b["at"] == "08:30" and not b["stale"] and b["live"]["今天上午|127|CV科"]["cur"] == 3 and b["live"]["今天上午|127|CV科"]["t"] == "08:30"
    assert bot.board(at(8, 31, 23).replace(second=40)) is bot.board(at(8, 31)) and json.loads(bot.board(at(8, 37)))["stale"]
    n = len(pushed)
    assert bot.step(at(8, 40)) == 2 and {to: t[0] for to, t in pushed[n:]}["U1"] == "【上午 第 127 診 CV科 王CV醫師】燈號到 8 號了，請進診間。" and pushed[-1][1][0].flex["header"]["contents"][0]["text"] == "叫到你的號碼了" and not subs() and not subs("U2")
    assert bot.db.execute("SELECT count(*) FROM subscriptions WHERE line_id IS NOT NULL").fetchone()[0] == 0
    assert "謝謝回報" in say("已叫到", at(8, 41))[0][0] and "沒有進行中" in say("查詢", at(8, 41))[0][0]      # 結束之後才按：照樣記成回報
    assert [tuple(r) for r in bot.db.execute("SELECT sub_id, kind FROM feedback ORDER BY id")][-1] == (list(bot.recent["U1"])[0], "called")
    # 號碼已經過了：講規則，不訂閱。診次結束或官網上沒有：不訂閱
    for text in ("訂閱", "今天上午", "127"):
        texts, _ = say(text, at(8, 41))
    assert "（CV科 王CV醫師）" in texts[0] and "過了 8 號" in say("8", at(8, 41))[0][0] and "路程" not in say("取消", at(8, 41))[0][0]
    for text in ("訂閱", "今天上午"):
        say(text, at(9, 0))
    assert "已經結束了" in say("127", at(9, 0))[0][0]
    c.execute("INSERT INTO sessions VALUES (9,'2026-11-20','A','55','X','X科','','王',NULL,?,?)", (iso(at(8, 0, 20)), iso(at(9, 0, 20)))) and c.commit()
    assert "官網上沒有叫號資料" in say("55", at(9, 30))[0][0] and say("取消", at(9, 30))[0] == ["好，這次先不訂閱。"]
    # 表單：清單裡有今天看得到的和依過去紀錄猜的；送出的那一行字照樣每一項都檢查
    o = json.loads(bot.options(at(7, 30)))
    assert [x["label"] for x in o["slots"]] == ["今天上午"] and o["travels"] == list(TRAVELS) and o["modes"] == ["少等", "不過號"]
    assert {"d": "陳大文", "s": "胃腸肝膽科", "g": "內科系門診", "r": "301", "guess": True} in o["slots"][0]["doctors"]
    assert not any(x["r"] == "305" for x in o["slots"][0]["doctors"])           # 週四的診間不會出現在週一
    sent = "訂閱 今天上午 陳大文 301診 12號 路程20分 不過號"                  # liff.html 的 message() 送的就是這樣
    texts, _ = say(sent, at(7, 30), "U5")
    assert "已訂閱：11/23（一）上午 第 301 診 12 號（胃腸肝膽科 陳大文醫師），路程 20 分鐘，不過號" in texts[0] and "過去的門診推測" in texts[0]
    assert [x["text"] for x in texts[0].flex["header"]["contents"]] == ["訂閱成功", "胃腸肝膽科 陳大文醫師", "11/23（一）上午 第 301 診 12 號"]
    assert subs("U5")[0]["state"]["doctor"] == "陳大文" and st.mode_of(bot.db, "U5") == "不過號" and "U5" not in bot.talk
    assert "看不懂" in say("訂閱 今天上午 陳大文", at(7, 30), "U5")[0][0] and "看不懂" in say("訂閱 " + "()第" * 1600, at(7, 30), "U5")[0][0]
    assert "看不懂" in say(sent.replace("陳大文", "陳" * 100), at(7, 30), "U5")[0][0]      # 太長的不處理（沒擋的話會回「不在清單裡」）
    assert "看不懂" in say(sent.replace("12號", "0號"), at(7, 30), "U5")[0][0] and "看不懂" in say(sent.replace("不過號", "隨便"), at(7, 30), "U5")[0][0]
    assert "已訂閱" in say(sent.replace("陳大文", "陳大文（胃腸肝膽科）"), at(7, 30), "U5")[0][0] and len(subs("U5")) == 1      # 帶科別也認得；同一個診次再訂 = 取代
    assert "不在清單裡" in say(sent.replace("陳大文", "陳大文（骨科）"), at(7, 30), "U5")[0][0]
    assert "不在清單裡" in say(sent.replace("301", "999"), at(7, 30), "U5")[0][0] and len(subs("U5")) == 1
    say("取消", at(7, 30), "U5")
    # 按鈕上有全形括號（下週一的診次）：使用者的字被轉成半形之後還是要認得
    assert "看哪一位醫師" in say("訂閱", at(9, 0, 27), "U5")[0][0] or "看哪一位醫師" in say("11/30（一）上午", at(9, 0, 27), "U5")[0][0]
    say("取消", at(9, 0, 27), "U5")

    # 用名字訂閱（診間是猜的）：記下醫師；當天那個診間出現別的醫師 → 提醒
    for text in ("訂閱", "今天上午", "陳大文", "9", "30"):
        texts, _ = say(text, at(8, 41), "U4")
    for text in ("少等",):
        texts, _ = say(text, at(8, 41), "U4")
    assert "第 301 診 9 號（胃腸肝膽科 陳大文醫師）" in texts[0] and "依 陳大文 醫師過去的門診推測" in texts[0]
    assert subs("U4")[0]["state"]["doctor"] == "陳大文" and subs("U4")[0]["section"] is None
    doc(23, "301", "林小美", at(8, 30), "2026-11-23")
    obs(23, at(8, 39), 0)
    c.execute("UPDATE observations SET doctor='林小美' WHERE session_id=23") and c.commit()
    c.execute("UPDATE sessions SET last_seen=? WHERE id=23", (iso(at(8, 42)),)) and c.commit()
    n = len(pushed)
    poll(at(8, 42))
    bot.step(at(8, 42))
    assert any(to == "U4" and "看診醫師換成 林小美 醫師" in t[0] for to, t in pushed[n:]), pushed[n:]
    say("取消", at(8, 42), "U4")
    # 官網上看得到的：直接用那個診次，認定科別。名字符合好幾位就問
    for text in ("訂閱", "今天上午"):
        say(text, at(8, 42), "U4")
    assert say("王", at(8, 42), "U4")[1] == ["王ORT ORT科 2892診", "王PEDO PEDO科 2892診", "王CV CV科 127診", "取消"]
    assert "第 2892 診（PEDO科 王PEDO醫師）" in say("王PEDO PEDO科 2892診", at(8, 42), "U4")[0][0] and bot.talk["U4"]["section"] == "PEDO"
    say("取消", at(8, 42), "U4")

    # 資料延遲：只講一次。同一個診間兩個科別：問是哪一科，訂閱記住科別
    for text in ("訂閱", "今天上午", "2892"):
        texts, quick = say(text, at(8, 42))
    assert "兩個科別" in texts[0] and quick == ["ORT科 王ORT醫師", "PEDO科 王PEDO醫師"]
    obs(3, at(8, 35), 0)                                                     # 還沒開始叫號，最末號 40：45 號照樣訂閱，但提醒確認
    for text in ("PEDO科 王PEDO醫師", "45", "30"):
        texts, _ = say(text, at(8, 42))
    assert "（PEDO科 王PEDO醫師）" in texts[0] and "最末號是 40 號" in texts[0] and subs()[0]["section"] == "PEDO"
    n = len(pushed)
    assert bot.step(at(9, 0)) == 1 and "資料可能延遲" in pushed[-1][1][0] and bot.step(at(9, 1)) == 0
    # 換模式、已叫到、刪除我的資料、過期的訂閱
    say("換模式", at(9, 2))
    assert "改成「不過號」" in say("不過號", at(9, 2))[0][0] and subs()[0]["mode"] == "不過號"
    assert "謝謝回報，11/23（一）上午 第 2892 診 45 號 的提醒結束了" in say("已叫到", at(9, 3))[0][0] and not subs()      # 127 那筆回報過了，不再問
    assert bot.db.execute("SELECT kind FROM feedback ORDER BY id").fetchall()[-1][0] == "called"
    # 一個人好幾個訂閱：同一個診間的兩個科別各訂一筆。查詢全部都講；我到了、取消要問是哪一個
    for text in ("訂閱", "今天上午", "2892", "ORT科 王ORT醫師", "30", "20", "少等", "訂閱", "今天上午", "2892", "PEDO科 王PEDO醫師", "45", "20"):
        texts, _ = say(text, at(9, 4), "U3")
    a, b = subs("U3")
    assert (a["section"], a["n"], b["section"], b["n"]) == ("ORT", 30, "PEDO", 45) and "已經取消" not in texts[0]
    got = say("查詢", at(9, 5), "U3")[0][0]
    assert got.count("第 2892 診") == 2 and got.flex["type"] == "carousel" and len(got.flex["contents"]) == 2                    # 兩個訂閱：兩張卡片左右滑
    texts, quick = say("我到了", at(9, 5), "U3")
    assert texts == ["是哪一個？"] and quick == ["11/23上午 2892診 30號", "11/23上午 2892診 45號", "取消"]
    assert "請從下面選" in say("第一個", at(9, 5), "U3")[0][0] and "不會再提醒" in say(quick[1], at(9, 5), "U3")[0][0]
    assert [x["state"].get("arrived") for x in subs("U3")] == [None, True]
    assert "不會再提醒" in say("我到了", at(9, 5), "U3")[0][0] and all(x["state"]["arrived"] for x in subs("U3"))      # 只剩一筆還沒到：不用問
    assert say("取消", at(9, 6), "U3")[1][:2] == quick[:2] and say("取消", at(9, 6), "U3")[0] == ["好。"] and len(subs("U3")) == 2
    # 上午那筆燈號到了、已經結束；之後按「已叫到」不能直接算到另一筆頭上，要問
    st.save(bot.db, a["id"], a["state"], [], iso(at(9, 7)), done=True)
    bot.recent["U3"] = {a["id"]: set()}
    assert say("已叫到", at(9, 8), "U3")[1][:2] == ["11/23上午 2892診 45號", "11/23上午 2892診 30號"]
    assert "這筆提醒已經結束了" in say("11/23上午 2892診 30號", at(9, 8), "U3")[0][0] and [x["id"] for x in subs("U3")] == [b["id"]]
    assert "45 號 的提醒結束了" in say("已叫到", at(9, 9), "U3")[0][0] and not subs("U3")
    # 同一個診次再訂一次才取代；同時最多 MAX_SUBS 個
    for text in ("訂閱", "今天上午", "2892", "ORT科 王ORT醫師", "30", "20", "訂閱", "今天上午", "2892", "ORT科 王ORT醫師", "31", "20"):
        texts, _ = say(text, at(9, 10), "U3")
    assert "原本 11/23（一）上午 第 2892 診 30 號 的提醒已經取消" in texts[0] and [x["n"] for x in subs("U3")] == [31] and "只剩" not in texts[0]
    bot.quota = lambda: 3                                                    # 額度快用完：訂閱的回覆裡講
    for text in ("訂閱", "今天上午", "2892", "ORT科 王ORT醫師", "32", "20"):
        texts, _ = say(text, at(9, 10), "U3")
    assert "只剩 3 則" in texts[0] and [x["n"] for x in subs("U3")] == [32]
    bot.quota = lambda: None
    global MAX_SUBS
    keep, MAX_SUBS = MAX_SUBS, 1
    assert "同時最多 1 個訂閱" in say("訂閱", at(9, 11), "U3")[0][0] and "U3" not in bot.talk
    MAX_SUBS = keep
    assert "已取消 11/23（一）上午 第 2892 診 32 號" in say("取消", at(9, 12), "U3")[0][0] and not subs("U3")
    for text in ("訂閱", "明天上午", "127", "8", "30"):
        say(text, at(9, 4))
    assert "看診當天才會開始監看" in say("查詢", at(9, 5))[0][0]
    bot.ctx = dict(NOCTX, today="2026-11-25")
    assert bot.step(at(9, 0, 25)) == 0 and not subs()                        # 隔兩天才醒來：過期的直接結束，不通知
    say("訂閱", at(9, 0, 25))
    assert "已經刪除" in say("刪除我的資料", at(9, 0, 25))[0][0] and st.mode_of(bot.db, "U1") is None and "U1" not in bot.talk
    assert "今天沒有支援的門診" in say("訂閱", at(9, 0, 28))[0][0]
    # 科別和醫師：盡量找，不亂猜
    conn = es.ro(path)
    S = lambda room, date="2026-11-23", section=None, doctor=None: {"clinic_date": date, "time_flag": "A", "room": room, "section": section,
                                                                     "state": {"doctor": doctor} if doctor else {}}
    assert whom(conn, S("2892", section="PEDO"), at(9, 0)) == ("PEDO科", "王PEDO")                 # 官網上已經有這個診次：用它的
    assert whom(conn, S("301", "2026-11-30", doctor="陳大文"), at(9, 0)) == ("胃腸肝膽科", "陳大文")   # 還沒出現：醫師是訂閱時記的，科別看他在這個診間掛過的
    assert whom(conn, S("2892", "2026-11-30"), at(9, 0)) == (None, None)                           # 這個診間掛過兩個科、也不知道醫師：都不寫
    assert "門診大樓前棟三樓" in json.dumps(card(V("future")), ensure_ascii=False) and "診間位置" not in json.dumps(card(V("future", place=None)), ensure_ascii=False)
    c.execute("UPDATE sessions SET room_place='門診大樓前棟三樓' WHERE id=1") and c.commit()                 # 127 診以前出現過，有寫位置
    v = bot.view(dict(S("127", "2026-11-30"), n=5, travel=20, mode="少等"), at(9, 0))
    assert v["place"] == "門診大樓前棟三樓" and v["phase"] == "future" and bot.status(v["sub"], at(9, 0), v).endswith("診間位置：門診大樓前棟三樓")
    assert named("一般牙科", "不指定醫師") == "一般牙科 不指定醫師" and named(None, "王小明") == "王小明醫師" and named(None, None) == ""
    print("selftest OK")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", nargs="?", choices=("serve", "chat"))
    ap.add_argument("db", nargs="?", help="收集器的資料庫（唯讀）")
    ap.add_argument("bundle", nargs="?")
    ap.add_argument("store", nargs="?", help="serve：Agent 自己的資料庫")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--at", help='chat：從什麼時候開始，例如 "2026-11-25 07:50"')
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    if a.cmd == "serve" and a.db and a.bundle and a.store:
        return serve(a.db, a.bundle, a.store, a.port)
    if a.cmd == "chat" and a.db and a.bundle and a.at:
        return chat(a.db, a.bundle, a.at)
    ap.error("用法見檔案開頭，或用 --selftest")


if __name__ == "__main__":
    main()
