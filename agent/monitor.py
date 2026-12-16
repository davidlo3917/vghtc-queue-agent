#!/usr/bin/env python3
"""監看迴圈：每一輪替每個訂閱決定要不要通知（DESIGN.md Algorithm 1）。

    python3 agent/monitor.py replay <db> <bundle.pkl> <日期>     # 把過去某一天當成現場重播，印通知的時間軸和統計，約 5 分鐘
    python3 agent/monitor.py --selftest

三層
- tick(訂閱, 狀態, 這一輪看到的, 現在)：純函式，不讀不寫。回傳 (新狀態, [(種類, 文字)], 結束了沒)。規則都在這裡。
- observe(...)：從診次的紀錄整理出「這一輪看到的」，只看現在以前的紀錄。
- round_(...)：一輪。把所有訂閱要問模型的題目合起來算一次（一次問 1 題或 50 題都是約 0.2 秒）。
現場的常駐迴圈和 LINE 推播在 agent/linebot.py；這裡用 replay 驗證規則。

規則（依判斷順序）
1. 收集器超過 STALE_MIN 分鐘沒有新的一輪：不做任何判斷，只通知一次「資料可能延遲」。
2. 燈號走到或超過使用者的號碼：
   - 按過「我到了」→ 通知輪到了，結束。
   - 已經通知過出門但沒按「我到了」→ 不知道人到了沒，兩種情況都講，結束。
   - 還沒通知過（燈號一口氣跳過去）→ 通知過號和重新報到的規則；繼續看到診次結束。
3. 診次從官網消失（超過 GONE_MIN 分鐘沒再出現）：結束。號碼沒走到的話通知一聲。
4. 人已經在現場（按過「我到了」）：不再催出門。燈號走進還差 NEAR 號以內的那一輪通知一次「快輪到了」，
   給在附近走動的人回診間（2026-12-16 加）；按「我到了」的時候已經在 NEAR 號以內就不發，他剛看過進度。然後等第 2 點。
5. 事件（每個訂閱最多 MAX_EVENTS 則）：醫師換人（COOLDOWN 分鐘內不重複）；今天比這位醫師平常快或慢超過 DRIFT、
   過了最晚報到時間（沒公告是 12:00／17:00）而且現場沒人在等，這兩種各只講一次。
   公告的最晚報到時間不另外推播：出門通知裡會帶，而且時間到了規則本身就會叫人出門（Algorithm 1 原本列為事件；
   2026-11-28 重播 11/25，150 個訂閱裡有 24 個因此多收一則不需要做任何事的通知，所以拿掉）。
6. 出門（只通知一次）：
   - 「最快還要多久」≤ 路程（agent/estimate.py）。
   - 公告寫了最晚報到時間，現在出發才趕得上。
   - 還沒開始叫號（診次還沒出現在官網也算）：照 agent/preopen.py 的表，這個號碼最早大概幾點輪到，
     就在「那個時間 − 路程」通知。只看號碼、午別、路程；不照表定時間開診的診間和太後面的號碼不適用，等開始叫號再由模型判斷。
7. 過了表定開診 NOTFOUND_MIN 分鐘還找不到這個診次：通知並結束。

通知文字（DESIGN.md §6.2 的資訊取捨；2026-12-15 依使用者的回饋改寫）
- 還差 SHOW_GAP 號以上才講分鐘數，不到就講「隨時可能輪到」。
- 「最快 N 分鐘後就可能輪到」：N 是最早的可能，不是預測。原本寫「最快約 N 分鐘後輪到」，有人當成 N 分鐘後會輪到。
- 後面接「預估 13:49～14:25 之間輪到」（window()）：前緣就是「最快還要多久」，後緣是模型的 P80。
  先講現在出門，再講到場後可能還要等：出門看的還是前緣，不能讓人覺得可以晚一點走。
- 燈號在 JUMP_MIN 分鐘內一輪跳了 JUMP 號以上（不在場的人被跳過）：開頭改成「燈號剛從 12 號跳到 27 號」，
  不然幾分鐘前查詢還說很久，接著就收到出門通知，看起來像算錯。

replay 的假設
- 每個假使用者從當天第一輪就訂閱；收到出門通知立刻出門，路程剛好是填的分鐘數，到了就按「我到了」。
- 過號 = 到的時候燈號已經過了自己的號碼，跟 advice.py 的定義一樣；但這裡包含開診前就得出門的人，也套了最晚報到時間，
  所以數字不會跟 estimate.py check 或 advice.py 一樣，只用來看通知的行為和則數。
"""
import argparse
import os
import random
import statistics as st_
import sys
import time
from bisect import bisect_right
from collections import Counter
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import estimate as es        # noqa: E402  （它會把 collector/analysis 加進路徑）
import advice as ad          # noqa: E402
import baseline as bl        # noqa: E402
import first_look as fl      # noqa: E402
import model as md           # noqa: E402
import preopen as po         # noqa: E402
import requeue as rq         # noqa: E402

