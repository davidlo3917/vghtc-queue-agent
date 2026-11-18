#!/usr/bin/env python3
"""梯度提升模型：用調過的超參數，看能比基準線準多少。

需要 numpy 和 scikit-learn 1.7 以上（只有這支腳本需要；收集器和其他分析腳本仍然只用標準函式庫）。
題目、測試期跟 baseline.py 完全一樣：週間日診、開診後的題目。

    python3 analysis/model.py vghtc_calllight_<日期>.db              # 54 組超參數
    python3 analysis/model.py vghtc_calllight_<日期>.db --trials 6   # 快速試跑
    python3 analysis/model.py --selftest

流程
1. 依日期切三段。測試期 = baseline.py 的測試期（最後 7 天），整個調校過程都不碰。
   測試期之前的日子，最後 VAL_DAYS 天是驗證期，其餘是訓練期。
   不能把題目隨機打散來切：同一個診次會出幾十題，打散會讓同一個診次同時出現在訓練和測試，分數虛高。
2. 搜尋超參數，用「逐次減半」加「提早停止」：
   - 隨機抽 --trials 組設定。第一輪每組只用少量訓練資料，用驗證期的平均絕對誤差評分，留下最好的三分之一；
     下一輪資料量乘以三再比，重複到最後一輪用全部訓練資料（RUNG_ROWS、ETA）。
     這樣差的設定很早就被淘汰，大部分時間花在有希望的設定上。
   - 提早停止：每加一棵樹就看一次驗證期的損失，連續 PATIENCE 棵沒進步就停，並記下最好的那個迭代次數。
     用 scikit-learn 內建的機制，它每次只累加新那棵樹的結果，不會從頭重算。
   - 前幾輪只用 VAL_ROWS_EARLY 題驗證資料評分（訓練資料才幾千題，沒必要用十幾萬題去評），最後一輪用全部。
   - 第 0 組固定是沒調過的預設值；它就算中途被淘汰，最後也會用全部訓練資料再評一次，用來看調校本身有多少幫助。
   - 代價：資料少的時候表現好的設定，資料多的時候不一定最好，所以有可能淘汰掉最後會贏的設定。
3. 用最好的設定，以「訓練期＋驗證期」重訓，到測試期評一次。換 SEEDS 個隨機種子各做一次，看結果穩不穩。
4. 區間：同樣的設定另外訓練 P10 和 P80。分位數模型的涵蓋率通常會偏，所以用驗證期算一個修正倍數。

特徵（全部只用發問當下以前的資訊；醫師的歷史只用當天以前的診次）
- 基準線知道的：還差幾號、進度修正後的號數、醫師歷史速度、基準線的預測值。
- 時間與位置：鐘點、開診多久、目前號、最末號、剩餘號數、進度、星期、午別。
- 即時狀態：離上次叫號多久、最近三次叫號的間隔與跳號數、最近 10／20／30／60 分鐘前進幾號、
  今天到目前為止的停滯次數與最長間隔、今天平均一次跳幾號、待看人數與它的變化、最末號的變化、過號看診號。
- 這位醫師過去的習慣：平均一次跳幾號、叫號間隔的平均與第 80 百分位、停滯比例、大跳號比例、
  通常的最末號、通常看多久、通常幾點結束。
- 公告關鍵字（延誤、會議手術、請假代診、截止額滿、中午不休息）與科別。

防洩漏：每次執行會抽 LEAK_CHECKS 題，把那一題發問時間之後的紀錄全部換掉再重算特徵，必須完全一樣。
"""
import argparse
import math
import random
import sqlite3
import sys
import time
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timedelta

import baseline as bl
import first_look as fl

VAL_DAYS = 4                      # 測試期之前，最後幾個有門診的日子當驗證期
RUNG_ROWS = (9_000, 27_000, 81_000, None)   # 逐次減半每一輪用幾題訓練；None = 全部訓練期
ETA = 3                           # 每一輪留下 1/ETA 的設定
PATIENCE = 30                     # 提早停止：驗證期損失連續幾棵樹沒進步就停
MAX_ITER = 1000                   # 最多幾棵樹
VAL_ROWS_EARLY = 30_000           # 最後一輪以外，每輪用幾題驗證資料評分
SEEDS = (0, 1, 2)
LEAK_CHECKS = 300
DEFAULT = {"learning_rate": 0.08, "max_leaf_nodes": 63, "min_samples_leaf": 200, "l2_regularization": 0.0,
           "max_features": 1.0, "log_target": False}
