#!/usr/bin/env python3
"""即時估「最快還要多久」：把 collector/analysis 驗證過的做法包成 Agent 用得到的東西。

    python3 agent/estimate.py train <db> <bundle.pkl>     # 訓練並存檔。在 Mac 上跑，約 15 分鐘
    python3 agent/estimate.py check <db> <bundle.pkl>     # 用 bundle 訓練截止日之後的日子核對（見下）
    python3 agent/estimate.py context <db> <日期>          # 只量「當天的醫師歷史」要算多久、吃多少記憶體
    python3 agent/estimate.py --selftest

需要 numpy 和 scikit-learn 1.7 以上（跟 collector/analysis/model.py 一樣）。

做法（DESIGN.md §6.2、§8；數字的依據在 collector/README.md「用沒看過的資料確認」）
- 特徵、基準線、最晚報到時間都直接呼叫 collector/analysis 的函式，不另外寫一份。
- 模型：10 個分位數各一個梯度提升模型，訓練方式跟 advice.py 給測試期用的模型一樣
  （最後 VAL_DAYS 個門診日用來決定幾棵樹，再用全部資料重訓）。
- 出門模式：少等 = 過號率目標 10%，不過號 = 5%。旋鈕和退路的門檻讀 frozen_2026-11-16.json，不重挑。
- 路程不在 5／10／15／30／45／60 分鐘上的，旋鈕在相鄰兩格之間內插；超出 5–60 的用最近的一格（沒有驗證過）。
- 還差超過 50 號：模型沒學過，改用「醫師歷史＋進度」乘上訓練資料的分位數倍數（跟 advice.py 一樣）。

即時怎麼問（live_features）
- 只用 now 以前的紀錄。baseline.make_samples 要等燈號走到那個號碼才出題，所以在最後補一筆很久以後的假紀錄；
  model.leak_check 和 advice.py 用的是同一招，特徵保證一樣。
- 算不出來的情況不回傳：還沒有第一次叫號、燈號已經到或超過那個號碼、號碼比目前的最末號大。

check 核對四件事
1. load_session 從資料庫讀出來的診次，和 first_look.load 的一樣。
2. 即時算的特徵（紀錄切到發問當下、醫師歷史只用當天以前）和事後算的完全相同。抽樣，至少 300 題。
3. 照 advice.py 第 3 節的定義重播出門規則（只有「最快還要多久 ≤ 路程」，不套最晚報到時間），印出過號率和空等中位。
   用 11/16 的資料庫訓練、11/26 的資料庫核對時，應該接近確認的結果：少等 7.9–9.1%／20–51 分，不過號 3.5–5.1%／25–65 分。
   使用者每 STEP_CHECK 個號碼取一個（advice.py 是每 3 個），所以有抽樣誤差。
4. 查詢和出門通知講的「預估幾點到幾點輪到」（monitor.window）：實際輪到的時間比範圍早、在裡面、比範圍晚各占多少，範圍多寬。
   11/17–12/11（2026-12-15 量）：後緣用 P80 時 71–78% 在裡面、21% 比範圍晚，出門通知那一刻的寬度中位 48–98 分鐘；
   用 P90 是 81–87%、11%，寬 20–25 分鐘。目前用 P80（LATE）。

假設與限制
- 只處理週間上午、下午診（baseline.GROUPS_USED）。週六和夜診沒有訓練資料也沒有驗證。
- 上線時當天的醫師歷史用 past_sessions 一個診次一個診次讀（context_of），不把整個資料庫放進記憶體；
  結果和 first_look.load 整個讀進來的一樣（check 會核對）。
- ponytail: 沒有「模型不能用」時的退路。bundle 載不進來程式就停，不會默默降級。
"""
import argparse
import json
import math
import os
import pickle
import random
import sqlite3
import statistics as st
import sys
import time
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "collector", "analysis"))