STALE_MIN = 5          # 收集器多久沒有新的一輪算資料延遲
GONE_MIN = 3           # 診次多久沒出現在官網算結束（收集器每分鐘一輪）
COOLDOWN = 10          # 同一種事件通知的間隔（分鐘）
MAX_EVENTS = 2         # 每個訂閱最多幾則事件通知（LINE 免費方案每月 200 則推播）
DRIFT = 0.5            # 今天的速度和這位醫師平常差多少算異常
SHOW_GAP = es.SHOW_GAP # 還差幾號以上才講分鐘數
NEAR = 5               # 人在現場，還差幾號以內通知「快輪到了」。5 號以內最快 1–3 分鐘就輪到（DESIGN.md §6.2），再小會被跳號蓋過
JUMP = 5               # 燈號一輪跳幾號以上算跳號。ponytail: 憑常識訂的。12/7–12/11 燈號每變一次有 18% 跳 5 號以上（10 號以上 4%），
                       # 所以出門通知常會帶這一句（11/25 重播印出來的 6 則裡有 4 則）；嫌多就調高
JUMP_MIN = 5           # 跳號之後幾分鐘內發的出門通知要講
NOTFOUND_MIN = 60      # 過了表定開診多久還找不到診次就放棄
SUPPORTED = tuple(rq.DEADLINE_DEFAULT)      # 支援的午別：A、P


def hhmm(m):
    return f"{int(m) // 60:02d}:{int(m) % 60:02d}"


def window(at, L, late):
    """預估幾點到幾點輪到，例如「13:49～14:25」。前緣 = 現在 + 最快還要多久（講到分鐘，出門和回診間都看它）；
    後緣 = 現在 + late（estimate.late），往後取到 5 分鐘。"""
    m = at.hour * 60 + at.minute
    return f"{hhmm(m + L)}～{hhmm(-(-(m + late) // 5) * 5)}"


# ---------- 規則 ----------