SPACE = {                          # 隨機搜尋的範圍
    "learning_rate": lambda r: round(math.exp(r.uniform(math.log(0.02), math.log(0.2))), 4),
    "max_leaf_nodes": lambda r: r.choice((15, 31, 63, 127, 255)),
    "min_samples_leaf": lambda r: r.choice((20, 50, 100, 200, 500, 1000)),
    "l2_regularization": lambda r: r.choice((0.0, 0.1, 1.0, 10.0)),
    "max_features": lambda r: r.choice((0.5, 0.7, 1.0)),
    "log_target": lambda r: r.choice((False, True)),      # 預測 log(等待時間) 再轉回來；等待時間右偏，有時比較好
}
KEYWORDS = (("延", "晚", "遲"), ("會議", "開刀", "手術", "查房", "急診", "會診"), ("請假", "代診", "停診"),
            ("截止", "額滿", "限"), ("不休息", "中午"))
HIST = ("hist_n", "hist_pace", "hist_perstep", "hist_gap", "hist_gap80", "hist_stall", "hist_bigjump",
        "hist_tot", "hist_dur", "hist_end")
NAMES = (
    # 基準線知道的
    "k", "S", "d", "base_pred", "S_over_k",
    # 時間與位置
    "tod", "since_open", "elapsed", "pm", "dow", "cur", "tot", "left", "prog", "k_over_left", "first_late",
    "seen_before_open", "second_delay",
    # 即時狀態
    "since", "gap0", "gap1", "gap2", "step0", "step1", "step2", "adv10", "adv20", "adv30", "adv60", "calls30",
    "adv", "today_ratio", "stalls_sofar", "maxgap_sofar", "meangap_sofar", "perstep_sofar",
    "wait", "wait_over_k", "dwait10", "dwait30", "maxwait_sofar", "dtot10", "dtot30", "mdelay_gap", "obs_changes30",
    # 醫師過去的習慣
    *HIST, "exp_calls", "exp_gap_time",
    # 公告與科別
    "kw_delay", "kw_busy", "kw_leave", "kw_cutoff", "kw_noon", "notice_len", "sec",
)
NAN = float("nan")


def minutes(a, b):
    return (a - b).total_seconds() / 60


# ---------- 特徵 ----------

def session_summary(s):
    """一個診次事後的習慣指標，順序同 HIST[1:]。叫號太少回 None。"""
    c = s["calls"]
    if len(c) < 5:
        return None
    gaps = sorted(minutes(b[0], a[0]) for a, b in zip(c, c[1:]))
    steps = [b[1] - a[1] for a, b in zip(c, c[1:])]
    return (s["pace"] if s["pace"] is not None else NAN, sum(steps) / len(steps), sum(gaps) / len(gaps), fl.pct(gaps, 80),
            sum(g >= 20 for g in gaps) / len(gaps), sum(x >= 5 for x in steps) / len(steps),
            max(o["tot"] or 0 for o in s["obs"]), minutes(c[-1][0], c[0][0]), fl.tod(c[-1][0]))


def make_history(sessions):
    """回傳 hist(醫師鍵, 日期)：那位醫師在該日期「以前」所有診次的習慣平均，順序同 HIST。"""
    by_doc = defaultdict(list)
    for s in sessions:
        sm = session_summary(s)
        if sm:
            by_doc[s["doc"]].append((s["clinic_date"], sm))
    cache = {}

    def hist(doc, date):
        if (doc, date) not in cache:
            rows = [sm for d, sm in by_doc.get(doc, ()) if d < date]
            means = []
            for col in zip(*rows):
                ok = [v for v in col if v == v]
                means.append(sum(ok) / len(ok) if ok else NAN)
            cache[(doc, date)] = [float(len(rows))] + (means if rows else [NAN] * (len(HIST) - 1))
        return cache[(doc, date)]
    return hist