import advice as ad          # noqa: E402
import baseline as bl        # noqa: E402
import first_look as fl      # noqa: E402
import model as md           # noqa: E402
import requeue as rq         # noqa: E402

FROZEN = os.path.join(HERE, "..", "collector", "analysis", "frozen_2026-11-16.json")
MODES = {"少等": 0.1, "不過號": 0.05}        # 出門模式 → 過號率目標（frozen 檔裡第 3 節的鍵）
IK, IB = md.NAMES.index("k"), md.NAMES.index("base_pred")
NOHIST = [0.0] + [md.NAN] * (len(md.HIST) - 1)       # 沒有歷史的醫師：make_history 回的就是這個
FAR = timedelta(hours=9)                    # 假紀錄放在多久以後
STEP_CHECK = 30                             # check 重播時每幾個號碼取一個當使用者（要是 advice.STEP 的倍數）
PARITY = 300                                # check 至少核對幾題的特徵
SHOW_GAP = 8                                # 還差幾號以上才講分鐘數和「預估幾點到幾點輪到」（DESIGN.md §6.2），不到就講「隨時可能輪到」
LATE = 80                                   # 「預估幾點到幾點輪到」的後緣用哪個分位數；前緣就是「最快還要多久」。check 第 4 節量實際落在裡面的比例


# ---------- 凍結的設定 ----------

def frozen_settings(path=FROZEN):
    """{"kappa": {模式: 六個路程的旋鈕}, "gap": {模式: 六個路程「還差幾號就出門」的門檻}}。"""
    import numpy as np
    with open(path, encoding="utf-8") as fh:
        fz = json.load(fh)
    m = np.array(fz["心算係數"])
    coef = np.concatenate([m[0] * np.array(ad.SHRINK), m[:len(ad.QS)]])     # 心算每一格的係數（同 advice.py 第 3 節）
    out = {"kappa": {}, "gap": {}}
    for mode, target in MODES.items():
        out["kappa"][mode] = [ad.K[fz["picks"][f"3|模型|{T}|{target}"]] for T in ad.TRAVEL]
        out["gap"][mode] = [int(T / (ad.PACE * ad.at(coef[None, :], ad.K[fz["picks"][f"3|心算，持續盯著官網|{T}|{target}"]])[0]))
                            for T in ad.TRAVEL]
    return out


def kappa_of(B, mode, travel):
    """這個模式、這個路程用哪個旋鈕。np.interp 在兩端會停在最外面那一格。"""
    import numpy as np
    return float(np.interp(travel, ad.TRAVEL, B["kappa"][mode]))


def gap_of(B, mode, travel):
    """退路：還差幾號就出門。"""
    import numpy as np
    return float(np.interp(travel, ad.TRAVEL, B["gap"][mode]))


# ---------- 模型 ----------

def cols(B, F):
    """特徵矩陣 → 旋鈕的欄位（advice.knob_cols 的格式），之後用 advice.at(欄位, 旋鈕) 取「最快還要多久」。"""
    import numpy as np
    F = np.asarray(F, dtype=float)
    pred = {q: np.exp(B["models"][q].predict(F)) for q in ad.QS}             # 模型學的是 log(分鐘)
    g = np.column_stack([pred[q] for q in ad.QS + (ad.HI,)])
    far = F[:, IK] > bl.HORIZONS[-1]                                         # 超過 50 號：退回基準線
    g[far] = F[far, IB][:, None] * B["mult"][-1]                             # 這些題目一定歸在最遠那一組
    return ad.knob_cols(g)


def late(C):
    """「預估幾點到幾點輪到」的後緣：每一列幾分鐘。"""
    return C[:, len(ad.SHRINK) + ad.QS.index(LATE)]