def tick(sub, st, v, now):
    """一個訂閱的一輪。sub 要有 n、travel、time_flag；v 是 observe() 的結果再加上 fresh、L、late、k、pre
    （pre = preopen.arrive()：還沒開始叫號時最早該在表定開診後幾分鐘到場，不適用是 None）。"""
    st, out = dict(st), []
    n, T, mins = sub["n"], sub["travel"], now.hour * 60 + now.minute
    last = dict(st.get("last", {}))

    def say(kind, text):
        if kind == "leave":                              # 按了才收得到「快輪到了」（規則 4），也才知道人幾點到
            text += "到診間門口請按「我到了」。"
        out.append((kind, text))
        last[kind] = now.isoformat()
        st["last"] = last

    def event(kind, text, once=False):
        ok = kind not in last or (not once and (now - datetime.fromisoformat(last[kind])).total_seconds() >= COOLDOWN * 60)
        if ok and st.get("events", 0) < MAX_EVENTS:
            st["events"] = st.get("events", 0) + 1
            say(kind, text)

    if not v["fresh"]:                                   # 1
        if not st.get("stale"):
            st["stale"] = True
            say("stale", "目前取得不到最新的叫號進度，資料可能延遲。恢復之前不會發出門通知，請自己留意官網。")
        return st, out, False
    st["stale"] = False
    opens = fl.OPENS[sub["time_flag"]]
    early = v["pre"] is not None and mins + T >= opens + v["pre"] and not st.get("left") and not st.get("arrived")
    early_text = v["pre"] is not None and (f"該出門了。診間還沒開始叫號，{n} 號最早可能在 {hhmm(opens + v['pre'])} 左右輪到"
                                           f"（表定 {hhmm(opens)} 開診），路程 {T} 分鐘。")
    if v["cur"] is None:                                 # 7：診次還沒出現
        if mins >= opens + NOTFOUND_MIN:
            say("ended", "找不到這個診間今天的叫號資料，請確認診間號碼和午別，或洽診間。")
            return st, out, True
        if early:                                        # 6 的第三條：不用等診次出現
            st["left"] = True
            say("leave", early_text)
        return st, out, False
    seen = st.get("seen")                                # 上一輪的燈號和時間。隔太久（資料延遲、服務重開）不算跳號
    if seen and v["cur"] - seen[0] >= JUMP and (now - datetime.fromisoformat(seen[1])).total_seconds() <= 150:
        st["jump"] = [seen[0], now.isoformat()]
    if v["called"]:                                      # 開始叫號之後才記：第一次叫號從 0 到 6 號不是跳號
        st["seen"] = [v["cur"], now.isoformat()]
    if v["cur"] >= n and not st.get("passed"):           # 2
        st["passed"] = True
        if st.get("arrived"):
            say("called", f"燈號到 {n} 號了，請進診間。")
            return st, out, True
        if st.get("left"):
            more = "" if v["cur"] == n else f"（目前 {v['cur']} 號）"
            say("called", f"燈號到 {n} 號了{more}。已經在現場請進診間；還沒到的話，到場後重新插卡報到，要再等兩個順號。")
            return st, out, True
        st["left"] = True
        say("passed", f"燈號已經過了 {n} 號（目前 {v['cur']} 號）。請儘快到場，重新插卡報到後要再等兩個順號。")
    if v["gone"]:                                        # 3
        if not st.get("passed"):
            say("ended", f"這個診次已經結束，燈號沒有走到 {n} 號，請洽診間。")
        return st, out, True
    if st.get("arrived"):                                # 4
        k = n - v["cur"]
        if seen and n - seen[0] > NEAR >= k > 0:         # 這一輪才走進 NEAR 號以內
            say("near", f"快輪到了。目前叫到 {v['cur']} 號，你是 {n} 號（還差 {k} 號），請回到診間門口。")
        return st, out, False

    dl = v["dl"]                                         # 公告寫的最晚報到時間（從 0 點起算的分鐘），沒寫是 None
    why = None                                           # 6：先看要不要出門，出門通知會帶最晚報到時間，就不另外發事件
    if not st.get("left"):
        if v["L"] is not None and v["L"] <= T:
            why = "L"
        elif dl is not None and mins + T >= dl:
            why = "dl"
        elif not v["called"] and early:
            why = "open"

    if st.get("doctor") and v["doctor"] and v["doctor"] != st["doctor"]:        # 5
        event("doctor", f"看診醫師換成 {v['doctor']} 醫師。")
    st["doctor"] = v["doctor"] or st.get("doctor")
    if v["drift"] is not None and abs(v["drift"] - 1) > DRIFT and not st.get("left") and not why:
        event("drift", f"今天看診比這位醫師平常{'慢' if v['drift'] > 1 else '快'}（每號約 {v['today']:.1f} 分鐘，平常 {v['usual']:.1f} 分鐘）。", once=True)
    cutoff = dl if dl is not None else rq.DEADLINE_DEFAULT[sub["time_flag"]]
    if v["called"] and mins >= cutoff and v["wait"] == 0:
        event("closing", f"已經過了 {hhmm(cutoff)}，現場目前沒有人在等，醫師看完可能就離開診間。還沒到的話請儘快。", once=True)

    if why:
        st["left"] = True
        k, tail = n - v["cur"], f"診間公告請在 {hhmm(dl)} 前報到。" if dl is not None else ""
        if why == "L":
            j = st.get("jump")
            jumped = j and (now - datetime.fromisoformat(j[1])).total_seconds() <= JUMP_MIN * 60
            head = f"燈號剛從 {j[0]} 號跳到 {v['cur']} 號" if jumped else f"目前叫到 {v['cur']} 號"
            soon = (f"最快 {max(v['L'], 1):.0f} 分鐘後就可能輪到，路程 {T} 分鐘，請現在出門。"
                    f"預估 {window(now, v['L'], v['late'])} 之間輪到，到場後可能還要等。" if k >= SHOW_GAP else f"隨時可能輪到，路程 {T} 分鐘。")
            say("leave", f"該出門了。{head}，你是 {n} 號（還差 {k} 號），{soon}{tail}")
        elif why == "dl":
            say("leave", f"該出門了。{tail}路程 {T} 分鐘，現在出發才來得及。目前叫到 {v['cur']} 號，你是 {n} 號。")
        else:
            say("leave", early_text + tail)
    return st, out, False