def prep(s):
    """一個診次裡重複用到的時間軸。"""
    ps = bl.passes(s["obs"])
    real = [p for p in ps if p[3]]
    pts = [p[0] for p in ps]
    cummax, mx = [], 0
    for o in s["obs"]:
        mx = max(mx, o["wait"] or 0)
        cummax.append(mx)
    return {"pts": pts, "his": [p[1] for p in ps], "gaps": [minutes(b, a) for a, b in zip(pts, pts[1:])],
            "ots": [o["ts"] for o in s["obs"]], "cummax": cummax, "t_first": real[0][0],
            "second": real[1][0] if len(real) > 1 else None}


def features(s, P, x, hist, notices, sec_id):
    """一題的特徵，順序同 NAMES。只能用 x["t"] 以前的東西。"""
    t, k = x["t"], x["k"]
    pts, his, ots, obs = P["pts"], P["his"], P["ots"], s["obs"]
    ip = bisect_right(pts, t) - 1
    io = bisect_right(ots, t) - 1
    o = obs[io]
    cur, tot, wait = his[ip], o["tot"], o["wait"]
    op = fl.OPENS[s["time_flag"]]
    f = {"k": k, "S": x["S"], "d": x["d"], "base_pred": bl.predict("醫師＋進度", x), "S_over_k": x["S"] / k,
         "tod": fl.tod(t), "since_open": fl.tod(t) - op, "elapsed": x["elapsed"], "pm": s["time_flag"] == "P",
         "dow": datetime.fromisoformat(s["clinic_date"]).weekday(), "cur": cur, "tot": tot, "left": tot - cur,
         "prog": cur / tot, "k_over_left": k / (tot - cur), "first_late": fl.tod(P["t_first"]) - op,
         "seen_before_open": op - fl.tod(s["first_seen"]),
         "second_delay": minutes(P["second"], P["t_first"]) if P["second"] and P["second"] <= t else NAN,
         "since": minutes(t, pts[ip]), "adv": x["adv"],
         "today_ratio": x["today_norm"] / x["d"] if x["today_norm"] else NAN}
    for j in range(3):                               # 最近三次叫號：隔多久、跳幾號
        ok = ip - j - 1 >= 0
        f[f"gap{j}"] = minutes(pts[ip - j], pts[ip - j - 1]) if ok else NAN
        f[f"step{j}"] = his[ip - j] - his[ip - j - 1] if ok else NAN
    for w in (10, 20, 30, 60):                       # 最近 w 分鐘前進幾號；開診還不到 w 分鐘就空著
        i = bisect_right(pts, t - timedelta(minutes=w)) - 1
        f[f"adv{w}"] = cur - his[i] if i >= 0 else NAN
    f["calls30"] = ip - (bisect_right(pts, t - timedelta(minutes=30)) - 1)
    g = P["gaps"][:ip]                               # 已經結束的叫號間隔
    f["stalls_sofar"] = sum(v >= fl.STALL_MIN for v in g)
    f["maxgap_sofar"] = max(g) if g else NAN
    f["meangap_sofar"] = sum(g) / len(g) if g else NAN
    f["perstep_sofar"] = (cur - his[0]) / ip if ip > 0 else NAN
    f["wait"] = wait if wait is not None else NAN
    f["wait_over_k"] = wait / k if wait is not None else NAN
    for w in (10, 30):
        i = bisect_right(ots, t - timedelta(minutes=w)) - 1
        f[f"dwait{w}"] = (wait or 0) - (obs[i]["wait"] or 0) if i >= 0 else NAN
        f[f"dtot{w}"] = tot - (obs[i]["tot"] or 0) if i >= 0 else NAN
    f["maxwait_sofar"] = P["cummax"][io]
    f["mdelay_gap"] = cur - o["mdelay"] if o["mdelay"] is not None else NAN
    f["obs_changes30"] = io - (bisect_right(ots, t - timedelta(minutes=30)) - 1)
    h = hist((s["section"], o["doctor"]), s["clinic_date"])
    f.update(zip(HIST, h))
    f["exp_calls"] = k / f["hist_perstep"] if f["hist_perstep"] == f["hist_perstep"] and f["hist_perstep"] else NAN
    f["exp_gap_time"] = f["exp_calls"] * f["hist_gap"]
    text = ""
    for ts, txt in notices.get(s.get("id"), ()):
        if ts <= t:
            text = txt
    for name, words in zip(("kw_delay", "kw_busy", "kw_leave", "kw_cutoff", "kw_noon"), KEYWORDS):
        f[name] = any(w in text for w in words)
    f["notice_len"] = len(text)
    f["sec"] = sec_id.get(s["section"], NAN)
    return [float(f[n]) for n in NAMES]


