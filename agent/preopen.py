#!/usr/bin/env python3
"""開診前的出門規則：還沒開始叫號時，幾點該到場（DESIGN.md §8、§11.1）。

    python3 agent/preopen.py tune <db> <bundle.pkl> [--save 檔名]     # 挑設定並驗證，約 4 分鐘
    python3 agent/preopen.py confirm <db> <bundle.pkl> --since 日期   # 存好的設定在沒看過的日子跑一次，不挑任何東西
    python3 agent/preopen.py --selftest

為什麼需要
- 模型要等第一次叫號才算得出「最快還要多久」。第一次叫號到輪到自己不到路程那麼久的人，等到那時候才通知一定過號，
  得在開診前就出門。

規則
- 表 E[午別][q][號碼] = 過去同一個號碼「輪到的時間 − 表定開診時間」的第 q 百分位（分鐘；可以是負的，有的診提早叫號）。
  意思是「這個號碼最早大概開診後幾分鐘輪到」，q 越小越保守。
- 還沒開始叫號時：現在 + 路程 ≥ 表定開診 + E − LAG 就通知出門（LAG = 通知的延遲）。只用號碼、午別、路程，不需要診次已經出現在官網。
- q 是唯一的旋鈕，每個（模式, 路程）一個。

怎麼挑、怎麼驗證（依日期切；bundle 訓練截止日以前 = 擬合期，之後 = 驗證期；再之後沒看過的日子留著確認）
- 擬合期：算表。不照表定時間開診的單位（檢查室、化療室這一類，一半以上的診次提早叫號）不進表，這條規則也不管它們。
- 驗證期：和模型的出門規則合起來重播（模型走 estimate.live_features，跟上線時同一條路），
  q 取「所有人的過號率 ≤ 模式目標（少等 10%、不過號 5%）」裡最不保守的一格。
  同一張表對每個號碼的過號機率大致一樣（都是 q），所以用所有人的過號率挑，不會犧牲號碼小的人。
- 對照：「沒有這條規則」「原本的規則」（號碼在退路的門檻以內、診次出現後才通知、表定開診時到）。
- 過號 = 到的時候燈號已經到或超過自己的號碼（同 advice.py）。這裡的使用者從 1 號算起，包含第一次叫號就被跳過的號碼
  （advice.py 和 monitor.py replay 不含）。不套最晚報到時間（同 advice.py 第 3 節）。
- 「開診前就得出門的人」= 第一次叫號到輪到 < 路程，模型幫不了他們；advice.py 評的是另外那群人。

假設與限制
- 使用者在需要通知之前就訂閱了；收到通知立刻出門，路程剛好是填的分鐘數。
- 通知跟著收集器的輪詢發（每分鐘一輪，07:30 才開始）。「時間到就發」那一列是不靠輪詢的對照。
- ponytail: 表只看號碼和午別，不分醫師、不看開診前的現場人數。要更準就把開診前的題目也拿去訓練模型。
"""
import argparse
import json
import math
import os
import sys
import time
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timedelta
from functools import lru_cache

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import estimate as es        # noqa: E402  （它會把 collector/analysis 加進路徑）
import advice as ad          # noqa: E402
import baseline as bl        # noqa: E402
import first_look as fl      # noqa: E402
import model as md           # noqa: E402
import requeue as rq         # noqa: E402

QS = (0.5, 1, 2, 3, 4, 5, 6, 7.5, 10, 12.5, 15, 20, 30)      # 表的百分位（%），由保守到不保守
EARLY_MIN, EARLY_SHARE, EARLY_N = 5, 0.5, 5        # 不照表定時間開診的科別：至少 EARLY_N 個診次、一半以上提早 EARLY_MIN 分鐘叫號
MIN_COUNT = 200                                    # 擬合期同一個號碼至少幾筆才進表；更大的號碼不適用這條規則
LAG = 2                                            # 通知的延遲（分鐘）：規則用整數分鐘判斷，再等下一輪輪詢，最多各 1 分鐘；到場時間提早這麼多
STEP = 10                                          # 驗證期每幾個號碼取一個當使用者
SHOW_N = (1, 3, 5, 10, 15, 20, 30, 40, 50, 60)
EPOCH = datetime(2026, 1, 1)
FROZEN = os.path.join(HERE, "preopen_2026-11-16.json")      # tune --save 存的設定，monitor.py 讀這一份