def train(db, out):
    import numpy as np
    import sklearn
    from extra_info import BEST
    T0 = time.time()
    tick = lambda msg: print(f"  …{msg}（{time.time() - T0:.0f} 秒）", flush=True)
    bl.TEST_DAYS = 0        # ponytail: 借 baseline.run 的逐日滾動；測試期 0 天 = 全部都是訓練資料
    r = bl.run(db)
    by_id = {s["id"]: s for s in r["sessions"]}
    sec_id = {c: i for i, c in enumerate(sorted({s["section"] for s in r["sessions"]}))}
    ctx = (md.make_history(r["sessions"]), rq.load_notices(db), sec_id)
    cal, preps = [x for x in r["cal"] if x["bucket"] != "開診前"], {}

    def prep(s):
        if s["id"] not in preps:
            preps[s["id"]] = md.prep(s)
        return preps[s["id"]]

    X = np.array([md.features(by_id[x["sid"]], prep(by_id[x["sid"]]), x, *ctx) for x in cal], dtype=float)
    y = np.array([x["actual"] for x in cal])
    bk = np.array([ad.BK.index(x["bucket"]) for x in cal])
    date = np.array([by_id[x["sid"]]["clinic_date"] for x in cal])
    days = sorted(set(date))
    val = np.isin(date, days[-md.VAL_DAYS:])
    print(f"訓練資料：{days[0]} 到 {days[-1]}，{len(y)} 題；決定幾棵樹用最後 {md.VAL_DAYS} 個門診日（{days[-md.VAL_DAYS]} 起，{int(val.sum())} 題）。")
    tick("特徵算好了")
    cat, models = [md.NAMES.index("sec")], {}
    for q in ad.QS:
        m = md.make_model(BEST, q / 100, 0, md.MAX_ITER, cat, early_stopping=True, scoring="loss",
                          n_iter_no_change=md.PATIENCE, tol=0.0)
        m.fit(X[~val], np.log(y[~val]), X_val=X[val], y_val=np.log(y[val]))
        it = max(1, int(np.argmax(m.validation_score_)))
        models[q] = md.fit_predict(BEST, q / 100, 0, it, cat, X, y, X[:1])[1]
        tick(f"P{q}（{it} 棵樹）")
    B = {"models": models, "sec_id": sec_id, "m": r["m"], "g": r["g"], "sec_rate": r["sec_rate"],
         "mult": ad.fit_mult(X[:, IK] * ad.PACE, X[:, IB], bk, y)["醫師歷史＋進度"], **frozen_settings(), "through": str(days[-1])}
    ref = X[::max(1, len(X) // 50)][:50]
    B["ref"] = (ref, cols(B, ref))          # 載入時重算這幾列，結果不一樣就是函式庫或檔案有問題
    with open(out + ".tmp", "wb") as fh:
        pickle.dump((np.__version__, sklearn.__version__), fh)      # 版本單獨放前面：版本不合時不用先把模型讀進來
        pickle.dump(B, fh, protocol=pickle.HIGHEST_PROTOCOL)
    os.replace(out + ".tmp", out)
    print(f"存到 {out}（{os.path.getsize(out) / 1e6:.1f} MB），總時間 {(time.time() - T0) / 60:.0f} 分鐘")


def load(path):
    import numpy as np
    import sklearn
    with open(path, "rb") as fh:
        want, have = pickle.load(fh), (np.__version__, sklearn.__version__)
        if want != have:
            raise SystemExit(f"{path} 是用 numpy {want[0]}、scikit-learn {want[1]} 存的，這裡是 {have[0]}、{have[1]}。版本要一樣。")
        B = pickle.load(fh)
    if not np.allclose(cols(B, B["ref"][0]), B["ref"][1], rtol=1e-9, equal_nan=True):
        raise SystemExit(f"{path} 載入後算出來的數字和存檔時不一樣，不能用。")
    return B


# ---------- 讀資料 ----------

def ro(path):
    """唯讀連線。不要用 vghtc_collector.open_db，它會寫入。"""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def load_session(conn, sid, until=None, notices=None):
    """一個診次，格式同 first_look.load 的診次，另外多一個 notices = [(時間, 公告)]。until 給了就只留那之前的紀錄。
    notices 給了就不查公告（notice_changes 沒有診次的索引，查一次要掃整張表；一次讀很多診次時由呼叫的人先讀好）。"""
    s = dict(conn.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone())
    s["first_seen"], s["last_seen"] = datetime.fromisoformat(s["first_seen"]), datetime.fromisoformat(s["last_seen"])
    s["group"] = fl.group_of(s["clinic_date"], s["time_flag"])
    keep = lambda t: until is None or t <= until
    s["obs"] = []
    for r in conn.execute("SELECT session_id, ts, cur_seq cur, tot_seq tot, cur_waiting wait, delay_waiting delay, max_delay_seq mdelay, "
                          "doctor, reg_seq, case_no, finish_code FROM observations WHERE session_id=? ORDER BY ts", (sid,)):
        o = dict(r)
        o["ts"] = datetime.fromisoformat(o["ts"])
        if keep(o["ts"]):
            s["obs"].append(o)
    s["notices"] = notices if notices is not None else [(t, txt or "") for t, txt in (
        (datetime.fromisoformat(ts), txt) for ts, txt in conn.execute(
            "SELECT ts, notice FROM notice_changes WHERE session_id=? ORDER BY ts", (sid,))) if keep(t)]
    s["calls"] = fl.real_calls(s["obs"])
    s["pace"] = fl.pace(s["calls"])
    s["doc"] = (s["section"], s["obs"][-1]["doctor"]) if s["obs"] else None
    return s


def day_context(sessions, today):
    """today 那天要用的醫師歷史，只看 today 以前的診次：
    pace = {(科別, 醫師): 平均每號幾分鐘}（同 baseline.run 的逐日滾動），hist = {(科別, 醫師): model.make_history 的那一列}。"""
    pace, docs = defaultdict(list), set()

    def past():                                  # 只走一遍：sessions 可以是一個一個吐出來的（past_sessions），用完就丟
        for s in sessions:
            if s["group"] in bl.GROUPS_USED and s["clinic_date"] < today:
                if s["pace"] is not None:
                    pace[s["doc"]].append(s["pace"])
                docs.add(s["doc"])
                yield s

    h = md.make_history(past())
    return {"today": today, "pace": {d: st.mean(v) for d, v in pace.items()}, "hist": {d: h(d, today) for d in docs}}


def past_sessions(conn, today):
    """today 以前、週間上午下午診的診次，一次吐一個（記憶體只放一個診次）。排除的日子和沒有紀錄的診次同 first_look.load。
    不帶公告（notices 是空的）：算醫師歷史用不到，而且公告那張表沒有索引，一個診次查一次太慢。"""
    skip = {d for d, rec in conn.execute("SELECT substr(started_at,1,10) d, sum(records) FROM polls GROUP BY d") if not rec}
    typhoon = {r[0] for r in conn.execute("SELECT DISTINCT session_id FROM notice_changes WHERE notice LIKE '%颱風%'")}
    rows, per_day = conn.execute("SELECT id, clinic_date, time_flag FROM sessions ORDER BY id").fetchall(), defaultdict(lambda: [0, 0])
    for sid, d, _ in rows:
        per_day[d][0] += 1
        per_day[d][1] += sid in typhoon
    skip |= {d for d, (n, ty) in per_day.items() if ty * 2 > n}          # 颱風特別門診：過半的診次公告有「颱風」
    for sid, d, flag in rows:
        if d < today and d not in skip and fl.group_of(d, flag) in bl.GROUPS_USED:
            s = load_session(conn, sid, notices=[])
            if s["obs"]:
                yield s


def context_of(db, today, cache=None):
    """上線時用：直接從資料庫算 today 的醫師歷史。cache 給了檔名就存一份，同一天再問（服務重開）直接讀檔。"""
    if cache and os.path.exists(cache):
        with open(cache, "rb") as fh:
            ctx = pickle.load(fh)
        if ctx.get("today") == today:
            return ctx
    ctx = day_context(past_sessions(ro(db), today), today)
    if cache:
        with open(cache + ".tmp", "wb") as fh:
            pickle.dump(ctx, fh)
        os.replace(cache + ".tmp", cache)
    return ctx


# ---------- 即時估計 ----------

def live_features(B, ctx, s, now, ns):
    """{號碼: (特徵, 還差幾號)}，只用 now 以前的紀錄。算不出來的號碼不在裡面。"""
    obs = [o for o in s["obs"] if o["ts"] <= now]
    ps = bl.passes(obs)
    if not any(p[3] for p in ps):                # 還沒有第一次叫號
        return {}
    ns = [n for n in ns if n > ps[-1][1]]        # 燈號已經到或超過的號碼不問
    if not ns:
        return {}
    s2 = dict(s, obs=obs + [dict(obs[-1], ts=now + FAR, cur=10 ** 6)], pace=None)
    rate = lambda sec, doc: ctx["pace"].get((sec, doc), B["sec_rate"].get(sec, B["g"]))
    hist = lambda doc, date: ctx["hist"].get(doc, NOHIST)
    P, notices = md.prep(s2), {s["id"]: s.get("notices", ())}
    return {x["n"]: (md.features(s2, P, x, hist, notices, B["sec_id"]), x["k"])
            for x in bl.make_samples(s2, B["m"], B["g"], rate, [(now, n) for n in ns])[0]}


def earliest(B, ctx, s, now, n, mode, travel):
    """(最快還要幾分鐘, 還差幾號, 多半在幾分鐘內輪到)；算不出來回 None（原因見 live_features）。"""
    got = live_features(B, ctx, s, now, [n]).get(n)
    if not got:
        return None
    C = cols(B, [got[0]])
    return float(ad.at(C, kappa_of(B, mode, travel))[0]), got[1], float(late(C)[0])


# ---------- 核對 ----------

def same(a, b):
    return len(a) == len(b) and all(u == v or (u != u and v != v) for u, v in zip(a, b))


def check(db, path):
    import numpy as np
    T0 = time.time()
    tick = lambda msg: print(f"  …{msg}（{time.time() - T0:.0f} 秒）", flush=True)
    B = load(path)
    sessions = [s for s in fl.load(db)[2] if s["group"] in bl.GROUPS_USED]
    notices = rq.load_notices(db)
    for s in sessions:
        s["notices"] = notices.get(s["id"], [])
    test = [s for s in sessions if s["clinic_date"] > B["through"]]
    if not test:
        raise SystemExit(f"資料庫裡沒有 {B['through']} 以後的週間日診，沒有東西可以核對。")
    days = sorted({s["clinic_date"] for s in test})
    print(f"bundle 訓練到 {B['through']}；核對 {days[0]} 到 {days[-1]}（{len(days)} 天、{len(test)} 個診次）。")

    # 1. 從資料庫讀一個診次，要和 first_look.load 的一樣
    conn = ro(db)
    for s in test:
        got = load_session(conn, s["id"])
        bad = [k for k in ("obs", "first_seen", "last_seen", "section", "time_flag", "clinic_date", "group", "calls", "pace", "doc", "notices")
               if got[k] != s[k]]
        assert not bad, f"load_session 和 first_look.load 不一樣：診次 {s['id']} 的 {bad}"
    tick(f"1. load_session 和 first_look.load 一致（{len(test)} 個診次）")

    # 2、3. 逐分鐘重播：特徵走即時那條路，模型一天算一次
    rng, n_par, C, minute, actual, start, a0, gap, clock = random.Random(0), 0, [], [], [], [], [], [], []
    for d in days:
        ctx, F = day_context(sessions, d), []
        rate = lambda sec, doc: ctx["pace"].get((sec, doc), B["sec_rate"].get(sec, B["g"]))
        hist = lambda doc, date: ctx["hist"].get(doc, NOHIST)
        for s in (s for s in test if s["clinic_date"] == d):
            if not any(p[3] for p in bl.passes(s["obs"])):
                continue
            P = md.prep(s)
            pts, his, t0 = P["pts"], P["his"], P["t_first"]
            c0 = his[bisect_right(pts, t0) - 1]
            tot0 = s["obs"][bisect_right(P["ots"], t0) - 1]["tot"] or 0
            t_of = {n: pts[bisect_right(his, n - 1)] for n in range(c0 + 1, tot0 + 1)       # 使用者的定義同 advice.replay_day
                    if (n + s["id"]) % STEP_CHECK == 0 and bisect_right(his, n - 1) < len(his)}
            per = {n: [] for n in t_of}
            for i in range(max((math.ceil(md.minutes(t, t0)) for t in t_of.values()), default=0)):
                now = t0 + timedelta(minutes=i)
                ns = [n for n, t in t_of.items() if i < math.ceil(md.minutes(t, t0))]
                for n, (f, _) in live_features(B, ctx, s, now, ns).items():
                    per[n].append((i, md.minutes(t_of[n], now), f))
                    if rng.random() < 0.002:        # 抽樣核對：事後算的特徵、從資料庫切到 now 再算的特徵，都要一樣
                        x = bl.make_samples(s, B["m"], B["g"], rate, [(now, n)])[0][0]
                        want = md.features(s, P, x, hist, notices, B["sec_id"])
                        cut = live_features(B, ctx, load_session(conn, s["id"], now), now, [n])[n][0]
                        assert same(want, f) and same(want, cut), f"即時算的特徵和事後算的不一樣：診次 {s['id']}，{now}，{n} 號"
                        n_par += 1
            for n, rows in per.items():
                if rows:
                    start.append(len(minute))
                    a0.append(md.minutes(t_of[n], t0))
                    minute += [r[0] for r in rows]
                    actual += [r[1] for r in rows]
                    F += [r[2] for r in rows]
                    gap += [r[2][IK] for r in rows]
                    clock += [t0.hour * 60 + t0.minute + r[0] for r in rows]
        C.append(cols(B, F))
        tick(f"{d} 重播完成：累計 {len(a0)} 人、{len(minute)} 列")
    assert n_par >= PARITY, f"特徵只核對了 {n_par} 題，不到 {PARITY} 題"
    print(f"2. 即時算的特徵和事後算的完全相同（抽 {n_par} 題，含從資料庫重讀的那條路）。")

    C, a0 = np.concatenate(C), np.array(a0)
    R = {"minute": np.array(minute), "actual": np.array(actual), "start": np.array(start)}
    print(f"\n3. 重播出門規則（{len(a0)} 人，每 {STEP_CHECK} 個號碼取一個）：過號率／空等中位")
    body = []
    for mode in MODES:
        row = [mode]
        for T in ad.TRAVEL:
            late, wait, _ = ad.outcome(ad.at(C, kappa_of(B, mode, T)), T, R)
            ok = a0 >= T
            row.append(f"{100 * late[ok].mean():.1f}%／{np.median(wait[ok & ~late]):.0f} 分（{int(ok.sum())} 人）")
        body.append(row)
    fl.table(["模式"] + [f"路程 {T} 分" for T in ad.TRAVEL], body)

    # 4. 查詢和出門通知講的「預估幾點到幾點輪到」：前緣是這個模式、這個路程的「最快還要多久」（講到分鐘，無條件捨去），
    #    後緣是 P80 或 P90（時刻往後取到 5 分鐘）。題目同第 3 節（每人每分鐘一題，等得久的人題數多），只算還差 SHOW_GAP 號以上的
    k, act, clock = np.array(gap), R["actual"], np.array(clock)
    for name, at_leave in (("每一分鐘（查詢看到的）", False), ("出門通知發出去的那一刻", True)):
        body = []
        for mode in MODES:
            for q in (80, 90):
                row = [f"{mode}，後緣 P{q}"]
                for T in ad.TRAVEL:
                    L, m = ad.at(C, kappa_of(B, mode, T)), k >= SHOW_GAP
                    if at_leave:
                        first = ad.outcome(L, T, R)[2]
                        m = m & np.isin(np.arange(len(k)), first)
                    lo = np.floor(L[m])
                    hi = np.ceil((clock[m] + C[m, len(ad.SHRINK) + ad.QS.index(q)]) / 5) * 5 - clock[m]
                    row.append(f"{100 * (act[m] < lo).mean():.0f}／{100 * ((act[m] >= lo) & (act[m] <= hi)).mean():.0f}／{100 * (act[m] > hi).mean():.0f}%，{np.median(hi - lo):.0f} 分")
                body.append(row)
        print(f"\n4. 預估範圍，{name}：實際比範圍早／在範圍裡／比範圍晚，範圍寬度的中位")
        fl.table(["模式"] + [f"路程 {T} 分" for T in ad.TRAVEL], body)
    assert context_of(db, days[-1]) == day_context(sessions, days[-1]), "一個一個讀的醫師歷史和整個讀進來的不一樣"
    print(f"  上線時讀醫師歷史的方式（context_of）和整個讀進來的結果相同（{days[-1]}）。")
    print("  確認時（advice.py --frozen，11/17–11/26，每 3 個號碼取一個）：")
    print("  少等   8.8%／20、8.8%／24、9.1%／27、8.4%／37、8.7%／44、7.9%／51；不過號 4.6%／25、5.1%／30、4.3%／36、3.9%／47、4.3%／55、3.5%／65")

    # 即時問一題要多久
    s = max(test, key=lambda s: len(s["obs"]))
    ctx, P = day_context(sessions, s["clinic_date"]), md.prep(s)
    now = P["t_first"] + timedelta(minutes=30)
    n = P["his"][bisect_right(P["pts"], now) - 1] + 10       # 還差 10 號：走模型那條路
    t1, got = time.time(), [earliest(B, ctx, s, now, n, "少等", 30) for _ in range(200)]
    print(f"\n即時問一題：{1000 * (time.time() - t1) / 200:.0f} 毫秒（{len(s['obs'])} 筆紀錄的診次，結果 {got[0]}）")
    print(f"總時間 {(time.time() - T0) / 60:.0f} 分鐘")


def context(db, today):
    import resource
    t0 = time.time()
    ctx = context_of(db, today)
    mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1e6 if sys.platform == "darwin" else 1e3)
    print(f"{today} 的醫師歷史：{len(ctx['pace'])} 位有速度、{len(ctx['hist'])} 位有習慣指標；{time.time() - t0:.0f} 秒，記憶體最高 {mb:.0f} MB")


# ---------- 自我檢查 ----------

def selftest():
    import numpy as np
    # 凍結的設定：跟 DESIGN.md §8 的常數表一樣
    fz = frozen_settings()
    assert fz["gap"] == {"少等": [15, 15, 19, 29, 35, 39], "不過號": [17, 24, 22, 32, 44, 47]}
    assert [ad.label(k) for k in fz["kappa"]["少等"]] == ["P3.5", "P5", "P6.25", "P7.5", "P8.75", "P8.75"]
    assert [ad.label(k) for k in fz["kappa"]["不過號"]] == ["P2×0.88", "P2.75", "P2.75", "P3.5", "P4.25", "P4.25"]
    assert kappa_of(fz, "少等", 30) == 4.5 and kappa_of(fz, "少等", 20) == (4.25 * 2 + 4.5) / 3      # 內插
    assert kappa_of(fz, "少等", 2) == 3.5 and kappa_of(fz, "少等", 90) == 4.75 and gap_of(fz, "不過號", 120) == 47   # 超出範圍用最外面那一格
    assert bl.bucket_of(51) == bl.BUCKETS[-1][2] and ad.BK[-1] == bl.BUCKETS[-1][2]      # 超過 50 號一定歸最遠那一組

    # 即時問：一個每 3 分鐘叫一號的診次
    t0 = datetime(2026, 11, 2, 8, 30)
    obs = [{"ts": t0 + timedelta(minutes=3 * i), "cur": i + 1, "tot": 30, "wait": 5, "doctor": "甲", "mdelay": None} for i in range(25)]
    s = {"id": 3, "obs": obs, "section": "X", "time_flag": "A", "clinic_date": "2026-11-02", "pace": 3.0,
         "first_seen": t0 - timedelta(minutes=30), "notices": []}
    B = {"m": [1.0] * bl.NBINS, "g": 3.3, "sec_rate": {}, "sec_id": {"X": 0}}
    ctx = {"pace": {("X", "甲"): 3.0}, "hist": {}}
    now = t0 + timedelta(minutes=31)                 # 那時候燈號在 11 號
    got = live_features(B, ctx, s, now, [5, 11, 12, 20, 31])
    assert sorted(got) == [12, 20] and got[20][1] == 9 and len(got[20][0]) == len(md.NAMES)      # 過了的、超過最末號的不回
    assert live_features(B, ctx, s, t0 - timedelta(minutes=5), [20]) == {}                        # 還沒叫號
    # 只用 now 以前的紀錄：把之後的紀錄拿掉、或換成別的，結果一樣
    past = dict(s, obs=[o for o in obs if o["ts"] <= now])
    other = dict(s, obs=past["obs"] + [dict(obs[-1], ts=now + timedelta(minutes=1), cur=29)])
    assert same(got[20][0], live_features(B, ctx, past, now, [20])[20][0]) and same(got[20][0], live_features(B, ctx, other, now, [20])[20][0])
    # 和事後算的一樣（事後 = 用整個診次出題）
    rate, hist = (lambda *_: 3.0), (lambda doc, date: NOHIST)
    x = bl.make_samples(s, B["m"], B["g"], rate, [(now, 20)])[0][0]
    assert same(md.features(s, md.prep(s), x, hist, {}, B["sec_id"]), got[20][0])
    # 醫師歷史只看當天以前
    mk = lambda d, pace: {"group": bl.GROUPS_USED[0], "clinic_date": d, "pace": pace, "doc": ("X", "甲"), "calls": [], "obs": obs}
    assert day_context([mk("2026-11-01", 2.0), mk("2026-11-02", 9.0), mk("2026-11-03", 9.0)], "2026-11-02")["pace"] == {("X", "甲"): 2.0}

    # 模型那一段：假的模型（每個分位數回固定的 log 分鐘），確認旋鈕、超過 50 號的退路、存檔再讀回來
    class Fixed:
        def __init__(self, v):
            self.v = v

        def predict(self, F):
            return np.full(len(F), math.log(self.v))

    B.update(models={q: Fixed(float(q)) for q in ad.QS}, mult=np.full((len(ad.BK), len(ad.QS) + 1), 2.0), **fz)
    F = np.zeros((2, len(md.NAMES)))
    F[:, IK], F[:, IB] = (10, 60), (40.0, 100.0)
    C = cols(B, F)
    assert abs(ad.at(C, 3.5)[0] - 3.5) < 1e-6 and abs(ad.at(C, 3.5)[1] - 200.0) < 1e-4       # 近的用模型（P2、P5 各半），遠的 = 基準線 × 倍數
    print("selftest OK")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", nargs="?", choices=("train", "check", "context"))
    ap.add_argument("db", nargs="?")
    ap.add_argument("arg", nargs="?", help="train／check：bundle 檔；context：日期 YYYY-MM-DD")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    if not (a.cmd and a.db and a.arg):
        ap.error("用法見檔案開頭，或用 --selftest")
    {"train": train, "check": check, "context": context}[a.cmd](a.db, a.arg)


if __name__ == "__main__":
    main()