def observe(ctx, s, now):
    """這一輪從診次看到什麼。s 可以是整天的診次，這裡只看 now 以前的紀錄。還沒有紀錄回 {"cur": None}。"""
    obs = [o for o in s["obs"] if o["ts"] <= now]
    if not obs:
        return {"cur": None}
    ps, o = bl.passes(obs), obs[-1]
    said = [x for x in rq.deadline_steps([x for x in s.get("notices", ()) if x[0] <= now], s["time_flag"]) if x[2]]
    today, usual = fl.pace(fl.real_calls(obs)), ctx["pace"].get((s["section"], o["doctor"]))
    return {"cur": ps[-1][1] if ps else 0, "wait": o["wait"], "doctor": o["doctor"], "called": any(p[3] for p in ps),
            "dl": said[-1][1] if said else None,             # 當天公告寫過的最後一個時間（同 requeue.final_deadline，但只看到現在）
            "today": today, "usual": usual, "drift": today / usual if today and usual else None,
            "gone": (now - s["last_seen"]).total_seconds() > GONE_MIN * 60}


def round_(B, ctx, subs, get_session, now, fresh=True):
    """一輪。subs 的每一筆要有 room、n、travel、mode、time_flag、state；get_session(sub) 回診次或 None。
    回傳 [(sub, 新狀態, 通知, 結束了沒)]。"""
    views, ask = [], []
    for sub in subs:
        v = {"fresh": fresh, "cur": None, "L": None, "late": None, "k": None, "pre": po.arrive(sub)}
        s = get_session(sub) if fresh else None
        if s is not None:
            v.update(observe(ctx, s, now))
            if v["cur"] is not None and not sub["state"].get("left") and not sub["state"].get("arrived"):
                got = es.live_features(B, ctx, s, now, [sub["n"]]).get(sub["n"])
                if got:
                    ask.append((len(views), got[0]))
        views.append(v)
    if ask:
        C = es.cols(B, [f for _, f in ask])                  # 整輪只問模型一次
        for j, (i, _) in enumerate(ask):
            views[i]["L"] = float(ad.at(C[j:j + 1], es.kappa_of(B, subs[i]["mode"], subs[i]["travel"]))[0])
            views[i]["late"] = float(es.late(C[j:j + 1])[0])
    return [(sub, *tick(sub, sub["state"], v, now)) for sub, v in zip(subs, views)]


# ---------- 重播 ----------

