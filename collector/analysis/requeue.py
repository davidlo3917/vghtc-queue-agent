#!/usr/bin/env python3
"""過號的人怎麼插回來：官網說「過號後須等候兩個順號再看診」，資料裡看不看得出來。

只用標準函式庫。範圍和 baseline.py 一樣是平日上午、平日下午；這是描述性的統計，用全部日期。

    python3 analysis/requeue.py vghtc_calllight_<日期>.db     # 約 5 秒
    python3 analysis/requeue.py --selftest

定義
- 正常叫號：first_look.py 的「真叫號」（燈號創新高、沒超過最末號）。
- 過號叫號：過號看診號（max_delay_seq）換成另一個號碼，當成叫了一位過號的人。這是推測，官網沒有說明這個欄位；
  同一個人連續被叫兩次看不出來，一分鐘內換兩次只會看到一次，所以次數是低估。
- 過號叫號的號碼分兩種：
    晚到 = 這個號碼之前被燈號跳過（燈號沒停在它上面）。
    回來 = 這個號碼之前被燈號正常叫過。診間公告寫「檢查完畢後依過號安排看診」，所以多半是檢查完回來的人；
           也可能是叫到時不在場的人，分不出來。
- 停滯：兩次正常叫號之間 ≥ first_look.STALL_MIN 分鐘。

限制
- 看不到晚到的人幾點重新插卡，所以「燈號跳過到被叫」= 他晚到多久 + 重新報到後等多久，分不開。
  能檢查的是下限：如果「等兩個順號」是硬規定，中間幾乎不會少於 2 次正常叫號。
- 同一筆紀錄（同一分鐘）裡同時有正常叫號和過號叫號時，先後不知道，所以「中間幾次正常叫號」給兩個數：
  不含、含過號叫號那一分鐘的正常叫號。
- 少數診次從中途才看到（第一筆紀錄燈號已經有號碼）：第一筆就帶著的過號號碼不算一次叫號；
  比第一筆燈號小的號碼之前叫過沒有不知道，歸在「不明」。
"""
import argparse
import math
import re
import sqlite3
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from datetime import datetime, timedelta

import baseline as bl
import first_look as fl

COLS = ("全部",) + bl.GROUPS_USED
BIN_LABELS = ("0", "1", "2", "3", "4", "5", "6–10", ">10")
STALL_KINDS = ("叫了過號的人", "現場沒人在等", "待看人數有減少", "有人在等，完全沒動")
DROP_KINDS = ("正常叫號和過號叫號同一分鐘", "只有正常叫號", "只有過號叫號", "兩個號碼都沒動")
EMPTY_BINS = (("完全沒有", 0, 1e-9), ("不到一半", 1e-9, 0.5), ("過半", 0.5, 1 - 1e-9), ("從頭到尾", 1 - 1e-9, 9))
WAIT_SEQ = 2                            # 官網：過號後須等候兩個順號
ROUNDS = (("0 輪", 0, 0), ("1 輪", 1, 1), ("2 輪", 2, 2), ("3 輪", 3, 3), ("4 輪以上", 4, 999))
# 最晚報到時間（從當天 0 點起算的分鐘）。公告沒寫就用官網的規定：
# 「中午 12:00、下午 17:00 以後，若診間外已無現場報到病人，醫師結束看診，即會離開診間」
DEADLINE_DEFAULT = {"A": 12 * 60, "P": 17 * 60}
DEADLINE_WINDOW = {"A": (10 * 60, 13 * 60 + 30), "P": (15 * 60, 18 * 60)}      # 公告裡的時間落在這個範圍才當成報到截止
NOT_FOR_ALL = ("初診", "初次", "第一次", "首次", "未曾", "全初", "外院", "光碟", "影像", "疫苗", "卡介苗", "更換管路", "膀胱",
               "檢查單", "領藥", "繳費", "病歷", "黃疸", "超音波", "化學藥物", "化藥", "換藥", "看報告", "靜脈曲張",
               "櫃台", "櫃檯", "窗口")        # 時間前面有這些字，講的不是全體病人的報到截止（只有某些人、或是去別的地方報到）
CLAUSE = re.compile(r"[。；;\n！!★]|[(（]\d+[)）]|(?<![\d:：])\d[.、](?!\d)")
CLOCK = re.compile(r"(\d{1,2})[:：](\d{2})\s*整?\s*(?:以?前|截止(?!掛號))")  # 「11:30前」「17:00截止」；「截止掛號」不是報到
NEW = ("dq_busy", "dq_run", "dq_30", "dq_60", "dq_since", "dq_total", "skipped_out", "hidden_30", "hidden_total",
       "zero_min", "to_deadline", "dl_stated")          # signals／feats 算的新訊號，說明見 feats
TIMING = ("從頭到尾沒寫", "第一次叫號前就寫了，之後沒變", "第一次叫號之後才寫，之後沒變", "寫了之後又改時間或拿掉")
NEAR = 15                              # 兩次過號叫號相隔幾分鐘內算「連著叫」


def events(obs):
    """[(ts, 種類, 號碼)]。N = 正常叫號；X = 燈號超過最末號（正常號叫完）；D = 過號叫號。
    同一筆紀錄裡 N 排在 D 前面（實際先後不知道）。診次第一筆紀錄就帶著的過號號碼不算（不知道什麼時候叫的）。"""
    out, hi, md = [], 0, obs[0]["mdelay"] if obs else None
    for o in obs:
        cur, tot = o["cur"], o["tot"]
        if cur is not None and cur > hi:
            out.append((o["ts"], "N" if not tot or cur <= tot else "X", cur))
            hi = cur
        if o["mdelay"] and o["mdelay"] != md:
            out.append((o["ts"], "D", o["mdelay"]))
            md = o["mdelay"]
    return out