def absmin(t):
    """從 EPOCH 的 0 點起算的分鐘。EPOCH 是午夜，所以取整數分鐘和當天的時鐘一致。
    資料庫的時間都帶 +08:00，這裡只看牆上的時鐘。"""
    return (t.replace(tzinfo=None) - EPOCH).total_seconds() / 60


@lru_cache(maxsize=None)
def settings(path=FROZEN):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def arrive(sub, P=None):
    """還沒開始叫號時，這個訂閱最早該在表定開診後幾分鐘到場（已經扣掉通知的延遲）；這條規則不管的回 None
    （診間不照表定時間開診、號碼超出表）。sub 要有 room、time_flag、n、travel、mode。路程在兩格之間用內插，超出範圍用最外面那一格。"""
    import numpy as np
    P = P or settings()
    rows = P["E"][sub["mode"]].get(sub["time_flag"])
    if str(sub["room"]) in P["不適用的診間"] or not rows or sub["n"] > len(rows[0]):
        return None
    return float(np.interp(sub["travel"], ad.TRAVEL, [r[sub["n"] - 1] for r in rows]))


def people(s, step=1):
    """(第一次叫號的時間, [(號碼, 輪到的時間)])：第一次叫號當下已經掛到、當天燈號有走到的號碼，從 1 號起。
    第一次叫號就到或超過的號碼，輪到的時間 = 第一次叫號。"""
    P = md.prep(s)
    pts, his, t0 = P["pts"], P["his"], P["t_first"]
    tot0 = s["obs"][bisect_right(P["ots"], t0) - 1]["tot"] or 0
    out = []
    for n in range(1, tot0 + 1):
        j = bisect_right(his, n - 1)
        if (n + s["id"]) % step == 0 and j < len(his):
            out.append((n, max(pts[j], t0)))
    return t0, out


def gather(sessions, step=1):
    """每個使用者一列。時間都是 absmin。"""
    import numpy as np
    cols = defaultdict(list)
    for s in sessions:
        t0, ppl = people(s, step)
        day = absmin(datetime.fromisoformat(s["clinic_date"]))
        for n, turn in ppl:
            for k, v in (("sid", s["id"]), ("n", n), ("pm", s["time_flag"] == "P"), ("open", day + fl.OPENS[s["time_flag"]]),
                         ("turn", absmin(turn)), ("t0", absmin(t0)), ("seen", absmin(s["obs"][0]["ts"])), ("date", s["clinic_date"])):
                cols[k].append(v)
    return {k: np.array(v) for k, v in cols.items()}


def table(U):
    """{午別: 陣列[q][號碼 − 1]}。往大的號碼走不會變小（從後面取累積最小值，只會更保守）。"""
    import numpy as np
    E = {}
    for flag in "AP":
        m, rows = U["pm"] == (flag == "P"), []
        for n in range(1, int(U["n"][m].max(initial=0)) + 1):
            v = (U["turn"] - U["open"])[m & (U["n"] == n)]
            if len(v) < MIN_COUNT:
                break
            rows.append(np.percentile(v, QS))
        if rows:
            E[flag] =np.minimum.accumulate(np.array(rows).T[:, ::-1], axis=1)[:, ::-1]
    return E


def look(E, U, qi):
    """每個人的 E。E = {午別: 陣列[q][號碼 − 1]}，qi 是第幾格；號碼超出表的是 inf（這條規則不管）。"""
    import numpy as np
    out = np.full(len(U["n"]), np.inf)
    for flag, a in E.items():
        m = U["pm"] == (flag == "P")
        n = U["n"][m]
        out[m] = np.where(n <= a.shape[1], a[qi][np.minimum(n, a.shape[1]) - 1], np.inf)
    return out