def replay(db, bundle, date, per_mode=150, show=4):
    import numpy as np
    T0 = time.time()
    B = es.load(bundle)
    sessions = [s for s in fl.load(db)[2] if s["group"] in bl.GROUPS_USED]
    notices = rq.load_notices(db)
    for s in sessions:
        s["notices"] = notices.get(s["id"], [])
    ctx = es.day_context(sessions, date)
    day = {s["id"]: s for s in sessions if s["clinic_date"] == date and any(p[3] for p in bl.passes(s["obs"]))}
    polls = [datetime.fromisoformat(r[0]) for r in es.ro(db).execute(
        "SELECT finished_at FROM polls WHERE started_at LIKE ? AND finished_at IS NOT NULL ORDER BY finished_at", (date + "%",))]
    if not day or not polls:
        raise SystemExit(f"{date} 沒有週間日診的資料。")
    # 假使用者：第一次叫號當下還沒輪到、當天有走到的號碼。兩種模式用同一批人，路程輪流
    rng, cand = random.Random(0), []
    for s in day.values():
        P = md.prep(s)
        pts, his, t0 = P["pts"], P["his"], P["t_first"]
        tot0 = s["obs"][bisect_right(P["ots"], t0) - 1]["tot"] or 0
        cand += [(s["id"], n, pts[bisect_right(his, n - 1)], t0) for n in range(his[bisect_right(pts, t0) - 1] + 1, tot0 + 1)
                 if bisect_right(his, n - 1) < len(his)]
    people = rng.sample(cand, min(per_mode, len(cand)))
    subs = [{"id": len(MODES_) * i + j, "sid": sid, "n": n, "turn": turn, "travel": ad.TRAVEL[i % len(ad.TRAVEL)], "mode": mode,
             "time_flag": day[sid]["time_flag"], "room": day[sid]["room"], "state": {}, "done": False, "log": [],
             "after": md.minutes(turn, t0) >= ad.TRAVEL[i % len(ad.TRAVEL)]}        # 開診後才需要出門（advice.py 評的那群人）
            for i, (sid, n, turn, t0) in enumerate(people) for j, mode in enumerate(MODES_)]
    print(f"{date}：{len(day)} 個診次、{len(polls)} 輪；{len(people)} 個假使用者 × {len(MODES_)} 種模式。")
    for poll in polls:
        for sub in subs:                                     # 假設到場就按「我到了」
            if not sub["done"] and "go" in sub and not sub["state"].get("arrived") and poll >= sub["go"] + timedelta(minutes=sub["travel"]):
                sub["state"] = dict(sub["state"], arrived=True)
        for sub, st, notes, done in round_(B, ctx, [x for x in subs if not x["done"]], lambda x: day[x["sid"]], poll):
            sub["state"], sub["done"] = st, done
            sub["log"] += [(poll, k, t) for k, t in notes]
            if "go" not in sub and any(k in ("leave", "passed") for k, _ in notes):
                sub["go"] = poll
    print(f"重播完成（{time.time() - T0:.0f} 秒）。\n")

    for sub in subs[:show * len(MODES_)]:
        s = day[sub["sid"]]
        print(f"第 {s['room']} 診 {s['doctor']}（{'上午' if s['time_flag'] == 'A' else '下午'}），{sub['n']} 號，路程 {sub['travel']} 分，{sub['mode']}；"
              f"實際 {sub['turn']:%H:%M} 輪到")
        for t, k, text in sub["log"]:
            print(f"    {t:%H:%M} [{k}] {text}")
    print()
    body = []
    for mode in MODES_:
        mine = [x for x in subs if x["mode"] == mode]
        late = lambda x: "go" not in x or x["go"] + timedelta(minutes=x["travel"]) > x["turn"]
        wait = lambda xs: [md.minutes(x["turn"], x["go"] + timedelta(minutes=x["travel"])) for x in xs if not late(x)]
        part = lambda xs: f"{100 * sum(map(late, xs)) / len(xs):.1f}%／{st_.median(wait(xs)):.0f} 分（{len(xs)} 人）" if wait(xs) else f"（{len(xs)} 人）"
        kinds = Counter(k for x in mine for _, k, _ in x["log"])
        pre = sum(any("還沒開始叫號" in t for _, _, t in x["log"]) for x in mine)
        near = sorted(md.minutes(x["turn"], t) for x in mine for t, k, _ in x["log"] if k == "near")      # 「快輪到了」之後幾分鐘輪到
        body.append([mode, part([x for x in mine if x["after"]]), part([x for x in mine if not x["after"]]),
                     f"{np.mean([len(x['log']) for x in mine]):.2f}", max(len(x["log"]) for x in mine), pre,
                     f"{near[len(near) // 10]:.0f}／{st_.median(near):.0f}／{near[-len(near) // 10]:.0f} 分（{len(near)} 則）" if near else "",
                     "、".join(f"{k} {c}" for k, c in kinds.most_common())])
    print("過號率／空等中位：分成「開診後才需要出門」（第一次叫號到輪到 ≥ 路程，advice.py 評的那群人）和「開診前就得出門」")
    fl.table(["模式", "開診後才需要出門", "開診前就得出門", "每個訂閱幾則通知", "最多", "靠開診前那條規則出門", "快輪到了之後多久輪到（P10／中位／P90）", "各種通知的則數"], body)
    print(f"  沒結束的訂閱：{sum(not x['done'] for x in subs)}。總時間 {(time.time() - T0) / 60:.1f} 分鐘")