def classify(ev, seen_from=0):
    """每個過號叫號一筆 dict。kind：晚到／回來／其他（號碼還沒被燈號走過，不該出現）／
    不明（號碼比 seen_from 小：診次從中途才看到，第一筆紀錄的燈號已經是 seen_from，之前叫過沒有不知道）。
    minutes = 從燈號跳過（晚到）或叫到（回來）那一刻起算；calls_lo／calls_hi = 中間幾次正常叫號（不含／含同一分鐘）；
    ahead = 被叫時燈號已經超過自己幾號；ended = 當時正常號已叫完。"""
    landed, passes, n_ts, out, ended, hi = {}, [], [], [], False, 0
    for ts, k, num in ev:
        if k != "D":
            passes.append((ts, num))
            hi = num
            if k == "N":
                landed[num] = ts
                n_ts.append(ts)
            else:
                ended = True
            continue
        d = {"num": num, "ended": ended, "kind": "其他"}
        if num in landed:
            d.update(kind="回來", minutes=(ts - landed[num]).total_seconds() / 60)
        elif num < seen_from:
            d["kind"] = "不明"
        elif num < hi:
            tp = next(t for t, c in passes if c > num)
            d.update(kind="晚到", minutes=(ts - tp).total_seconds() / 60, ahead=hi - num,
                     calls_lo=sum(tp < t < ts for t in n_ts), calls_hi=sum(tp < t for t in n_ts))
        out.append(d)
    return out


def between(ev):
    """[(中間幾次正常叫號, 相隔分鐘)]：相鄰兩次過號叫號之間，只算正常號還沒叫完的時候。"""
    out, n, last = [], 0, None
    for ts, k, _ in ev:
        if k == "X":
            break
        if k == "N":
            n += 1
            continue
        if last is not None:
            out.append((n, (ts - last).total_seconds() / 60))
        n, last = 0, ts
    return out


def gaps(obs, ev):
    """相鄰兩次正常叫號之間各一筆 (分鐘, 過號叫號次數, 類別, 待看人數是 0 的分鐘, 下一次叫號前的待看人數, 過號叫號次數下限)；
    不是停滯的類別是 None。跟正常叫號同一筆紀錄的過號叫號算在那次叫號之後的這一段（跟 slots 一樣；實際先後不知道）；
    下限 = 不算同一筆紀錄的。"""
    n_ts = [t for t, k, _ in ev if k == "N"]
    d_ts = [t for t, k, _ in ev if k == "D"]
    ots = [o["ts"] for o in obs]
    out = []
    for t0, t1 in zip(n_ts, n_ts[1:]):
        m = (t1 - t0).total_seconds() / 60
        nd = bisect_left(d_ts, t1) - bisect_left(d_ts, t0)
        seg = [o for o in obs[bisect_left(ots, t0):bisect_left(ots, t1)] if o["wait"] is not None]
        w = [o["wait"] for o in seg]
        zero = sum((b - o["ts"]).total_seconds() / 60 for o, b in zip(seg, [x["ts"] for x in seg[1:]] + [t1]) if o["wait"] == 0)
        kind = None
        if m >= fl.STALL_MIN:
            drops = sum(max(0, a - b) for a, b in zip(w, w[1:]))
            kind = STALL_KINDS[0] if nd else STALL_KINDS[1] if not any(w) else STALL_KINDS[2] if drops else STALL_KINDS[3]
        out.append((m, nd, kind, zero, w[-1] if w else None, bisect_left(d_ts, t1) - bisect_right(d_ts, t0)))
    return out


def drops(obs):
    """Counter：待看人數每少 1 人，記在當下哪個號碼欄位有動。只算第一次正常叫號之後、正常號叫完之前。"""
    c, hi = Counter(), obs[0]["cur"] or 0
    for a, b in zip(obs, obs[1:]):
        cur, tot = b["cur"], b["tot"]
        n = cur is not None and cur > hi
        if n:
            if tot and cur > tot:
                break
            hi = cur
        if not hi or a["wait"] is None or b["wait"] is None:
            continue
        d = bool(b["mdelay"]) and b["mdelay"] != a["mdelay"]
        c[DROP_KINDS[(0 if d else 1) if n else 2 if d else 3]] += max(0, a["wait"] - b["wait"])
    return c


def slots(ev):
    """正常號叫完以前，每次正常叫號一格 [ts, 到下一次正常叫號之前叫了幾位過號]。同一分鐘的過號叫號算在這一格。"""
    out = []
    for ts, k, _ in ev:
        if k == "X":
            break
        if k == "N":
            out.append([ts, 0])
        elif out:
            out[-1][1] += 1
    return out


def late_cost(sl):
    """假設有人在第 i 格的時候重新插卡，每格一筆 (這一格幾分鐘, 多等幾輪, 等到下界幾分鐘, 上界比下界多幾分鐘)。
    下界 = 再過 WAIT_SEQ 次正常叫號就被叫（官網的「等候兩個順號」）；
    上界 = 從那一格起第一個歷史上沒叫過號的空檔，也就是歷史上被叫的過號者全部排在他前面。
    一路排到正常號叫完還沒有空檔的，算到最後一次正常叫號為止（低估）。"""
    out = []
    for i in range(len(sl) - WAIT_SEQ):
        lo = j = i + WAIT_SEQ
        while j < len(sl) - 1 and sl[j][1]:
            j += 1
        mins = lambda a, b: (sl[b][0] - sl[a][0]).total_seconds() / 60
        out.append((mins(i, i + 1), j - lo, mins(i, lo) - mins(i, i + 1) / 2, mins(lo, j)))     # 插卡時刻當成這一格的中間
    return out


def runs(sl):
    """[連續幾格都叫了過號]：一串過號叫號的長度。"""
    out, n = [], 0
    for _, c in sl + [[None, 0]]:
        if c:
            n += 1
        elif n:
            out.append(n)
            n = 0
    return out


def wq(pairs, p):
    """加權百分位：pairs = [(值, 權重)]。"""
    pairs = sorted(pairs)
    goal, acc = sum(w for _, w in pairs) * p / 100, 0
    for v, w in pairs:
        acc += w
        if acc >= goal:
            return v