def fire(U, r, polls, need_seen=False):
    """照規則幾點通知（absmin）；r = 規則成立的時間。第一次叫號前沒成立就是 inf（之後歸模型管）。
    monitor.tick 用整數分鐘判斷，所以是第一輪「時間 ≥ ceil(r)」的輪詢。polls=None：不靠輪詢，時間到就發。
    need_seen：診次出現在官網之後才發（原本的規則）。"""
    import numpy as np
    r = np.ceil(r)
    if need_seen:
        r = np.maximum(r, U["seen"])
    if polls is not None:
        r = np.append(polls, np.inf)[np.searchsorted(polls, r)]      # 之後沒有輪詢了就是 inf
    return np.where(r < U["t0"], r, np.inf)


def stat(late, wait, m, mean=False):
    import numpy as np
    w = wait[m & ~late]
    if not m.any():
        return "—"
    tail = f"／{w.mean():.0f} 分" if mean and len(w) else ""
    return f"{100 * late[m].mean():.1f}%／{np.median(w):.0f} 分{tail}" if len(w) else f"{100 * late[m].mean():.1f}%"


def model_leave(B, sessions, val, U, step):
    """驗證期每個人照模型的規則幾點出門：{(模式, 路程): absmin}；等不到通知（或沒有題目可問）是 inf。
    逐分鐘問的方式同 estimate.check。"""
    import numpy as np
    idx = {key: i for i, key in enumerate(zip(U["sid"].tolist(), U["n"].tolist()))}
    M = {(mode, T): np.full(len(idx), np.inf) for mode in es.MODES for T in ad.TRAVEL}
    T0 = time.time()
    for d in sorted({s["clinic_date"] for s in val}):
        ctx, F, who, minute, actual, start = es.day_context(sessions, d), [], [], [], [], []
        for s in (s for s in val if s["clinic_date"] == d):
            t0, ppl = people(s, step)
            t_of = {n: t for n, t in ppl if t > t0}
            per = {n: [] for n in t_of}
            for i in range(max((math.ceil(md.minutes(t, t0)) for t in t_of.values()), default=0)):
                now = t0 + timedelta(minutes=i)
                ns = [n for n, t in t_of.items() if i < math.ceil(md.minutes(t, t0))]
                for n, (f, _) in es.live_features(B, ctx, s, now, ns).items():
                    per[n].append((i, md.minutes(t_of[n], now), f))
            for n, rows in per.items():
                if rows:
                    who.append((idx[(s["id"], n)], absmin(t0)))
                    start.append(len(minute))
                    minute += [r[0] for r in rows]
                    actual += [r[1] for r in rows]
                    F += [r[2] for r in rows]
        C = es.cols(B, F)
        R = {"minute": np.array(minute), "actual": np.array(actual), "start": np.array(start)}
        iu, t0s = np.array([w[0] for w in who]), np.array([w[1] for w in who])
        for (mode, T), out in M.items():
            first = ad.outcome(ad.at(C, es.kappa_of(B, mode, T)), T, R)[2]
            out[iu] = np.where(first < len(minute), t0s + R["minute"][np.minimum(first, len(minute) - 1)], np.inf)
        print(f"  …{d} 重播完成：{len(who)} 人、{len(minute)} 列（{time.time() - T0:.0f} 秒）", flush=True)
    return M


def result(U, leave, T, r, polls, **kw):
    """(有沒有過號, 空等幾分鐘, 是不是靠開診前的規則出門)。leave = 照模型幾點出門；r = 開診前的規則成立的時間，None = 沒有這條規則。"""
    import numpy as np
    p = np.full(len(U["n"]), np.inf) if r is None else fire(U, r, polls, **kw)
    arrive = np.minimum(p, leave) + T
    return arrive > U["turn"], U["turn"] - arrive, np.isfinite(p)


def load(db):
    """(週間日診的診次, 每一輪輪詢結束的時間)"""
    import numpy as np
    sessions = [s for s in fl.load(db)[2] if s["group"] in bl.GROUPS_USED]
    notices = rq.load_notices(db)
    for s in sessions:
        s["notices"] = notices.get(s["id"], [])
    return sessions, np.array([absmin(datetime.fromisoformat(r[0])) for r in es.ro(db).execute(
        "SELECT finished_at FROM polls WHERE finished_at IS NOT NULL ORDER BY finished_at")])