def leak_check(r, by_id, hist, notices, sec_id, n=LEAK_CHECKS):
    """把發問時間之後的紀錄全部換成一筆假的，重新出題、重算特徵，結果必須一模一樣。"""
    rng = random.Random(0)
    post = [x for x in r["test"] + r["cal"] if x["bucket"] != "開診前"]
    for x in rng.sample(post, min(n, len(post))):
        s = by_id[x["sid"]]
        want = features(s, prep(s), x, hist, notices, sec_id)
        past = [o for o in s["obs"] if o["ts"] <= x["t"]]
        fake = dict(past[-1], ts=x["t"] + timedelta(hours=9), cur=10 ** 6)      # 未來只剩一筆：很久以後跳到一個超大的號碼
        s2 = dict(s, obs=past + [fake])
        xs, _ = bl.make_samples(s2, r["m"], r["g"], lambda *_: x["d"])
        x2 = next(q for q in xs if q["t"] == x["t"] and q["k"] == x["k"] and q["bucket"] != "開診前")
        got = features(s2, prep(s2), x2, hist, notices, sec_id)
        same = all(a == b or (a != a and b != b) for a, b in zip(want, got))
        if not same:
            bad = [n_ for n_, a, b in zip(NAMES, want, got) if not (a == b or (a != a and b != b))]
            raise SystemExit(f"特徵用到了未來的資訊：{bad}（診次 {x['sid']}，{x['t']}）")
    return min(n, len(post))


# ---------- 模型 ----------

def make_model(params, quantile, seed, max_iter, cat, **extra):
    from sklearn.ensemble import HistGradientBoostingRegressor
    kw = {k: v for k, v in params.items() if k != "log_target"}
    return HistGradientBoostingRegressor(loss="quantile", quantile=quantile, max_iter=max_iter, random_state=seed,
                                         categorical_features=cat, **{"early_stopping": False, **kw, **extra})


def fit_predict(params, quantile, seed, max_iter, cat, Xa, ya, Xt):
    """訓練固定的迭代次數並預測。回傳 (預測, 模型)。"""
    import numpy as np
    log = params["log_target"]
    m = make_model(params, quantile, seed, max_iter, cat).fit(Xa, np.log(ya) if log else ya)
    return (np.exp(m.predict(Xt)) if log else m.predict(Xt)), m


def fit_early(params, seed, cat, Xa, ya, Xv, yv):
    """P50 模型，用驗證資料提早停止。回傳 (驗證損失最低的迭代次數, 那時候的 metrics)。"""
    import numpy as np
    log = params["log_target"]
    f = np.log if log else (lambda v: v)
    m = make_model(params, 0.5, seed, MAX_ITER, cat, early_stopping=True, scoring="loss", n_iter_no_change=PATIENCE, tol=0.0)
    m.fit(Xa, f(ya), X_val=Xv, y_val=f(yv))
    best_it = max(1, int(np.argmax(m.validation_score_)))        # 第 0 格是還沒有任何樹的時候
    for i, p in enumerate(m.staged_predict(Xv), 1):              # 取回剛好第 best_it 棵樹時的預測
        if i == best_it:
            break
    return best_it, metrics(yv, np.exp(p) if log else p)


def schedule(trials, n_train):
    """逐次減半的賽程：[(這一輪幾組, 每組用幾題)]。"""
    out, n = [], trials
    for rows in RUNG_ROWS:
        out.append((n, min(rows or n_train, n_train)))
        n = max(1, math.ceil(n / ETA))
    return out


def metrics(y, p):
    """(平均絕對誤差, 絕對誤差中位, ±10 分內比例)"""
    import numpy as np
    e = np.abs(p - y)
    return float(e.mean()), float(np.median(e)), float(np.mean(e <= 10))