def stated_deadline(text, time_flag):
    """公告裡對全體病人講的「幾點前插卡／報到」「幾點截止報到」：(時間, 那一句)；沒有回 None。
    同一句裡，從句首到這個時間後面第一個逗號為止出現 NOT_FOR_ALL 的字，就跳過那個時間：
    「看診請於16:00前報到，如需超音波請16:30前」取 16:00；「11:00前先至批價櫃檯完成初診資料後，再至診間插卡報到」不算。
    ponytail: 關鍵字是照 2026-11-16 以前的公告人工看過列的，新的寫法要再看一次報告第 7 節印出來的句子。"""
    lo, hi = DEADLINE_WINDOW[time_flag]
    for c in CLAUSE.split(text or ""):
        if not re.search("報到|插卡", c):
            continue
        for m in CLOCK.finditer(c):
            v = int(m[1]) * 60 + int(m[2]) + (720 if time_flag == "P" and int(m[1]) < 12 else 0)      # 下午診寫「4:00」
            end = re.search("[，,]", c[m.end():])
            if lo <= v <= hi and not any(w in c[:m.end() + end.start() if end else len(c)] for w in NOT_FOR_ALL):
                return v, c.strip()


def deadline(text, time_flag):
    """(最晚報到時間, 是不是公告寫的)。公告沒寫就用官網的時間。"""
    got = stated_deadline(text, time_flag)
    return (got[0], True) if got else (DEADLINE_DEFAULT[time_flag], False)


def deadline_steps(notices, time_flag):
    """當天公告每次變動後的最晚報到時間：[(ts, 分鐘, 是不是公告寫的)]。notices = [(ts, 公告)]，照時間排。
    第一筆 ts 是 None：還沒看到公告的時候用官網的時間。"""
    return [(None, DEADLINE_DEFAULT[time_flag], False)] + [(ts, *deadline(txt, time_flag)) for ts, txt in notices]


def final_deadline(steps):
    """(當天的最晚報到時間, 是不是公告寫的, 幾點公告的)：公告當天寫過的最後一個時間；從頭到尾沒寫就是官網的時間。"""
    said = [x for x in steps if x[2]]
    if not said:
        return steps[0][1], False, None
    return said[-1][1], True, next(ts for ts, v, _ in said if v == said[-1][1])


def load_notices(path):
    """{診次: [(ts, 公告)]}，照時間排：notice_changes 記的當天每一版公告（第一筆是第一次看到的那一版）。"""
    out = defaultdict(list)
    for sid, ts, txt in sqlite3.connect(path).execute("SELECT session_id, ts, notice FROM notice_changes ORDER BY session_id, ts"):
        out[sid].append((datetime.fromisoformat(ts), txt or ""))
    return out


def notice_timing(steps, t_first):
    """最晚報到時間是什麼時候公告的。steps = deadline_steps() 的結果，t_first = 第一次正常叫號。"""
    if not any(x[2] for x in steps):
        return TIMING[0]
    at_first = [x for x in steps if x[0] is None or x[0] <= t_first][-1]
    after = [x[1:] for x in steps if x[0] is not None and x[0] > t_first]
    if at_first[2]:
        return TIMING[1] if all(x == at_first[1:] for x in after) else TIMING[3]
    said = after[next((i for i, x in enumerate(after) if x[1]), len(after)):]      # 空的 = 第一次叫號前寫過又拿掉
    return TIMING[2] if said and all(x == said[0] for x in said) else TIMING[3]


def signals(s, dl):
    """一個診次每筆紀錄「之後」的累計狀態，給 feats 查。dl = deadline_steps() 的結果。"""
    hi, md, landed, slot, prev, zs, last_d = 0, s["obs"][0]["mdelay"], set(), [], None, None, None
    n_d = hid = 0
    out, rows = set(), []                # out = 兩次正常叫號之間被燈號跳過、還沒以過號被叫的號碼
    for o in s["obs"]:
        cur, tot = o["cur"], o["tot"]
        n = cur is not None and cur > hi
        if n:
            if not tot or cur <= tot:
                if landed:
                    out.update(range(hi + 1, cur))
                landed.add(cur)
                slot.append(0)
            hi = cur
        d = bool(o["mdelay"]) and o["mdelay"] != md
        if d:
            md, n_d, last_d = o["mdelay"], n_d + 1, o["ts"]
            out.discard(md)
            if slot:
                slot[-1] += 1
        if prev and not n and not d and prev["wait"] is not None and o["wait"] is not None:
            hid += max(0, prev["wait"] - o["wait"])
        zs = (zs or o["ts"]) if o["wait"] == 0 else None
        run = 0
        for c in reversed(slot[:-1] if slot and not slot[-1] else slot):      # 目前這一格還沒叫過號的話不算斷
            if not c:
                break
            run += 1
        rows.append((n_d, hid, any(slot[-WAIT_SEQ:]), run, last_d, len(out), zs))
        prev = o
    return {"ots": [o["ts"] for o in s["obs"]], "rows": rows, "dl": dl}


def feats(Q, t):
    """t 當下的新訊號，順序同 NEW。只用 t 以前的紀錄。
    dq_busy 最近兩個空檔有沒有叫過號（過號的隊伍是不是空的）；dq_run 已經連續幾個空檔都叫了過號；
    dq_30／dq_60 最近 30／60 分鐘叫了幾位過號；dq_since 離上次過號叫號幾分鐘；dq_total 今天叫了幾位過號；
    skipped_out 被燈號跳過、還沒回來的號碼數；hidden_30／hidden_total 兩個號碼都沒動但待看人數減少的人次；
    zero_min 待看人數已經連續幾分鐘是 0；to_deadline 離最晚報到時間幾分鐘；dl_stated 這個時間是不是公告寫的
    （兩個都照 t 當下的公告，當天公告改了就跟著改）。"""
    ots, rows = Q["ots"], Q["rows"]
    i = bisect_right(ots, t) - 1
    n_d, hid, busy, run, last_d, out, zs = rows[i]
    ago = lambda w, col: rows[j][col] if (j := bisect_right(ots, t - timedelta(minutes=w)) - 1) >= 0 else 0
    since = lambda a: (t - a).total_seconds() / 60 if a else float("nan")
    v, stated = next(x[1:] for x in reversed(Q["dl"]) if x[0] is None or x[0] <= t)
    return [float(busy), float(run), float(n_d - ago(30, 0)), float(n_d - ago(60, 0)), since(last_d), float(n_d), float(out),
            float(hid - ago(30, 1)), float(hid), since(zs) if zs else 0.0, float(v - fl.tod(t)), float(stated)]