MODES_ = tuple(es.MODES)


# ---------- 自我檢查 ----------

def selftest():
    at = lambda h, m: datetime(2026, 11, 25, h, m)
    sub = {"n": 30, "travel": 30, "time_flag": "A"}
    base = {"fresh": True, "cur": 10, "wait": 5, "doctor": "甲", "called": True, "dl": None, "today": None, "usual": None, "drift": None,
            "gone": False, "L": None, "late": 60.0, "k": None, "pre": None}
    V = lambda **kw: dict(base, **kw)
    kinds = lambda r: [k for k, _ in r[1]]

    # 出門只通知一次；不到 8 號不講分鐘數
    r = tick(sub, {}, V(L=40.0), at(9, 0))
    assert kinds(r) == [] and not r[2]
    r = tick(sub, r[0], V(L=25.9, late=61.0), at(9, 10))
    assert kinds(r) == ["leave"] and r[0]["left"] and r[1][0][1] == ("該出門了。目前叫到 10 號，你是 30 號（還差 20 號），最快 26 分鐘後就可能輪到，"
                                                                 "路程 30 分鐘，請現在出門。預估 09:35～10:15 之間輪到，到場後可能還要等。到診間門口請按「我到了」。")
    assert kinds(tick(sub, r[0], V(L=20.0), at(9, 11))) == []
    t = tick(sub, {}, V(cur=25, L=5.0), at(9, 0))[1][0][1]
    assert "隨時可能輪到，路程 30 分鐘。" in t and "預估" not in t
    assert window(at(13, 47), 2.9, 30.0) == "13:49～14:20" and window(at(9, 0), 0.4, 60.0) == "09:00～10:00"      # 前緣捨到分鐘，後緣進到 5 分鐘
    # 跳號：一輪跳 5 號以上，5 分鐘內的出門通知開頭講；隔太久才看到的（資料延遲）不算；慢慢走的不算
    r2 = tick(sub, tick(sub, {}, V(cur=2, L=90.0), at(9, 0))[0], V(cur=12, L=40.0), at(9, 1))
    assert r2[0]["jump"][0] == 2 and "燈號剛從 2 號跳到 14 號，你是 30 號（還差 16 號），最快 20 分鐘" in tick(sub, r2[0], V(cur=14, L=20.0), at(9, 4))[1][0][1]
    assert "目前叫到 14 號" in tick(sub, r2[0], V(cur=14, L=20.0), at(9, 7))[1][0][1]
    assert "jump" not in tick(sub, tick(sub, {}, V(cur=2), at(9, 0))[0], V(cur=12), at(9, 10))[0]
    assert "jump" not in tick(sub, tick(sub, {}, V(cur=2), at(9, 0))[0], V(cur=6), at(9, 1))[0]
    assert "jump" not in tick(sub, tick(sub, {}, V(cur=0, called=False), at(8, 59))[0], V(cur=6), at(9, 0))[0]      # 第一次叫號
    # 通知過出門、沒按「我到了」，燈號到了：兩種情況都講，結束
    r2 = tick(sub, r[0], V(cur=30), at(9, 40))
    assert kinds(r2) == ["called"] and "還沒到的話" in r2[1][0][1] and "目前" not in r2[1][0][1] and r2[2]
    assert "（目前 33 號）" in tick(sub, r[0], V(cur=33), at(9, 40))[1][0][1]
    # 按過「我到了」：不再發出門通知，燈號到了就說輪到，結束
    r2 = tick(sub, {"arrived": True}, V(L=5.0), at(9, 0))
    assert kinds(r2) == [] and not r2[2]
    r2 = tick(sub, r2[0], V(cur=31), at(9, 30))
    assert kinds(r2) == ["called"] and "請進診間" in r2[1][0][1] and "還沒到" not in r2[1][0][1] and r2[2]
    # 人在現場：燈號走進還差 5 號以內的那一輪通知一次；到的時候已經在 5 號以內不發；沒按「我到了」的不發
    r2 = tick(sub, {"arrived": True}, V(cur=24), at(9, 0))
    assert kinds(r2) == []
    r2 = tick(sub, r2[0], V(cur=26), at(9, 3))
    assert r2[1] == [("near", "快輪到了。目前叫到 26 號，你是 30 號（還差 4 號），請回到診間門口。")] and not r2[2]
    assert kinds(tick(sub, r2[0], V(cur=27), at(9, 5))) == []
    assert kinds(tick(sub, tick(sub, {"arrived": True}, V(cur=26), at(9, 0))[0], V(cur=27), at(9, 3))) == []
    assert kinds(tick(sub, tick(sub, {"left": True}, V(cur=24), at(9, 0))[0], V(cur=26), at(9, 3))) == []
    assert kinds(tick(sub, tick(sub, {"arrived": True}, V(cur=24), at(9, 0))[0], V(cur=30), at(9, 3))) == ["called"]      # 直接跳到：只講叫到
    # 還沒通知就被跳過：通知過號，繼續看；診次結束時不再多講
    r2 = tick(sub, {}, V(cur=35, L=None), at(9, 0))
    assert kinds(r2) == ["passed"] and "兩個順號" in r2[1][0][1] and not r2[2] and r2[0]["left"]
    r2 = tick(sub, r2[0], V(cur=40, gone=True), at(12, 30))
    assert kinds(r2) == [] and r2[2]
    # 診次結束，號碼沒走到
    r2 = tick(sub, {}, V(gone=True), at(12, 30))
    assert kinds(r2) == ["ended"] and r2[2]
    # 公告的最晚報到時間逼著出門：11:30 前報到、路程 30 分 → 11:00 通知，同一輪不另外發公告事件
    assert kinds(tick(sub, {}, V(dl=690, L=90.0), at(10, 59))) == []              # 公告本身不另外推播
    r2 = tick(sub, {}, V(dl=690, L=90.0), at(11, 0))
    assert kinds(r2) == ["leave"] and "11:30 前報到" in r2[1][0][1] and "來得及" in r2[1][0][1]
    # 事件：同一種 10 分鐘內不重複，每個訂閱最多 2 則
    c = V(wait=0)
    r2 = tick(sub, {"left": True}, c, at(12, 0))
    assert kinds(r2) == ["closing"] and "12:00" in r2[1][0][1]
    assert kinds(tick(sub, r2[0], c, at(12, 5))) == []
    assert kinds(tick(sub, r2[0], c, at(12, 10))) == [] and kinds(tick(sub, r2[0], c, at(13, 0))) == []      # 只講一次
    r3 = tick(sub, {"doctor": "乙"}, V(), at(9, 0))                                # 醫師換來換去：10 分鐘內不重複，最多 2 則
    assert kinds(r3) == ["doctor"] and kinds(tick(sub, r3[0], V(doctor="丙"), at(9, 5))) == []
    r3 = tick(sub, dict(r3[0], doctor="甲"), V(doctor="丙"), at(9, 10))
    assert kinds(r3) == ["doctor"] and kinds(tick(sub, dict(r3[0], doctor="甲"), V(doctor="丁"), at(9, 30))) == []
    assert kinds(tick(sub, {"left": True}, V(wait=0, called=False), at(12, 0))) == []      # 還沒開始叫號不算
    # 醫師換人；速度異常只在還沒出門時講
    r2 = tick(sub, {}, V(), at(9, 0))
    assert kinds(tick(sub, r2[0], V(doctor="乙"), at(9, 1))) == ["doctor"]
    d = V(drift=1.8, today=5.4, usual=3.0)
    assert kinds(tick(sub, {}, d, at(9, 0))) == ["drift"] and kinds(tick(sub, {"left": True}, d, at(9, 0))) == []
    # 資料延遲：只講一次，不做判斷；恢復後照常
    r2 = tick(sub, {}, V(fresh=False, L=5.0), at(9, 0))
    assert kinds(r2) == ["stale"] and not r2[0].get("left")
    assert kinds(tick(sub, r2[0], V(fresh=False), at(9, 1))) == []
    assert kinds(tick(sub, r2[0], V(L=5.0), at(9, 2))) == ["leave"]
    # 還沒開始叫號：最早 08:40 輪到（pre = 10）、路程 30 分 → 08:10 通知；pre 是 None（不適用）不通知；開始叫號之後這條不管
    pre = V(cur=0, called=False, pre=10.0)
    assert kinds(tick(sub, {}, pre, at(8, 9))) == []
    r2 = tick(sub, {}, pre, at(8, 10))
    assert kinds(r2) == ["leave"] and "08:40 左右" in r2[1][0][1] and "表定 08:30" in r2[1][0][1] and r2[0]["left"]
    assert kinds(tick(sub, r2[0], pre, at(8, 11))) == [] and kinds(tick(sub, {"arrived": True}, pre, at(8, 10))) == []
    assert kinds(tick(sub, {}, V(cur=0, called=False), at(8, 20))) == [] and kinds(tick(sub, {}, V(pre=10.0, L=90.0), at(8, 20))) == []
    assert "11:30 前報到" in tick(sub, {}, dict(pre, dl=690), at(8, 10))[1][0][1]
    # 診次還沒出現在官網也照樣通知，只通知一次
    r2 = tick(sub, {}, V(cur=None, pre=10.0), at(8, 10))
    assert kinds(r2) == ["leave"] and r2[0]["left"] and kinds(tick(sub, r2[0], V(cur=None, pre=10.0), at(8, 11))) == []
    assert kinds(tick(sub, {}, V(cur=None, pre=10.0), at(8, 9))) == []
    # 找不到診次：過了開診一小時才放棄
    assert tick(sub, {}, V(cur=None), at(9, 29)) == ({"stale": False}, [], False)
    r2 = tick(sub, {}, V(cur=None), at(9, 30))
    assert kinds(r2) == ["ended"] and r2[2]

    # observe 只看現在以前：燈號、公告的最晚報到時間、有沒有消失
    t0 = datetime(2026, 11, 25, 8, 30)
    obs = [{"ts": t0 + timedelta(minutes=3 * i), "cur": i + 1, "tot": 30, "wait": 5, "doctor": "甲", "mdelay": None} for i in range(25)]
    s = {"obs": obs, "section": "X", "time_flag": "A", "last_seen": t0 + timedelta(minutes=80),
         "notices": [(t0 + timedelta(minutes=20), "請於11:30前插卡報到")]}
    ctx = {"pace": {("X", "甲"): 6.0}}
    v = observe(ctx, s, t0 + timedelta(minutes=10))
    assert v["cur"] == 4 and v["dl"] is None and not v["gone"] and v["drift"] is None and v["called"]
    v = observe(ctx, s, t0 + timedelta(minutes=60))
    assert v["cur"] == 21 and v["dl"] == 690 and v["drift"] == 0.5 and not v["gone"]
    assert observe(ctx, s, t0 + timedelta(minutes=84))["gone"] and observe(ctx, s, t0 - timedelta(minutes=1)) == {"cur": None}
    print("selftest OK")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", nargs="?", choices=("replay",))
    ap.add_argument("db", nargs="?")
    ap.add_argument("bundle", nargs="?")
    ap.add_argument("date", nargs="?")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    if not (a.cmd and a.db and a.bundle and a.date):
        ap.error("用法見檔案開頭，或用 --selftest")
    replay(a.db, a.bundle, a.date)


if __name__ == "__main__":
    main()