def run(path, trials):
    import numpy as np
    t0 = time.time()
    r = bl.run(path)
    by_id = {s["id"]: s for s in r["sessions"]}
    hist = make_history(r["sessions"])
    db = sqlite3.connect(path)
    notices = defaultdict(list)
    for sid, ts, txt in db.execute("SELECT session_id, ts, notice FROM notice_changes ORDER BY session_id, ts"):
        notices[sid].append((datetime.fromisoformat(ts), txt or ""))
    sec_id = {c: i for i, c in enumerate(sorted({s["section"] for s in r["sessions"]}))}
    n_checked = leak_check(r, by_id, hist, notices, sec_id)

    preps = {}

    def matrix(xs):
        rows = []
        for x in xs:
            s = by_id[x["sid"]]
            if x["sid"] not in preps:
                preps[x["sid"]] = prep(s)
            rows.append(features(s, preps[x["sid"]], x, hist, notices, sec_id))
        return np.array(rows, dtype=float)

    post = lambda xs: [x for x in xs if x["bucket"] != "開診前"]
    cal, test = post(r["cal"]), post(r["test"])
    date_of = lambda x: by_id[x["sid"]]["clinic_date"]
    cal_days = sorted({date_of(x) for x in cal})
    val_days = set(cal_days[-VAL_DAYS:])
    is_val = np.array([date_of(x) in val_days for x in cal])
    X_cal, X_te = matrix(cal), matrix(test)
    y_cal, y_te = np.array([x["actual"] for x in cal]), np.array([x["actual"] for x in test])
    X_tr, y_tr, X_va, y_va = X_cal[~is_val], y_cal[~is_val], X_cal[is_val], y_cal[is_val]
    cat = [NAMES.index("sec")]
    print(f"特徵 {len(NAMES)} 個。洩漏檢查：抽 {n_checked} 題，把未來的紀錄換掉後特徵完全相同。（準備資料 {time.time() - t0:.0f} 秒）")
    print(f"訓練期 {cal_days[0]} 到 {cal_days[-VAL_DAYS - 1]}（{len(cal_days) - VAL_DAYS} 天、{len(y_tr)} 題）；"
          f"驗證期 {min(val_days)} 到 {max(val_days)}（{VAL_DAYS} 天、{len(y_va)} 題）；"
          f"測試期 {r['split']} 起（{len(y_te)} 題），調校過程不碰。")

    # 基準線在驗證期和測試期的分數（同一個尺）
    def baseline_pred(xs, fit_on):
        raw = np.array([bl.predict("醫師＋進度", x) for x in xs])
        mult = {q: bl.ratio_mult(fit_on, [bl.predict("醫師＋進度", x) for x in fit_on], q) for q in (10, 50, 80)}
        return {q: raw * np.array([mult[q][x["bucket"]] for x in xs]) for q in mult}

    train_xs = [x for x, v in zip(cal, is_val) if not v]
    val_xs = [x for x, v in zip(cal, is_val) if v]
    base_va = baseline_pred(val_xs, train_xs)[50]
    base_te = baseline_pred(test, cal)

    # ---- 逐次減半 + 提早停止
    plan = schedule(trials, len(y_tr))
    fl.section("1. 搜尋超參數（逐次減半＋提早停止）：用驗證期的平均絕對誤差評分，越小越好")
    rng = random.Random(0)
    order = np.random.default_rng(0).permutation(len(y_tr))       # 固定的順序，每一輪取前面幾題，所以小樣本包含在大樣本裡
    params_of = {0: dict(DEFAULT)}
    for i in range(1, trials):
        params_of[i] = {k: draw(rng) for k, draw in SPACE.items()}
    alive, record, t_search = list(params_of), {}, time.time()    # record[組別] = (撐到第幾輪, 迭代次數, metrics)
    early = np.random.default_rng(1).permutation(len(y_va))[:VAL_ROWS_EARLY]
    for rung, (n, rows) in enumerate(plan, 1):
        alive, t1 = alive[:n], time.time()
        Xv, yv = (X_va, y_va) if rung == len(plan) else (X_va[early], y_va[early])
        for i in alive:
            it, score = fit_early(params_of[i], 0, cat, X_tr[order[:rows]], y_tr[order[:rows]], Xv, yv)
            record[i] = (rung, it, score)
        alive.sort(key=lambda i: record[i][2][0])
        sc = [record[i][2][0] for i in alive]
        print(f"  第 {rung} 輪：{len(alive)} 組 × {rows} 題訓練、{len(yv)} 題評分，分數 {sc[0]:.2f} 到 {sc[-1]:.2f}，{time.time() - t1:.0f} 秒")
    best_i = alive[0]
    _, best_it, best_score = record[best_i]
    best = params_of[best_i]
    if record[0][0] == len(plan):                    # 預設那一組有沒有撐到最後一輪
        default_it, default_score = record[0][1], record[0][2]
    else:
        default_it, default_score = fit_early(DEFAULT, 0, cat, X_tr, y_tr, X_va, y_va)
    print(f"  搜尋共 {time.time() - t_search:.0f} 秒。")
    b = metrics(y_va, base_va)
    line = lambda label, rung, it, sc, params: [label, rung, it, f"{sc[0]:.2f}", f"{sc[1]:.2f}", fl.pc(sc[2])] + [params[k] for k in SPACE]
    body = [["基準線", "", "", f"{b[0]:.2f}", f"{b[1]:.2f}", fl.pc(b[2])] + [""] * len(SPACE)]
    body.append(line("預設（全部訓練資料）", "", default_it, default_score, DEFAULT))
    for i in sorted((i for i in record if record[i][0] >= len(plan) - 1), key=lambda i: (-record[i][0], record[i][2][0])):
        body.append(line(f"第 {i} 組", record[i][0], record[i][1], record[i][2], params_of[i]))
    print()
    fl.table(["", "撐到第幾輪", "迭代次數", "平均絕對誤差", "絕對誤差中位", "±10 分內"] + list(SPACE), body)
    print(f"  上表是撐到最後兩輪的設定（不同輪的資料量不同，分數只能跟同一輪的比）。")
    print(f"  選第 {best_i} 組。驗證期：基準線 {b[0]:.2f} → 預設 {default_score[0]:.2f} → 調校後 {best_score[0]:.2f}。")

    # ---- 測試期：只評一次
    fl.section("2. 測試期（只在這裡用一次）")
    preds, models = [], []
    for seed in SEEDS:
        p, m = fit_predict(best, 0.5, seed, best_it, cat, X_cal, y_cal, X_te)
        preds.append(p)
        models.append(m)
    seed_scores = [metrics(y_te, p) for p in preds]
    p50 = preds[0]
    p_default, _ = fit_predict(DEFAULT, 0.5, 0, default_it, cat, X_cal, y_cal, X_te)
    rows = [("基準線", base_te[50]), ("模型，預設超參數", p_default), ("模型，調校後", p50)]
    bk = np.array([x["bucket"] for x in test])
    names = [x[2] for x in bl.BUCKETS]
    head = ["", "平均絕對誤差", "絕對誤差中位", "±10 分內"]
    fl.table(head, [[n, *(f"{v:.2f}" for v in metrics(y_te, p)[:2]), fl.pc(metrics(y_te, p)[2])] for n, p in rows])
    bm, mm = metrics(y_te, base_te[50]), metrics(y_te, p50)
    print(f"  調校後比基準線：平均絕對誤差 {100 * (mm[0] / bm[0] - 1):+.1f}%、絕對誤差中位 {100 * (mm[1] / bm[1] - 1):+.1f}%、"
          f"±10 分內 {100 * (mm[2] - bm[2]):+.1f} 個百分點")
    print("  換隨機種子重訓（平均絕對誤差／絕對誤差中位／±10 分內）：" + "　".join(
        f"種子 {s_}: {a:.2f}／{m_:.2f}／{fl.pc(w)}" for s_, (a, m_, w) in zip(SEEDS, seed_scores)))

    print("\n  依還差幾號（絕對誤差中位，括號是 ±10 分內）")
    cell = lambda p, mask: f"{metrics(y_te[mask], p[mask])[1]:.1f} ({fl.pc(metrics(y_te[mask], p[mask])[2])})"
    fl.table(["還差幾號", "題數", "實際等待中位"] + [n for n, _ in rows],
             [[n, int((bk == n).sum()), f"{np.median(y_te[bk == n]):.0f}"] + [cell(p, bk == n) for _, p in rows] for n in names])
    dates = np.array([date_of(x) for x in test])
    print("\n  逐日（平均絕對誤差：基準線 → 調校後）：" + "　".join(
        f"{d[5:]}: {metrics(y_te[dates == d], base_te[50][dates == d])[0]:.1f} → {metrics(y_te[dates == d], p50[dates == d])[0]:.1f}"
        for d in sorted(set(dates))))

    # ---- 區間
    fl.section("3. 區間：P10 和 P80")
    print("  修正倍數 = 驗證期「實際 ÷ 預測」的對應分位數（用只看過訓練期的模型算），乘到重訓後模型的預測上。")
    body, band = [], {}
    for q in (10, 80):
        pv, _ = fit_predict(best, q / 100, 0, best_it, cat, X_tr, y_tr, X_va)
        fix = float(np.quantile(y_va / pv, q / 100))
        pt, _ = fit_predict(best, q / 100, 0, best_it, cat, X_cal, y_cal, X_te)
        band[q] = pt * fix
        body.append([f"P{q}", f"{fix:.3f}", fl.pc(float(np.mean(y_te <= pt))), fl.pc(float(np.mean(y_te <= band[q]))),
                     fl.pc(float(np.mean(y_te <= base_te[q])))])
    fl.table(["分位數", "修正倍數", "模型涵蓋率（修正前）", "模型涵蓋率（修正後）", "基準線涵蓋率"], body)
    pin = lambda p: float(np.where(y_te > p, 0.8 * (y_te - p), 0.2 * (p - y_te)).mean())
    print(f"  P80 的分位數損失（越小越好）：基準線 {pin(base_te[80]):.2f}、模型 {pin(band[80]):.2f}")
    print("\n  P10 到 P80 的範圍寬度中位（分鐘），括號是實際落在範圍內的比例")
    wide = lambda lo, hi, mask: f"{np.median(hi[mask] - lo[mask]):.0f} ({fl.pc(float(np.mean((y_te[mask] >= lo[mask]) & (y_te[mask] <= hi[mask]))))})"
    fl.table(["還差幾號", "基準線", "模型"], [[n, wide(base_te[10], base_te[80], bk == n), wide(band[10], band[80], bk == n)] for n in names]
             + [["全部", wide(base_te[10], base_te[80], bk == bk), wide(band[10], band[80], bk == bk)]])

    # ---- 哪些特徵有用
    fl.section("4. 哪些特徵有用：把那一欄打亂之後，測試期的平均絕對誤差變差多少（分鐘）")
    pick = np.random.default_rng(1).permutation(len(y_te))[:30_000]
    Xs, ys = X_te[pick], y_te[pick]
    predict = (lambda X: np.exp(models[0].predict(X))) if best["log_target"] else models[0].predict
    ref = np.abs(predict(Xs) - ys).mean()
    imp = []
    for j, name in enumerate(NAMES):
        Xp = Xs.copy()
        Xp[:, j] = np.random.default_rng(2).permutation(Xp[:, j])
        imp.append((np.abs(predict(Xp) - ys).mean() - ref, name))
    imp.sort(reverse=True)
    fl.table(["特徵", "變差(分)"], [[n, f"{v:+.2f}"] for v, n in imp[:15]])
    print(f"  其餘 {len(NAMES) - 15} 個特徵各自的影響都不到 {imp[15][0]:.2f} 分鐘。")
    print(f"\n總時間 {(time.time() - t0) / 60:.0f} 分鐘")