def timeline(s, t0):
    """從 t0（第一次正常叫號）起每分鐘一格，三個等長的 list：
    zero_next[m] = 第 m 分鐘起，第一次待看人數為 0 是第幾分鐘（沒有就是最後一格，診次結束）；
    late_lo[m]、late_hi[m] = 第 m 分鐘才到、號碼已經過了，還要等幾分鐘的下界、上界（定義同 late_cost）。
    正常號剩不到 WAIT_SEQ 次的時候，等到下一次過號叫號；現場沒人在等就當成到了就看。"""
    obs, ev = s["obs"], events(s["obs"])
    mins = lambda t: (t - t0).total_seconds() / 60
    M = max(1, math.ceil(mins(obs[-1]["ts"]))) + 1
    zn, i = [M - 1] * M, 0
    zero = []
    for m in range(M):
        while i + 1 < len(obs) and mins(obs[i + 1]["ts"]) <= m:
            i += 1
        zero.append(mins(obs[i]["ts"]) <= m and obs[i]["wait"] == 0)
    for m in range(M - 1, -1, -1):
        zn[m] = m if zero[m] else zn[m + 1] if m + 1 < M else M - 1
    sl = slots(ev)
    nc, used = [mins(t) for t, _ in sl], [c for _, c in sl]
    dts = sorted(mins(t) for t, k, _ in ev if k == "D")
    lo_w, hi_w = [], []
    for m in range(M):
        lo = j = bisect_right(nc, m) + WAIT_SEQ - 1
        if lo < len(nc):
            while j < len(nc) - 1 and used[j]:
                j += 1
            t_lo, t_hi = nc[lo], nc[j]
        else:
            k = bisect_right(dts, m)
            t_lo = t_hi = dts[k] if k < len(dts) else M - 1
        lo_w.append(max(0.0, min(t_lo, zn[m]) - m))
        hi_w.append(max(0.0, min(t_hi, zn[m]) - m))
    return zn, lo_w, hi_w


def after_close(obs, t_dl):
    """close = 過了最晚報到時間 t_dl、現場第一次沒人在等的時刻（advice.py 把這之後才到的人算成「診可能已經關了」）。
    回 (close 之後新報到人次, 叫號次數, 最後一次看人離 close 幾分鐘, [現場沒人、後來又有人報到的空窗分鐘], 最後一次看人的時刻)；
    沒有 close 回 None。看人 = 正常叫號、過號叫號、或待看人數減少。新報到人次是低估（同一分鐘一進一出看不到）。
    ponytail: 燈號跳過最末號（events 的 X）也算一次叫號：那一刻診間還有人在操作，當成還開著。"""
    close = zs = last = pw = md = None
    hi, came, calls, idle = 0, 0, 0, []
    for o in obs:
        w = o["wait"] if o["wait"] is not None else pw
        n, d = o["cur"] is not None and o["cur"] > hi, bool(o["mdelay"]) and o["mdelay"] != md
        hi, md = max(hi, o["cur"] or 0), o["mdelay"] or md
        if close is None and o["ts"] > t_dl and pw == 0:
            close = zs = t_dl                                   # 截止那一刻現場就沒人
        if close is not None:
            came += max(0, w - pw)
            calls += n + d
            if n or d or w < pw:
                last = o["ts"]
            if zs and w:
                idle.append((o["ts"] - zs).total_seconds() / 60)
                zs = None
            elif not zs and w == 0:
                zs = o["ts"]
        elif o["ts"] >= t_dl and w == 0:
            close = zs = o["ts"]
        pw = w
    if close is None:
        return (0, 0, 0.0, [], None) if pw == 0 else None      # 截止前就沒人、之後再也沒動靜
    return came, calls, (last - close).total_seconds() / 60 if last else 0.0, idle, last


def binned(xs):
    c = Counter(min(x, 5) if x <= 5 else 6 if x <= 10 else 7 for x in xs)
    return [fl.share(c[i], len(xs)) for i in range(len(BIN_LABELS))]


def quants(xs):
    return [fl.f(fl.pct(xs, p), 0) for p in (10, 25, 50, 75, 90)]