def early_rooms(sessions):
    """不照表定時間開診的單位（檢查室、化療室這一類）：有一半以上的診次在表定開診 EARLY_MIN 分鐘前就開始叫號的科別。
    回傳（科別, 它們用過的診間）。訂閱只知道診間，所以規則用診間認。"""
    by = defaultdict(list)
    for s in sessions:
        by[s["section"]].append(fl.OPENS[s["time_flag"]] - absmin(s["calls"][0][0]) % 1440 >= EARLY_MIN)
    secs = {k for k, v in by.items() if len(v) >= EARLY_N and sum(v) >= EARLY_SHARE * len(v)}
    return sorted(secs), sorted({s["room"] for s in sessions if s["section"] in secs})


def tune(db, bundle, save=None):
    import numpy as np
    T0 = time.time()
    B = es.load(bundle)
    sessions, polls = load(db)
    called = [s for s in sessions if s["calls"]]
    secs, rooms = early_rooms([s for s in called if s["clinic_date"] <= B["through"]])
    used = [s for s in called if s["room"] not in rooms]
    fit = [s for s in used if s["clinic_date"] <= B["through"]]
    val = [s for s in used if s["clinic_date"] > B["through"]]
    if not val:
        raise SystemExit(f"資料庫裡沒有 {B['through']} 以後的週間日診，沒有東西可以驗證。")
    days = lambda ss: f"{min(s['clinic_date'] for s in ss)} 到 {max(s['clinic_date'] for s in ss)}（{len({s['clinic_date'] for s in ss})} 天、{len(ss)} 個診次）"
    Uf, Uv = gather(fit), gather(val, STEP)
    print(f"擬合期 {days(fit)}，{len(Uf['n'])} 人（每個號碼都算）；驗證期 {days(val)}，{len(Uv['n'])} 人（每 {STEP} 個號碼取一個）。")
    print(f"不照表定時間開診、這條規則不管的科別：{'、'.join(secs)}（診間 {'、'.join(rooms)}），共 {len(called) - len(used)} 個診次不算"
          f"（其中 {sum(s['section'] not in secs for s in called if s['room'] in rooms)} 個是別的科別用同一個診間）。")
    E = table(Uf)

    fl.section("1. 表：這個號碼最早大概在表定開診後幾分鐘輪到（擬合期）")
    for flag, name in (("A", "上午"), ("P", "下午")):
        ns = [n for n in SHOW_N if n <= E[flag].shape[1]]
        print(f"  {name}（表到 {E[flag].shape[1]} 號）")
        fl.table(["百分位"] + [f"{n} 號" for n in ns], [[f"P{q:g}"] + [f"{E[flag][i][n - 1]:.0f}" for n in ns] for i, q in enumerate(QS)])

    fl.section("2. 驗證期：和模型的出門規則合起來重播，挑 q")
    M = model_leave(B, sessions, val, Uv, STEP)
    everyone = np.ones(len(Uv["n"]), bool)
    pre = {T: Uv["turn"] - Uv["t0"] < T for T in ad.TRAVEL}                 # 開診前就得出門的人
    new = lambda qi, T: Uv["open"] + look(E, Uv, qi) - LAG - T              # 新規則成立的時間

    def outcome(mode, T, r, polls_=polls, **kw):
        return result(Uv, M[(mode, T)], T, r, polls_, **kw)

    old = lambda mode, T: outcome(mode, T, np.where(Uv["n"] <= es.gap_of(B, mode, T), Uv["open"] - T, np.inf), need_seen=True)
    head, pick = [""] + [f"路程 {T} 分" for T in ad.TRAVEL], {}
    for mode, target in es.MODES.items():
        res = {(i, T): outcome(mode, T, new(i, T)) for i in range(len(QS)) for T in ad.TRAVEL}
        pick[mode] = [ad.pick([res[(i, T)][0].mean() for i in range(len(QS))], target) for T in ad.TRAVEL]
        print(f"\n  {mode}（目標：所有人的過號率 ≤ {target:.0%}）。每格：所有人的過號率／空等中位／空等平均；★ = 挑到的")
        fl.table(head, [["沒有開診前的規則"] + [stat(*outcome(mode, T, None)[:2], everyone, True) for T in ad.TRAVEL],
                        ["原本的規則"] + [stat(*old(mode, T)[:2], everyone, True) for T in ad.TRAVEL]] + [
            [f"P{q:g}"] + [stat(*res[(i, T)][:2], everyone, True) + ("★" if pick[mode][j] == i else "") for j, T in enumerate(ad.TRAVEL)]
            for i, q in enumerate(QS)])
        over = [T for j, T in enumerate(ad.TRAVEL) if res[(pick[mode][j], T)][0].mean() > target]
        if over:
            print(f"  最保守的一格也超過目標：路程 {over} 分")

    fl.section("3. 挑到的設定在驗證期的細節（每格：過號率／空等中位）")
    bands = ((1, 5), (6, 15), (16, 30), (31, 999))
    for mode in es.MODES:
        mine = {T: outcome(mode, T, new(pick[mode][j], T)) for j, T in enumerate(ad.TRAVEL)}
        seen = {T: outcome(mode, T, new(pick[mode][j], T), need_seen=True) for j, T in enumerate(ad.TRAVEL)}
        clock = {T: outcome(mode, T, new(pick[mode][j], T), None) for j, T in enumerate(ad.TRAVEL)}
        row = lambda label, f: [label] + [f(T) for T in ad.TRAVEL]
        body = [row("用的百分位", lambda T: f"P{QS[pick[mode][ad.TRAVEL.index(T)]]:g}"),
                row("開診前就得出門的人占", lambda T: f"{100 * pre[T].mean():.0f}%"),
                row("開診前就得出門：原本的規則", lambda T: stat(*old(mode, T)[:2], pre[T])),
                row("開診前就得出門：新規則", lambda T: stat(*mine[T][:2], pre[T])),
                row("開診後才需要出門：沒有開診前的規則", lambda T: stat(*outcome(mode, T, None)[:2], ~pre[T])),
                row("開診後才需要出門：原本的規則", lambda T: stat(*old(mode, T)[:2], ~pre[T])),
                row("開診後才需要出門：新規則", lambda T: stat(*mine[T][:2], ~pre[T])),
                row("靠開診前的規則出門：原本的規則", lambda T: f"{100 * old(mode, T)[2].mean():.0f}%"),
                row("靠開診前的規則出門：新規則", lambda T: f"{100 * mine[T][2].mean():.0f}%"),
                row("所有人：新規則，診次出現後才發", lambda T: stat(*seen[T][:2], everyone)),
                row("所有人：新規則，不靠輪詢、時間到就發", lambda T: stat(*clock[T][:2], everyone)),
                row("新規則，上午診", lambda T: stat(*mine[T][:2], ~Uv["pm"])),
                row("新規則，下午診", lambda T: stat(*mine[T][:2], Uv["pm"]))]
        body += [row(f"新規則，{a}–{b} 號" if b < 999 else f"新規則，{a} 號以上", lambda T, a=a, b=b: stat(*mine[T][:2], (Uv["n"] >= a) & (Uv["n"] <= b)))
                 for a, b in bands]
        print(f"\n  {mode}")
        fl.table(head, body)

    if save:
        out = {"資料到": B["through"], "說明": f"E[模式][午別][第幾個路程][號碼 − 1] = 最早在表定開診後幾分鐘到場，已經扣掉通知的延遲 {LAG} 分鐘；路程依序是 {list(ad.TRAVEL)} 分鐘",
               "不適用的診間": rooms, "百分位": {mode: [QS[i] for i in pick[mode]] for mode in pick},
               "E": {mode: {flag: [[round(float(x) - LAG, 1) for x in E[flag][i]] for i in pick[mode]] for flag in E} for mode in pick}}
        with open(save, "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False)
        print(f"\n設定存到 {save}")
    print(f"\n總時間 {(time.time() - T0) / 60:.0f} 分鐘")


def confirm(db, bundle, since):
    """存好的設定（FROZEN 和 bundle）在 since 以後的日子跑一次。什麼都不挑；人和過號的定義同 tune。"""
    import numpy as np
    T0 = time.time()
    B, P = es.load(bundle), settings()
    assert P["資料到"] == B["through"], "開診前的設定和 bundle 不是同一個截止日"
    sessions, polls = load(db)
    val = [s for s in sessions if s["calls"] and s["clinic_date"] >= since and s["room"] not in P["不適用的診間"]]
    if not val:
        raise SystemExit(f"資料庫裡沒有 {since} 以後的週間日診。")
    U = gather(val, STEP)
    days = sorted(set(U["date"].tolist()))
    print(f"設定：{os.path.basename(FROZEN)}、bundle 訓練到 {B['through']}。確認期 {days[0]} 到 {days[-1]}"
          f"（{len(days)} 天、{len(val)} 個診次、{len(U['n'])} 人，每 {STEP} 個號碼取一個）。")
    M = model_leave(B, sessions, val, U, STEP)
    everyone, head = np.ones(len(U["n"]), bool), [""] + [f"路程 {T} 分" for T in ad.TRAVEL]
    for mode, target in es.MODES.items():
        E = {flag: np.array(rows) + LAG for flag, rows in P["E"][mode].items()}        # 存的時候扣過 LAG，加回來和 tune 同一個算法
        res = lambda T, r, **kw: result(U, M[(mode, T)], T, r, polls, **kw)
        none = {T: res(T, None) for T in ad.TRAVEL}
        old = {T: res(T, np.where(U["n"] <= es.gap_of(B, mode, T), U["open"] - T, np.inf), need_seen=True) for T in ad.TRAVEL}
        new = {T: res(T, U["open"] + look(E, U, j) - LAG - T) for j, T in enumerate(ad.TRAVEL)}
        pre = {T: U["turn"] - U["t0"] < T for T in ad.TRAVEL}
        daily = {T: [100 * new[T][0][U["date"] == d].mean() for d in days] for T in ad.TRAVEL}
        row = lambda label, f: [label] + [f(T) for T in ad.TRAVEL]
        body = [row("用的百分位", lambda T: f"P{P['百分位'][mode][ad.TRAVEL.index(T)]:g}"),
                row("所有人：沒有開診前的規則", lambda T: stat(*none[T][:2], everyone, True)),
                row("所有人：原本的規則", lambda T: stat(*old[T][:2], everyone, True)),
                row("所有人：新規則", lambda T: stat(*new[T][:2], everyone, True)),
                row("所有人：新規則，每天過號率的最低–最高", lambda T: f"{min(daily[T]):.1f}–{max(daily[T]):.1f}%"),
                row("開診前就得出門的人占", lambda T: f"{100 * pre[T].mean():.0f}%"),
                row("開診前就得出門：原本的規則", lambda T: stat(*old[T][:2], pre[T])),
                row("開診前就得出門：新規則", lambda T: stat(*new[T][:2], pre[T])),
                row("開診後才需要出門：沒有開診前的規則", lambda T: stat(*none[T][:2], ~pre[T])),
                row("開診後才需要出門：新規則", lambda T: stat(*new[T][:2], ~pre[T])),
                row("靠開診前的規則出門：新規則", lambda T: f"{100 * new[T][2].mean():.0f}%"),
                row("新規則，上午診", lambda T: stat(*new[T][:2], ~U["pm"])),
                row("新規則，下午診", lambda T: stat(*new[T][:2], U["pm"]))]
        body += [row(f"新規則，{a}–{b} 號" if b < 999 else f"新規則，{a} 號以上", lambda T, a=a, b=b: stat(*new[T][:2], (U["n"] >= a) & (U["n"] <= b)))
                 for a, b in ((1, 5), (6, 15), (16, 30), (31, 999))]
        print(f"\n  {mode}（目標：所有人的過號率 ≤ {target:.0%}）。每格：過號率／空等中位［／空等平均］")
        fl.table(head, body)
    print(f"\n總時間 {(time.time() - T0) / 60:.0f} 分鐘")


# ---------- 自我檢查 ----------

def selftest():
    import numpy as np
    global MIN_COUNT
    t0 = datetime(2026, 11, 2, 8, 30)
    # 一個診次：08:30 第一次叫號就是 3 號，之後每 2 分鐘一號
    obs = [{"ts": t0 - timedelta(minutes=20), "cur": 0, "tot": 10, "wait": 0, "doctor": "甲", "mdelay": None}] + [
        {"ts": t0 + timedelta(minutes=2 * i), "cur": 3 + i, "tot": 10, "wait": 5, "doctor": "甲", "mdelay": None} for i in range(8)]
    s = {"id": 0, "obs": obs, "time_flag": "A", "clinic_date": "2026-11-02"}
    first, ppl = people(s)
    assert first == t0 and ppl[:4] == [(1, t0), (2, t0), (3, t0), (4, t0 + timedelta(minutes=2))] and len(ppl) == 10
    assert [n for n, _ in people(s, 5)[1]] == [5, 10]
    U = gather([s])
    assert (U["turn"] - U["open"]).tolist() == [0, 0, 0, 2, 4, 6, 8, 10, 12, 14] and U["seen"][0] == U["open"][0] - 20
    # 表：只有一個診次，每個百分位都等於它自己；累積最小值讓它往大的號碼不會變小
    keep, MIN_COUNT = MIN_COUNT, 1
    E = table(U)
    MIN_COUNT = keep
    assert E["A"].shape == (len(QS), 10) and E["A"][0].tolist() == [0, 0, 0, 2, 4, 6, 8, 10, 12, 14]
    E["A"] = np.vstack([E["A"][:1] - 5, E["A"][1:]])                       # 第 0 格改成提早 5 分鐘
    assert look(E, U, 0)[3] == -3 and look({"A": E["A"][:, :4]}, U, 0)[4] == np.inf      # 超出表的號碼不管
    # 幾點通知：ceil 到整數分鐘後的第一輪輪詢；第一次叫號之後才成立的不算；need_seen 要等診次出現
    polls = U["open"][0] + np.array([-30.5, -29.5, -10.5, -9.5, 0.5])
    r = U["open"] + look(E, U, 0) - 15                                     # 路程 15 分：4 號該在 08:12 出門
    p = fire(U, r, polls)
    assert p[3] == polls[2] and fire(U, r, None)[3] == U["open"][3] - 18 and p[9] == np.inf      # 10 號的時間在第一次叫號之後
    assert fire(U, r - 20, polls)[3] == polls[0] and fire(U, r - 20, polls, need_seen=True)[3] == polls[2]
    assert fire(U, r - 60, np.array([]))[3] == np.inf
    # 結果：4 號 08:32 輪到。跟著輪詢 08:20 才通知，08:35 到，過號；時間到就發是 08:12 出門、08:27 到，空等 5 分鐘
    none = np.full(10, np.inf)
    late, wait, by = result(U, none, 15, r, polls)
    assert late[3] and by[3] and not result(U, none, 15, None, polls)[2].any()
    late, wait, _ = result(U, none, 15, r, None)
    assert not late[3] and wait[3] == 5
    # 不照表定時間開診的科別：一半以上的診次提早叫號才算，偶爾提早的不算
    mk = lambda sec, room, m: {"section": sec, "room": room, "time_flag": "A", "calls": [(t0 + timedelta(minutes=m), 1)]}
    assert early_rooms([mk("X", "999", -60)] * 5 + [mk("Y", "1", 0)] * 5 + [mk("Y", "1", -60)] * 2) == (["X"], ["999"])
    # 上線時查表：路程內插、號碼超出表、不適用的診間
    P = {"不適用的診間": ["999"], "E": {"少等": {"A": [[0.0, 4.0]] * 3 + [[10.0, 20.0]] * 3}}}
    q = {"room": 2101, "time_flag": "A", "n": 2, "travel": 15, "mode": "少等"}
    assert arrive(q, P) == 4.0 and abs(arrive(dict(q, travel=20), P) - (4 + 16 / 3)) < 1e-9 and arrive(dict(q, travel=90), P) == 20.0
    assert arrive(dict(q, n=3), P) is None and arrive(dict(q, room="999"), P) is None and arrive(dict(q, time_flag="P"), P) is None
    print("selftest OK")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", nargs="?", choices=("tune", "confirm"))
    ap.add_argument("db", nargs="?")
    ap.add_argument("bundle", nargs="?")
    ap.add_argument("--save")
    ap.add_argument("--since", help="confirm：從哪一天起（YYYY-MM-DD）")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    if not (a.cmd and a.db and a.bundle):
        ap.error("用法見檔案開頭，或用 --selftest")
    if a.cmd == "confirm":
        if not a.since:
            ap.error("confirm 要給 --since")
        return confirm(a.db, a.bundle, a.since)
    tune(a.db, a.bundle, a.save)


if __name__ == "__main__":
    main()