# ---------- 自我檢查 ----------

def selftest():
    assert len(NAMES) == len(set(NAMES))
    t = datetime(2026, 11, 3, 8, 30)
    ob = lambda minute, cur, wait: {"ts": t + timedelta(minutes=minute), "cur": cur, "tot": 40, "doctor": "甲", "wait": wait, "mdelay": None}
    # 08:00 出現；08:30 起每 5 分鐘前進 2 號（1, 3, 5, …），待看人數每次加 1
    obs = [ob(-30, 0, 0)] + [ob(5 * i, 1 + 2 * i, i) for i in range(15)]
    s = {"id": 1, "obs": obs, "section": "X", "time_flag": "A", "clinic_date": "2026-11-03", "first_seen": t - timedelta(minutes=30),
         "pace": 2.5, "calls": [(o["ts"], o["cur"]) for o in obs[1:]], "doc": ("X", "甲")}
    xs, _ = bl.make_samples(s, [1.0] * bl.NBINS, 3.0, lambda *_: 2.5)
    x = next(q for q in xs if q["elapsed"] == 30 and q["k"] == 5)          # 09:00 發問，此時燈號 13，問第 18 號
    hist = make_history([dict(s, clinic_date="2026-11-02")])               # 前一天有一個一模一樣的診次
    f = dict(zip(NAMES, features(s, prep(s), x, hist, {1: [(t, "醫師開會延後看診")]}, {"X": 0})))
    assert (f["cur"], f["tot"], f["left"], f["k"]) == (13, 40, 27, 5) and f["since"] == 0
    assert (f["gap0"], f["step0"], f["adv10"], f["adv30"], f["calls30"]) == (5, 2, 4, 12, 6)
    assert math.isnan(f["adv60"]) and f["stalls_sofar"] == 0 and f["perstep_sofar"] == 2
    assert (f["wait"], f["dwait10"], f["maxwait_sofar"]) == (6, 2, 6)
    assert (f["hist_n"], f["hist_perstep"], f["hist_gap"]) == (1, 2, 5) and f["exp_calls"] == 2.5
    assert (f["kw_delay"], f["kw_busy"], f["kw_leave"]) == (1, 0, 0) and f["since_open"] == 30
    assert math.isnan(dict(zip(NAMES, features(s, prep(s), x, make_history([s]), {}, {})))["hist_pace"])   # 同一天的診次不算歷史
    # 逐次減半的賽程：每輪組數除以三、資料乘以三，最後一輪用全部
    assert schedule(54, 247_174) == [(54, 9_000), (18, 27_000), (6, 81_000), (2, 247_174)]
    assert schedule(2, 5_000) == [(2, 5_000), (1, 5_000), (1, 5_000), (1, 5_000)]
    # 提早停止：y 只跟第一欄有關的簡單資料，應該很快收斂、不會跑到上限，而且誤差很小
    import numpy as np
    g = np.random.default_rng(0)
    X = g.normal(size=(3000, 3))
    y = 50 + 10 * X[:, 0] + g.normal(scale=0.5, size=3000)
    it, score = fit_early(dict(DEFAULT, min_samples_leaf=20), 0, None, X[:2000], y[:2000], X[2000:], y[2000:])
    assert 1 <= it < MAX_ITER and score[0] < 2, (it, score)
    # 洩漏：把 09:00 之後的紀錄換掉，特徵不變
    past = [o for o in obs if o["ts"] <= x["t"]]
    s2 = dict(s, obs=past + [dict(past[-1], ts=x["t"] + timedelta(hours=9), cur=10 ** 6)])
    x2 = next(q for q in bl.make_samples(s2, [1.0] * bl.NBINS, 3.0, lambda *_: 2.5)[0] if q["t"] == x["t"] and q["k"] == 5)
    assert features(s2, prep(s2), x2, hist, {}, {"X": 0}) == features(s, prep(s), x, hist, {}, {"X": 0})
    print("selftest OK")


def main():
    ap = argparse.ArgumentParser(description="梯度提升模型：調超參數後跟基準線比")
    ap.add_argument("db", nargs="?", help="收集器的 SQLite 檔")
    ap.add_argument("--trials", type=int, default=54, help="起跑幾組超參數（預設 54：54 → 18 → 6 → 2）")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    sys.stdout.reconfigure(line_buffering=True)      # 輸出導到檔案時也一行一行寫，才看得到進度
    if a.selftest:
        return selftest()
    if not a.db:
        ap.error("請給資料庫路徑")
    run(a.db, a.trials)


if __name__ == "__main__":
    main()