def report(sessions, notices):
    D, B, G, n_calls, skipped = defaultdict(list), defaultdict(list), defaultdict(list), Counter(), Counter()
    W = defaultdict(Counter)
    SL, END = [], {False: [], True: []}             # 每個診次的空檔；正常號叫完那一刻的待看人數，依推論的隊伍狀態分
    for s in sessions:
        ev = events(s["obs"])
        SL.append(slots(ev))
        tx = next((t for t, k, _ in ev if k == "X"), None)
        wx = next((o["wait"] for o in s["obs"] if o["ts"] == tx), None)
        if wx is not None and len(SL[-1]) >= WAIT_SEQ:
            END[any(c for _, c in SL[-1][-WAIT_SEQ:])].append(wx)
        one = classify(ev, s["obs"][0]["cur"] or 0), between(ev), gaps(s["obs"], ev), drops(s["obs"])
        calls = [num for _, k, num in ev if k == "N"]
        for col in ("全部", s["group"]):
            D[col] += one[0]
            B[col] += one[1]
            G[col] += one[2]
            W[col] += one[3]
            n_calls[col] += len(calls)
            skipped[col] += (calls[-1] - len(calls)) if calls else 0     # 最後一次正常叫號以前，被燈號跳過的號碼數
    kind = lambda col, k: [d for d in D[col] if d["kind"] == k]
    row = lambda name, fn: [name] + [fn(col) for col in COLS]

    fl.section("1. 過號叫號有多少、是哪種人")
    fl.table(["項目"] + list(COLS), [
        row("正常叫號（次）", lambda c: n_calls[c]),
        row("過號叫號（次）", lambda c: len(D[c])),
        row("每 100 次正常叫號有幾次過號叫號", lambda c: fl.f(100 * len(D[c]) / n_calls[c])),
        row("　其中晚到（號碼被燈號跳過）", lambda c: fl.share(len(kind(c, "晚到")), len(D[c]))),
        row("　其中回來（號碼被正常叫過）", lambda c: fl.share(len(kind(c, "回來")), len(D[c]))),
        row("　其中其他", lambda c: fl.share(len(kind(c, "其他")), len(D[c]))),
        row("　其中不明（診次從中途才看到）", lambda c: fl.share(len(kind(c, "不明")), len(D[c]))),
        row("晚到的人 ÷（正常叫號 + 晚到的人）", lambda c: fl.share(len(kind(c, "晚到")), n_calls[c] + len(kind(c, "晚到")))),
        row("被跳過的號碼有幾成後來以過號被叫", lambda c: fl.share(len(kind(c, "晚到")), skipped[c])),
        row("晚到的人在正常號叫完之後才被叫", lambda c: fl.share(sum(d["ended"] for d in kind(c, "晚到")), len(kind(c, "晚到")))),
    ])
    print("  「晚到的人 ÷（正常叫號 + 晚到的人）」是現況的過號率：每位第一次進診間的病人裡，幾成是過號才進去的。")

    late = [d for d in kind("全部", "晚到") if not d["ended"]]
    fl.section(f"2. 晚到的人：從燈號跳過自己到被叫（正常號還沒叫完時，{len(late)} 人）")
    fl.table(["", "p10", "p25", "p50", "p75", "p90"], [
        ["隔了幾分鐘"] + quants([d["minutes"] for d in late]),
        ["中間幾次正常叫號（不含同一分鐘）"] + quants([d["calls_lo"] for d in late]),
        ["中間幾次正常叫號（含同一分鐘）"] + quants([d["calls_hi"] for d in late]),
        ["被叫時燈號超過自己幾號"] + quants([d["ahead"] for d in late]),
    ])
    print("\n  中間幾次正常叫號的分布。規定是等兩個順號的話，0 和 1 應該很少：")
    fl.table(["幾次"] + list(BIN_LABELS), [["不含同一分鐘"] + binned([d["calls_lo"] for d in late]),
                                          ["含同一分鐘"] + binned([d["calls_hi"] for d in late])])
    back = kind("全部", "回來")
    print(f"\n  回來的人（{len(back)} 人）從被正常叫到，到以過號再被叫，隔了幾分鐘：p10／p25／p50／p75／p90 = "
          + "／".join(quants([d["minutes"] for d in back])))

    fl.section("3. 過號的人和正常號怎麼穿插：相鄰兩次過號叫號之間有幾次正常叫號")
    near = [n for n, m in B["全部"] if m <= NEAR]
    fl.table(["幾次"] + list(BIN_LABELS), [[f"全部（{len(B['全部'])} 對）"] + binned([n for n, _ in B["全部"]]),
                                          [f"相隔 {NEAR} 分鐘內（{len(near)} 對）"] + binned(near)])
    print("  固定「每 2 個順號插 1 位過號」的話，連著叫的那一列會集中在 2。")

    fl.section(f"4. 停滯（兩次正常叫號相隔 ≥{fl.STALL_MIN} 分鐘）的時候在做什麼")
    st = [g for g in G["全部"] if g[2]]
    tot_min = sum(g[0] for g in st)
    fl.table(["類別", "占停滯次數", "占停滯分鐘", "長度中位（分）", "平均過號叫號次數"], [
        [k, fl.share(len(x), len(st)), fl.share(sum(g[0] for g in x), tot_min), fl.f(fl.pct([g[0] for g in x], 50), 0),
         fl.f(sum(g[1] for g in x) / len(x)) if x else "—"]
        for k in STALL_KINDS for x in [[g for g in st if g[2] == k]]])
    rate = lambda gs: fl.f(60 * sum(g[1] for g in gs) / sum(g[0] for g in gs))
    print(f"  共 {len(st)} 段、{tot_min / 60:.0f} 小時。每小時過號叫號次數：停滯中 {rate(st)}，不是停滯的時候 "
          f"{rate([g for g in G['全部'] if not g[2]])}。")
    allg = G["全部"]
    print("  兩次正常叫號之間（不限停滯，共 %d 段）有幾次過號叫號（跟前一次正常叫號同一筆紀錄的也算）：" % len(allg) + "、".join(
        f"{lab} {sum(lo <= g[1] <= hi for g in allg)} 段" for lab, lo, hi in (("0 次", 0, 0), ("1 次", 1, 1), ("2 次以上", 2, 999)))
          + f"。同一筆紀錄的不算的話，2 次以上 {sum(g[5] >= 2 for g in allg)} 段（同一分鐘的先後不知道，實際在這兩個數之間）。")
    print("  「待看人數有減少」= 兩個號碼欄位都沒動，但等的人變少。可能是 83 歲以上優先的人被看了，也可能是有人取消，推測。")

    print("\n  燈號卡住是不是因為沒人插卡：")
    rest = [g for g in allg if not g[2]]
    frac = lambda g: g[3] / g[0] if g[0] else 0
    empty = lambda gs: fl.share(sum(g[3] for g in gs), sum(g[0] for g in gs))
    arrive = lambda gs: fl.share(sum(g[4] == 0 for g in gs), sum(g[4] is not None for g in gs))
    fl.table(["", "停滯", "不是停滯的時候"], [
        ["待看人數是 0 的分鐘占比", empty(st), empty(rest)],
        ["下一次叫號前待看人數是 0（有人來插卡才動）", arrive(st), arrive(rest)]])
    fl.table(["一段停滯裡沒人在等的時間"] + [lab for lab, _, _ in EMPTY_BINS], [
        ["占停滯次數"] + [fl.share(sum(lo <= frac(g) < hi for g in st), len(st)) for _, lo, hi in EMPTY_BINS],
        ["占停滯分鐘"] + [fl.share(sum(g[0] for g in st if lo <= frac(g) < hi), tot_min) for _, lo, hi in EMPTY_BINS]])


    fl.section("5. 誰被看了：待看人數每少 1 人的時候，哪個號碼動了（第一次正常叫號之後、正常號叫完之前）")
    fl.table(["當下"] + list(COLS), [row(k, lambda c, k=k: fl.share(W[c][k], sum(W[c].values()))) for k in DROP_KINDS]
             + [row("待看人數共減少（人次）", lambda c: sum(W[c].values()))])
    print("  「兩個號碼都沒動」= 有人離開等候名單，但官網的兩個號碼都看不出是誰。")

    fl.section("6. 過號的隊伍有多長：前面過號的人多，遲到的成本就高")
    L = [x for sl in SL for x in late_cost(sl)]
    tw = sum(x[0] for x in L)
    fl.table(["假設這時候重新插卡，除了兩個順號還要多等"] + [lab for lab, _, _ in ROUNDS], [
        ["占時間"] + [fl.share(sum(x[0] for x in L if lo <= x[1] <= hi), tw) for _, lo, hi in ROUNDS],
        ["多等的分鐘，中位"] + [fl.f(wq([(x[3], x[0]) for x in L if lo <= x[1] <= hi], 50), 0) for _, lo, hi in ROUNDS]])
    busy = [(x[3], x[0]) for x in L if x[1]]
    print(f"  等到兩個順號（下界）要幾分鐘，依時間加權：中位 {wq([(x[2], x[0]) for x in L], 50):.0f}、p75 {wq([(x[2], x[0]) for x in L], 75):.0f}、"
          f"p90 {wq([(x[2], x[0]) for x in L], 90):.0f}。")
    print(f"  隊伍不是空的時候（{fl.share(sum(w for _, w in busy), tw)} 的時間），上界比下界多等：中位 {wq(busy, 50):.0f}、p75 {wq(busy, 75):.0f}、"
          f"p90 {wq(busy, 90):.0f} 分鐘。全部時間平均多等 {sum(v * w for v, w in busy) / tw:.1f} 分鐘。")
    R = [n for sl in SL for n in runs(sl)]
    print("\n  一串過號叫號（連續幾個空檔都叫了過號）有多長：")
    fl.table([""] + ["1", "2", "3", "4", "5", "6–10", ">10"], [
        [f"占串數（{len(R)} 串）"] + binned(R)[1:],
        ["占過號叫號"] + [fl.share(sum(n for n in R if lo <= n <= hi), sum(R)) for lo, hi in ((1, 1), (2, 2), (3, 3), (4, 4), (5, 5), (6, 10), (11, 9999))]])
    print("\n  檢查這個推論：正常號叫完那一刻，待看人數全部是過號或回來的人。照「最後兩個空檔有沒有叫過號」分：")
    fl.table(["推論", "診次", "待看人數是 0", "平均", "p90"], [
        [lab, len(v), fl.share(sum(w == 0 for w in v), len(v)), fl.f(sum(v) / len(v)) if v else "—", fl.f(fl.pct(v, 90), 0)]
        for lab, v in (("隊伍是空的", END[False]), ("隊伍正在消化", END[True]))])


    fl.section("7. 最晚報到時間：公告寫的，沒寫用官網的 12:00／17:00")
    print("  公告的時間 = 當天公告寫過的最後一個時間（final_deadline），跟 advice.py 用的一樣；不是只看最後一版公告。")
    got, samples, DL, when = defaultdict(Counter), defaultdict(Counter), {}, defaultdict(Counter)
    for s in sessions:
        tf, mine = s["time_flag"], notices.get(s["id"], ())
        steps = deadline_steps(mine, tf)
        v, stated = DL[s["id"]] = final_deadline(steps)[:2]
        got[s["group"]][fl.hhmm(v) + ("" if stated else "（官網）")] += 1
        if stated:
            samples[(tf, v)][[g for _, txt in mine if (g := stated_deadline(txt, tf))][-1][1]] += 1
        t1 = next((t for t, k, _ in events(s["obs"]) if k == "N"), None)
        for col in ("全部", s["group"]):
            when[col]["沒有正常叫號" if t1 is None else notice_timing(steps, t1)] += 1
    for g in bl.GROUPS_USED:
        n = sum(got[g].values())
        print(f"  {g}：" + "、".join(f"{k} {fl.share(c, n)}" for k, c in sorted(got[g].items())))
    print("  抓到的句子（每種時間最常見的兩句，括號是診次數），給人檢查解析對不對：")
    for (tf, v), c in sorted(samples.items()):
        for text, n in c.most_common(2):
            print(f"  [{tf} {fl.hhmm(v)}]（{n}）" + " ".join(text.split())[:110])
    print("\n  什麼時候公告的：")
    fl.table(["最晚報到時間"] + list(COLS), [[k] + [f"{when[c][k]}（{fl.share(when[c][k], sum(when[c].values()))}）" for c in COLS]
                                       for k in TIMING + ("沒有正常叫號",)])


    fl.section("8. 過了最晚報到時間、現場沒人之後，診還有沒有繼續看")
    A = defaultdict(list)
    for s in sessions:
        v, stated = DL[s["id"]]
        got = after_close(s["obs"], s["obs"][0]["ts"].replace(hour=v // 60, minute=v % 60, second=0, microsecond=0))
        for col in ("全部", s["group"], "公告有寫" if stated else "公告沒寫"):
            A[col].append(got)
    cols8 = COLS + ("公告有寫", "公告沒寫")
    has = lambda c: [a for a in A[c] if a]
    of = lambda fn: lambda c: fl.share(sum(map(fn, has(c))), len(has(c)))
    fl.table(["項目"] + list(cols8), [[name] + [fn(c) for c in cols8] for name, fn in (
        ("診次", lambda c: len(A[c])),
        ("過了最晚報到時間後，現場曾經沒人（下面的分母）", lambda c: fl.share(len(has(c)), len(A[c]))),
        ("　之後還有新的人報到", of(lambda a: a[0] > 0)),
        ("　之後還有看人", of(lambda a: a[2] > 0)),
        ("　之後還看了 ≥10 分鐘", of(lambda a: a[2] >= 10)),
        ("　之後還看了 ≥30 分鐘", of(lambda a: a[2] >= 30)),
        ("　之後還看了 ≥60 分鐘", of(lambda a: a[2] >= 60)),
        ("　之後還看了幾分鐘 p50／p75／p90", lambda c: "／".join(fl.f(fl.pct([a[2] for a in has(c)], p), 0) for p in (50, 75, 90))),
        ("　之後新報到人次，平均", lambda c: fl.f(sum(a[0] for a in has(c)) / len(has(c)))),
    )])
    after = sum(a[1] for a in has("全部"))
    print(f"  那一刻之後的叫號（正常＋過號）共 {after} 次，占全部叫號的 {fl.share(after, n_calls['全部'] + len(D['全部']))}。")
    idle = [m for a in has("全部") for m in a[3]]
    print(f"  現場沒人、後來又有人報到的空窗共 {len(idle)} 段，長度 p50／p75／p90 = " + "／".join(fl.f(fl.pct(idle, p), 0) for p in (50, 75, 90))
          + " 分鐘；" + "、".join(f"≥{m} 分鐘 {fl.share(sum(x >= m for x in idle), len(idle))}" for m in (10, 20, 30, 60)) + "。")
    print("  「看人」= 正常叫號、過號叫號、或待看人數減少。最後一次看人之後醫師還在不在，資料看不到。")


def selftest():
    t = datetime(2026, 11, 2, 9, 0)
    ob = lambda m, cur, md, wait=3: {"ts": t + timedelta(minutes=m), "cur": cur, "tot": 20, "mdelay": md, "wait": wait}
    #        1 號    跳過 2、3    5 號     6 號＋叫過號 3   (停滯 30 分，中間叫過號 4… 不對，4 被叫過 → 回來)   20 號   超過最末號＋叫過號 2
    obs = [ob(0, 1, None), ob(3, 4, None), ob(6, 5, None), ob(9, 6, 3), ob(20, 6, 4), ob(39, 20, 4), ob(40, 25, 2)]
    ev = events(obs)
    assert [(k, n) for _, k, n in ev] == [("N", 1), ("N", 4), ("N", 5), ("N", 6), ("D", 3), ("D", 4), ("N", 20), ("X", 25), ("D", 2)], ev
    d3, d4, d2 = classify(ev)
    assert d3["kind"] == "晚到" and d3["minutes"] == 6 and (d3["calls_lo"], d3["calls_hi"]) == (1, 2) and d3["ahead"] == 3, d3
    assert d4["kind"] == "回來" and d4["minutes"] == 17 and not d4["ended"], d4
    assert d2["kind"] == "晚到" and d2["ended"] and d2["minutes"] == 37, d2
    assert between(ev) == [(0, 11.0)]                                   # 3 和 4 之間沒有正常叫號；X 之後不算
    g = gaps(obs, ev)
    assert [x[:3] for x in g] == [(3, 0, None), (3, 0, None), (3, 0, None), (30, 2, "叫了過號的人")] and g[3][5] == 1, g      # 過號 3 跟 6 號同一筆，算這一段；下限不算它
    mid = [ob(0, 12, 5), ob(3, 13, 5), ob(6, 14, 7), ob(9, 15, 13)]                # 從中途才看到的診次：第一筆就帶著過號 5
    em = events(mid)
    assert [(k, n) for _, k, n in em] == [("N", 12), ("N", 13), ("N", 14), ("D", 7), ("N", 15), ("D", 13)], em
    assert [d["kind"] for d in classify(em, 12)] == ["不明", "回來"] and classify(em)[0]["kind"] == "晚到"
    quiet = [ob(0, 1, None, 0), ob(25, 2, None, 0), ob(26, 3, None, 2), ob(30, 3, None, 1), ob(50, 4, None, 1), ob(51, 5, None, 2), ob(80, 6, None, 2)]
    q = gaps(quiet, events(quiet))
    assert [x[2] for x in q] == ["現場沒人在等", None, "待看人數有減少", None, "有人在等，完全沒動"]
    assert [x[3:5] for x in q] == [(25, 0), (1, 0), (0, 1), (0, 1), (0, 2)], q      # 沒人在等的分鐘、下一次叫號前的待看人數
    assert drops(obs) == {"只有正常叫號": 0, "正常叫號和過號叫號同一分鐘": 0, "只有過號叫號": 0}, drops(obs)
    w = drops(quiet)                 # 26→30 分少 1 人，兩個號碼都沒動；其餘的減少都不存在
    assert w["兩個號碼都沒動"] == 1 and sum(w.values()) == 1, w
    sl = slots(ev)
    assert [c for _, c in sl] == [0, 0, 0, 2, 0], sl                    # 6 號那一格叫了過號 3 和 4；X 之後的過號 2 不算
    assert runs(sl) == [1] and runs([[0, 1], [0, 1], [0, 0], [0, 2]]) == [2, 1]
    lc = late_cost(sl)                  # 在 1 號、4 號、5 號那一格插卡：兩個順號後分別是 5 號、6 號、20 號那一格
    assert [x[1] for x in lc] == [0, 1, 0] and lc[1][3] == 30 and lc[0][2] == 6 - 1.5, lc     # 6 號那格叫過號，多等一輪到 20 號
    assert wq([(1, 1), (5, 1), (9, 2)], 50) == 5 and wq([(1, 1), (5, 1), (9, 2)], 90) == 9
    # 最晚報到時間：只認對全體病人講的；初診、外院影像、範圍外的時間都不算
    assert deadline("(1)請患者於【11:30前至診間完成插卡報到】(2)初次於本院看診請於11:00前報到", "A") == (690, True)
    assert deadline("公告:(1)請全初診患者於11:00前先至11、12號窗口報到後，再至診間插卡報到。(2)外院片櫃台(08:30-12:30)", "A") == (720, False)
    assert deadline("請欲看診民眾於4:00前至診間完成插卡報到", "P") == (960, True) and deadline(None, "P") == (1020, False)
    assert deadline("1.病患請於16:30前插卡報到並『主動繳交健保卡』。2.【初診者】請於16:00前填寫資料", "P") == (990, True)
    assert deadline("【晚上20:00截止報到】 2. 請全初診患者於19:00前報到", "P") == (1020, False)
    assert deadline("醫師用餐時間為:12:50-13:30，請留意高齡長者報到時，系統自動將號碼往前排序", "A") == (720, False)
    assert deadline("13:25後移至2602診**看診請於11:30前報到**", "A") == (690, True)
    # 只對某些人講的不算；同一句後面才講條件的，前面那個時間照算；★ 也斷句；截止掛號不是截止報到
    assert deadline("**6220診** ★如需超音波者，請於11:30前報到★ 1.83歲以上友善就醫服務", "A") == (720, False)
    assert deadline("首次於本院就診者，請於11:00前至門診後棟2樓11、12號櫃檯報到後，再至診間插卡報到", "A") == (720, False)
    assert deadline("看診請於16:00前插卡完成報到，如需超音波檢查請16:30前報到", "P") == (960, True)
    assert deadline("★預照超音波者，請於16:00前報到★ 請於16:30前報到，醫師欲17:00 結束看診", "P") == (990, True)
    assert deadline("上午診於11：30截止掛號，12：00截止報到", "A") == (720, True)
    assert deadline("上午11:00前先至批價櫃檯完成初診資料後，再至診間插卡報到，並耐心等候看診", "A") == (720, False)
    assert deadline("請於16:00前完成所有檢查及插卡報到，並請【主動繳交健保卡與檢查單】", "P") == (960, True)
    # 什麼時候公告的
    st_ = lambda *xs: [(None, 720, False)] + [(t + timedelta(minutes=m), v, v != 720) for m, v in xs]
    assert [notice_timing(st_(*xs), t) for xs in ((), ((-5, 720),), ((-5, 690), (9, 690)), ((-5, 720), (9, 690)), ((-5, 690), (9, 660)),
                                                  ((9, 690), (20, 720)), ((-9, 690), (-5, 720)))] == [TIMING[i] for i in (0, 0, 1, 2, 3, 3, 3)]
    # 新訊號：6 號那一筆同時叫了過號 3（晚到）；20 分叫了過號 4（回來）；之後待看人數是 0
    obs2 = [ob(0, 1, None), ob(3, 4, None), ob(6, 5, None), ob(9, 6, 3), ob(20, 6, 4, 2), ob(25, 6, 4, 0), ob(39, 20, 4, 0)]
    dls = deadline_steps([(t, "請於11:30前插卡報到"), (t + timedelta(minutes=8), "請於11:00前插卡報到")], "A")
    assert [x[1:] for x in dls] == [(720, False), (690, True), (660, True)] and final_deadline(dls) == (660, True, t + timedelta(minutes=8))
    assert final_deadline(dls[:1]) == (720, False, None) and final_deadline(dls[:2] + [(t, 720, False)]) == (690, True, t)   # 後來拿掉：還是算
    Q = signals({"obs": obs2}, dls[:2])
    f = dict(zip(NEW, feats(Q, t + timedelta(minutes=30))))                     # 09:30
    assert (f["dq_busy"], f["dq_run"], f["dq_30"], f["dq_60"], f["dq_since"], f["dq_total"]) == (1, 1, 2, 2, 10, 2), f
    assert (f["skipped_out"], f["hidden_30"], f["zero_min"], f["to_deadline"], f["dl_stated"]) == (1, 2, 5, 120, 1), f
    f0 = dict(zip(NEW, feats(Q, t + timedelta(minutes=7))))
    assert f0["dq_total"] == 0 and f0["dq_since"] != f0["dq_since"] and f0["skipped_out"] == 2 and f0["zero_min"] == 0, f0
    # 被跳過還沒回來的號碼不會變負的：同一個號碼叫兩次、叫到範圍外的號碼、正常號叫完之後才叫的，都不重複扣
    odd = [ob(0, 3, None), ob(3, 6, None), ob(6, 6, 4), ob(9, 6, 2), ob(12, 6, 4), ob(15, 25, 4), ob(18, 25, 22)]
    assert [r_[5] for r_ in signals({"obs": odd}, dls[:1])["rows"]] == [0, 2, 1, 1, 1, 1, 1]
    assert signals({"obs": mid}, dls[:1])["rows"][1][0] == 0                       # 第一筆就帶著的過號號碼不算一次叫號
    assert feats(signals({"obs": obs2[:4]}, dls[:2]), t + timedelta(minutes=9)) == feats(Q, t + timedelta(minutes=9))   # 不看未來的紀錄
    assert feats(signals({"obs": obs2}, dls), t + timedelta(minutes=7))[-2:] == [690 - 547, 1.0]                    # 也不看未來的公告
    assert feats(signals({"obs": obs2}, dls), t + timedelta(minutes=9))[-2:] == [660 - 549, 1.0]                    # 第 8 分鐘公告改成 11:00
    # 每分鐘的時間軸：第 26 分鐘起現場沒人；第 4 分鐘才到的過號者要等到第 2 次正常叫號（第 9 分鐘），那一格叫了過號，再等到 20 號（第 39 分）
    zn, lo_w, hi_w = timeline({"obs": obs2}, t)
    assert zn[0] == 25 and zn[30] == 30 and (lo_w[4], hi_w[4]) == (5, 21) and (lo_w[30], hi_w[30]) == (0, 0), (zn[:3], lo_w[4], hi_w[4])
    assert lo_w[10] == 10                                                       # 正常號只剩一次：等到下一次過號叫號（第 20 分）
    # 截止 09:10：第 20 分鐘現場第一次沒人（close）；第 30 分鐘有人報到（空窗 10 分）、第 39 分鐘被叫（正常＋過號各一次）
    oc = [ob(0, 1, None), ob(9, 2, None, 1), ob(20, 3, None, 0), ob(30, 3, None, 1), ob(39, 4, 2, 0)]
    assert after_close(oc, t + timedelta(minutes=10)) == (1, 2, 19.0, [10.0], t + timedelta(minutes=39))
    assert after_close(oc[:2], t + timedelta(minutes=10)) is None and after_close(oc[:3], t + timedelta(minutes=30)) == (0, 0, 0.0, [], None)
    assert after_close(oc, t + timedelta(minutes=25))[:4] == (1, 2, 14.0, [5.0])       # 截止那一刻就沒人：close = 截止時間
    assert binned([0, 2, 2, 7, 11]) == ["20.0%", "0.0%", "40.0%", "0.0%", "0.0%", "0.0%", "20.0%", "20.0%"]
    print("selftest OK")


def main():
    ap = argparse.ArgumentParser(description="過號的人怎麼插回來")
    ap.add_argument("db", nargs="?", help="收集器的 SQLite 檔")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    if not a.db:
        ap.error("請給資料庫路徑")
    days, skip, sessions = fl.load(a.db)
    sessions = [s for s in sessions if s["group"] in bl.GROUPS_USED]
    print(f"資料：{a.db}　{days[0]['d']} 到 {days[-1]['d']}，排除 {len(skip)} 天；{'、'.join(bl.GROUPS_USED)}共 {len(sessions)} 個診次")
    report(sessions, load_notices(a.db))


if __name__ == "__main__":
    main()
