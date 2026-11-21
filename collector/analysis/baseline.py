#!/usr/bin/env python3
"""基準線預測：在某個時間點，號碼 N 還要幾分鐘燈號才會走到？

之後的機器學習模型要打敗的門檻。只用標準函式庫，重用 first_look.py 的讀取與排除規則。

    python3 analysis/baseline.py vghtc_calllight_<日期>.db
    python3 analysis/baseline.py --selftest

範圍：只做週間日診（平日上午、平日下午），見 GROUPS_USED。週六和夜診樣本太少，之後再加。

怎麼出題
- 開診後：從每個診次第一次叫號起，每 GRID_MIN 分鐘問一次；每次問「再過 k 號」的號碼，k 取 HORIZONS，
  而且那個號碼不能超過當時的最末號（加號拿到的更大號碼不在範圍內）。
- 開診前：診次已經出現在 API、但還沒叫號的那段，每 PRE_GRID_MIN 分鐘問一次，問第 N 號（N 取 PRE_TARGETS）。
- 答案：燈號第一次走到 ≥N 的時間（包含「超過最末號」那一跳，因為那一刻 N 也被越過了）。
  被跳過的號碼也有答案；它回答的是「燈號什麼時候走到我的號碼」，不代表那個人當下被看到。
- 診次結束前燈號都沒走到 N 的題目沒有答案，不計分，另外印出比例。

怎麼預測（每一種只用發問當下以前的資訊）
- 全院：還差幾號 × 全院的分鐘／號。
- 醫師：還差幾號 × 這位醫師過去診次的平均分鐘／號（沒有歷史就用科別中位數，再沒有用全院）。
- 今天：還差幾號 × 這個診次到目前為止的分鐘／號（才剛開始、還沒前進 MIN_TODAY 號時用醫師的）。
- 混合：醫師和今天加權，今天的權重 = 已開診分鐘 ÷ (已開診分鐘 + TAU)，TAU 用校正期的資料挑。
- 進度修正：同一個診次越後面越慢，所以每個號碼依它在診次裡的位置（號碼 ÷ 最末號）乘上一條全院共用的
  快慢曲線，而不是每號都算一樣久。「醫師＋進度」「混合＋進度」是加上這個修正的版本。
- 上限：事後才知道的「這個診次當天真正的平均速度」＋進度修正。不是可用的方法，只用來看
  「號數 × 速度」這類公式就算把速度猜到全對，還剩多少誤差（剩下的來自停滯與跳號的不規則）。
- 校正：「號數 × 速度」在號數少的時候會系統性低估，因為使用者在任意時間發問，比較容易落在長的叫號間隔裡。
  所以每種方法都依「還差幾號」的分組乘上一個倍數 = 校正期「實際 ÷ 預測」的中位數。P80 用同樣做法取第 80 百分位。

怎麼驗證
- 最後 TEST_DAYS 天是測試期；之前是校正期，用來算全院速度、科別速度、快慢曲線、TAU 和 P80 的倍數。
- 醫師的歷史一律只用「發問那天以前」的診次（逐日往前滾），測試期也一樣，跟實際上線的情況相同。
"""
import argparse
import math
import statistics as st
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timedelta

import first_look as fl

GROUPS_USED = ("平日上午", "平日下午")
TEST_DAYS = 7
GRID_MIN = 10
PRE_GRID_MIN = 15
HORIZONS = (1, 2, 3, 5, 8, 12, 20, 30, 50)
PRE_TARGETS = (1, 3, 5, 10, 20, 30, 50)
BUCKETS = ((1, 2, "差 1–2 號"), (3, 5, "差 3–5 號"), (8, 12, "差 8–12 號"), (20, 30, "差 20–30 號"), (50, 50, "差 50 號"))
MIN_TODAY = 3                       # 「今天」這個方法至少要前進幾號才用今天的速度
TAUS = (15, 30, 60, 120, 240)       # 混合權重的候選值（分鐘），用校正期挑
NBINS = 10                          # 快慢曲線把診次進度切成幾段
METHODS = ("全院", "醫師", "今天", "混合", "醫師＋進度", "混合＋進度")
PRE_METHODS = ("全院", "醫師", "醫師＋進度")
ORACLE = "上限"                      # 用了未來資訊，只當參考，不參加「最好的方法」評選


# ---------- 診次的時間軸 ----------

def passes(obs):
    """[(ts, 號碼, 當時最末號, 是否真叫號)]：燈號每次創新高一筆，包含超過最末號的那幾跳。"""
    out, hi = [], 0
    for o in obs:
        cur, tot = o["cur"], o["tot"]
        if cur is None or cur <= hi:
            continue
        out.append((o["ts"], cur, tot, not tot or cur <= tot))
        hi = cur
    return out


def fit_curve(sessions):
    """快慢曲線 m[i]：診次進度第 i 段的每號耗時 ÷ 該診次的平均每號耗時。"""
    num, den = [0.0] * NBINS, [0] * NBINS
    for s in sessions:
        if s["pace"] is None:
            continue
        real = [p for p in passes(s["obs"]) if p[3]]
        for (t0, c0, _, _), (t1, c1, tot, _) in zip(real, real[1:]):
            if not tot:
                continue
            per = (t1 - t0).total_seconds() / 60 / (c1 - c0) / s["pace"]
            for n in range(c0 + 1, c1 + 1):
                i = min(NBINS * n // tot, NBINS - 1)
                num[i] += per
                den[i] += 1
    return [num[i] / den[i] if den[i] else 1.0 for i in range(NBINS)]


def curve_sum(m, a, b, tot):
    """號碼 a+1 到 b 依快慢曲線加權後等於幾個「平均號」。沒有最末號就不修正。"""
    if not tot:
        return b - a
    return sum(m[min(NBINS * n // tot, NBINS - 1)] for n in range(a + 1, b + 1))


# ---------- 出題 ----------

def bucket_of(k):
    """還差 k 號算哪一組。HORIZONS 以外的 k（advice.py 逐分鐘重播時會問到）歸到比例上最接近的那一組。"""
    return min(BUCKETS, key=lambda b: abs(math.log(k * k / (b[0] * b[1]))))[2]


def make_samples(s, m, rate_global, rate_doctor, queries=None):
    """一個診次的所有題目。rate_doctor(科別, 醫師) 回傳只用這天以前資料的分鐘／號。
    queries = [(發問時間, 號碼)]：給了就只問這些（都要在第一次叫號之後），不照格點出題。"""
    ps = passes(s["obs"])
    real = [p for p in ps if p[3]]
    if not real:
        return [], 0
    obs_ts = [o["ts"] for o in s["obs"]]
    pass_ts = [p[0] for p in ps]
    his = [p[1] for p in ps]
    t_first, c_first = real[0][0], real[0][1]
    out, censored = [], 0

    def ask(t, c, n, pre, bucket):
        nonlocal censored
        i = bisect_right(obs_ts, t) - 1
        if i < 0:                                    # 發問時間早於第一筆紀錄，沒有當下的狀態可用
            return
        o = s["obs"][i]
        tot = o["tot"]
        if not tot or n > tot:
            return
        j = bisect_right(his, n - 1)                 # 第一個號碼 ≥ n 的那一跳
        if j == len(ps):
            censored += 1
            return
        elapsed = (t - t_first).total_seconds() / 60
        adv = c - c_first
        # 發問當下的即時狀態（signal_check.py 和之後的模型用；基準線本身不用）
        ip = bisect_right(pass_ts, t) - 1                                   # 最近一次燈號前進
        i30 = bisect_right(pass_ts, t - timedelta(minutes=30)) - 1          # 30 分鐘前燈號在哪
        out.append({
            "t": t, "sid": s.get("id"), "n": n,  # 發問時間、診次、問的號碼，model.py 和 advice.py 用來回頭對資料
            "since": (t - pass_ts[ip]).total_seconds() / 60 if ip >= 0 else None,
            "adv30": his[ip] - his[i30] if i30 >= 0 else None,
            "wait": o["wait"], "left": tot - c, "hour": t.hour,
            "ncalls": j - ip,          # 從發問到答案之間燈號會前進幾次。未來資訊，只給 signal_check.py 算極限用
            "bucket": bucket, "actual": (pass_ts[j] - t).total_seconds() / 60, "pre": pre,
            "k": n - c, "S": curve_sum(m, c, n, tot),
            "g": rate_global, "d": rate_doctor(s["section"], o["doctor"]), "true": s["pace"],
            "elapsed": elapsed, "adv": adv,
            "today": elapsed / adv if adv > 0 and elapsed > 0 else None,
            "today_norm": elapsed / curve_sum(m, c_first, c, tot) if adv > 0 and elapsed > 0 else None,
        })

    if queries is not None:
        for t, n in queries:
            c = his[bisect_right(pass_ts, t) - 1]
            ask(t, c, n, 0.0, bucket_of(n - c))
        return out, censored

    # 開診後：每 GRID_MIN 分鐘
    t = t_first
    while t < pass_ts[-1]:
        c = his[bisect_right(pass_ts, t) - 1]
        for k in HORIZONS:
            bucket = next(b[2] for b in BUCKETS if b[0] <= k <= b[1])
            ask(t, c, c + k, 0.0, bucket)
        t += timedelta(minutes=GRID_MIN)

    # 開診前：診次已出現但還沒叫號。假設表定時間一到就叫第 1 號，所以第 N 號還差 N−1 號
    open_min = fl.OPENS.get(s["time_flag"])
    t = t_first - timedelta(minutes=PRE_GRID_MIN)
    while open_min is not None and t >= s["first_seen"]:
        for n in PRE_TARGETS:
            ask_pre = max(open_min - fl.tod(t), 0.0)
            before = len(out)
            ask(t, 1, n, ask_pre, "開診前")
            if len(out) > before:                    # 開診前沒有「今天」的資訊
                out[-1].update(elapsed=0.0, adv=0, today=None, today_norm=None)
        t -= timedelta(minutes=PRE_GRID_MIN)
    return out, censored


def predict(method, x, tau=60):
    w = x["elapsed"] / (x["elapsed"] + tau) if x["today"] is not None else 0.0
    if method == "全院":
        return x["pre"] + x["k"] * x["g"]
    if method == "醫師":
        return x["pre"] + x["k"] * x["d"]
    if method == "今天":
        return x["k"] * (x["today"] if x["adv"] >= MIN_TODAY else x["d"])
    if method == "混合":
        return x["k"] * (w * (x["today"] or 0) + (1 - w) * x["d"])
    if method == "醫師＋進度":
        return x["pre"] + x["S"] * x["d"]
    if method == "混合＋進度":
        return x["S"] * (w * (x["today_norm"] or 0) + (1 - w) * x["d"])
    if method == ORACLE:
        return x["pre"] + x["S"] * (x["true"] or x["d"])
    raise ValueError(method)


# ---------- 計分 ----------

def ratio_mult(xs, preds, q):
    """{分組: 倍數}，倍數 = 「實際 ÷ 預測」的第 q 百分位。"""
    by = defaultdict(list)
    for x, p in zip(xs, preds):
        if p > 0:
            by[x["bucket"]].append(x["actual"] / p)
    return {b: fl.pct(v, q) for b, v in by.items()}


def score(xs, preds):
    """(誤差中位, 誤差 p80, 相對誤差中位, 低估比例)；誤差 = 預測 − 實際，單位分鐘。"""
    err = [p - x["actual"] for x, p in zip(xs, preds)]
    ab = [abs(e) for e in err]
    rel = [abs(e) / x["actual"] for e, x in zip(err, xs) if x["actual"] > 0]
    return fl.pct(ab, 50), fl.pct(ab, 80), fl.pct(rel, 50), sum(e < 0 for e in err) / len(err)


def best_tau(xs, method):
    return min(TAUS, key=lambda tau: st.median(abs(predict(method, x, tau) - x["actual"]) for x in xs))


def run(path):
    days, skip, sessions = fl.load(path)
    sessions = sorted((s for s in sessions if s["group"] in GROUPS_USED), key=lambda s: s["first_seen"])
    if not sessions:
        raise SystemExit("沒有週間日診的資料")
    last = datetime.fromisoformat(sessions[-1]["clinic_date"])
    split = (last - timedelta(days=TEST_DAYS - 1)).date().isoformat()
    cal_s = [s for s in sessions if s["clinic_date"] < split]
    if not cal_s:
        raise SystemExit(f"資料不到 {TEST_DAYS + 1} 天，沒有校正期")

    # 只用校正期：全院速度、科別速度、快慢曲線
    paces = [s["pace"] for s in cal_s if s["pace"] is not None]
    g = st.median(paces)
    by_sec = defaultdict(list)
    for s in cal_s:
        if s["pace"] is not None:
            by_sec[s["section"]].append(s["pace"])
    sec_rate = {k: st.median(v) for k, v in by_sec.items()}
    m = fit_curve(cal_s)

    # 醫師歷史逐日往前滾：處理完一天才把那天的診次加進歷史
    hist, cal, test, censored, source = defaultdict(list), [], [], 0, defaultdict(int)
    by_date = defaultdict(list)
    for s in sessions:
        by_date[s["clinic_date"]].append(s)

    def rate_doctor(section, doctor):
        h = hist.get((section, doctor))
        if h:
            return st.mean(h)
        return sec_rate.get(section, g)

    for d in sorted(by_date):
        for s in by_date[d]:
            xs, cen = make_samples(s, m, g, rate_doctor)
            censored += cen
            (test if d >= split else cal).extend(xs)
            if d >= split:
                h = hist.get(s["doc"])
                source["醫師歷史" if h else "科別中位數" if s["section"] in sec_rate else "全院"] += 1
        for s in by_date[d]:
            if s["pace"] is not None:
                hist[s["doc"]].append(s["pace"])
    return {"days": days, "skip": skip, "split": split, "sessions": sessions, "g": g, "m": m, "cal": cal, "test": test,
            "censored": censored, "source": dict(source), "sec_rate": sec_rate}


def report(r):
    cal, test = r["cal"], r["test"]
    n_test_s = sum(1 for s in r["sessions"] if s["clinic_date"] >= r["split"])
    print(f"範圍：{'、'.join(GROUPS_USED)}。校正期 < {r['split']}（{len(r['sessions']) - n_test_s} 個診次、{len(cal)} 題）；"
          f"測試期（{n_test_s} 個診次、{len(test)} 題）")
    print(f"全院速度 {r['g']:.2f} 分鐘／號。沒有答案而不計分的題目 {r['censored']} 題（診次結束前燈號沒走到）。")
    print("測試期診次的醫師速度來源：" + "、".join(f"{k} {v}" for k, v in r["source"].items()))
    print("快慢曲線（診次進度每 10% 一段，每號耗時相對於該診次平均）：" + " ".join(f"{x:.2f}" for x in r["m"]))

    tau = {meth: best_tau([x for x in cal if x["bucket"] != "開診前"], meth) for meth in ("混合", "混合＋進度")}
    print(f"混合權重 TAU（校正期挑的，候選 {TAUS}）：混合 {tau['混合']} 分鐘、混合＋進度 {tau['混合＋進度']} 分鐘。"
          "TAU 越大代表今天的速度佔的權重越小。")

    # 每種方法：原始預測、依分組校正到中位數的預測（倍數只用校正期算）
    is_post = lambda x: x["bucket"] != "開診前"
    raw, fixed, mult50, cal_raw, cal_err = {}, {}, {}, {}, {}
    for meth in METHODS + (ORACLE,):
        t = tau.get(meth, 60)
        raw[meth] = [predict(meth, x, t) for x in test]
        cal_raw[meth] = [predict(meth, x, t) for x in cal]
        mult50[meth] = ratio_mult(cal, cal_raw[meth], 50)
        fixed[meth] = [p * mult50[meth].get(x["bucket"], 1.0) for x, p in zip(test, raw[meth])]
        cal_err[meth] = st.median(abs(p * mult50[meth].get(x["bucket"], 1.0) - x["actual"])
                                  for x, p in zip(cal, cal_raw[meth]) if is_post(x))
    # 「最好的方法」用校正期的誤差挑，不看測試期，避免挑了才報的偏差
    best = min(METHODS, key=cal_err.get)

    def pick(pred, keep):
        idx = [i for i, x in enumerate(test) if keep(x)]
        return [test[i] for i in idx], {meth: [v[i] for i in idx] for meth, v in pred.items()}

    def overall(keep, methods):
        xs, pr = pick(raw, keep)
        _, pf = pick(fixed, keep)
        act = [x["actual"] for x in xs]
        print(f"  {len(xs)} 題。實際等待：中位 {fl.f(fl.pct(act, 50))} 分、p80 {fl.f(fl.pct(act, 80))} 分")
        body = []
        for meth in methods:
            r0, r1 = score(xs, pr[meth]), score(xs, pf[meth])
            body.append([meth + ("（參考）" if meth == ORACLE else ""), fl.f(r0[0]), fl.pc(r0[3]),
                         fl.f(r1[0]), fl.f(r1[1]), fl.pc(r1[2]), fl.pc(r1[3])])
        fl.table(["方法", "原始 誤差中位(分)", "原始 低估比例", "校正後 誤差中位(分)", "校正後 誤差p80(分)",
                  "校正後 相對誤差中位", "校正後 低估比例"], body)
        return xs, pf

    fl.section("1. 開診後，全部題目（測試期）。低估 = 預測比實際短")
    overall(is_post, METHODS + (ORACLE,))
    print(f"  之後各節用的方法（在校正期誤差中位最小，不是看這張表挑的）：{best}")

    fl.section("2. 開診後，依「還差幾號」分組：校正後的誤差中位（分鐘）")
    body = []
    for _, _, b in BUCKETS:
        xs, pf = pick(fixed, lambda x: x["bucket"] == b)
        if xs:
            body.append([b, len(xs), fl.f(fl.pct([x["actual"] for x in xs], 50)), fl.f(mult50[best].get(b), 2)]
                        + [fl.f(score(xs, pf[meth])[0]) for meth in METHODS + (ORACLE,)])
    fl.table(["分組", "題數", "實際等待中位", f"校正倍數（{best}）"] + list(METHODS) + [ORACLE + "（參考）"], body)
    print("  校正倍數 > 1 代表原始的「號數 × 速度」低估了多少。")

    fl.section("3. 開診前（診次已出現、還沒叫號；測試期）")
    if any(not is_post(x) for x in test):
        overall(lambda x: not is_post(x), PRE_METHODS + (ORACLE,))

    fl.section(f"4. P80：「八成機率在幾分鐘內」。開診後用 {best}，開診前用 醫師＋進度")
    print("  倍數 = 校正期「實際 ÷ 原始預測」的第 80 百分位，P80 = 原始預測 × 倍數。涵蓋率應該接近 80%。")
    body = []
    for b in [x[2] for x in BUCKETS] + ["開診前"]:
        meth = best if b != "開診前" else "醫師＋進度"
        mult = ratio_mult(cal, cal_raw[meth], 80).get(b)
        xs, pr = pick(raw, lambda x: x["bucket"] == b)
        if mult is None or not xs:
            continue
        p80 = [p * mult for p in pr[meth]]
        late = [x["actual"] - p for x, p in zip(xs, p80) if x["actual"] > p]
        body.append([b, len(xs), fl.f(mult, 2), fl.pc(1 - len(late) / len(xs)), fl.f(fl.pct([x["actual"] for x in xs], 50)),
                     fl.f(fl.pct(p80, 50)), fl.f(fl.pct(late, 50))])
    fl.table(["分組", "題數", "倍數", "涵蓋率", "實際等待中位(分)", "P80 預測中位(分)", "沒涵蓋到時超出中位(分)"], body)

    fl.section("5. 準不準：預測（校正後）落在實際的 ±5／±10／±15 分鐘內的比例")
    print("  「全院」只知道還差幾號，其他什麼都不知道，是對照組。")
    body = []
    for b in [x[2] for x in BUCKETS] + ["開診前"]:
        meth = best if b != "開診前" else "醫師＋進度"
        xs, pf = pick(fixed, lambda x: x["bucket"] == b)
        if not xs:
            continue
        err = [abs(p - x["actual"]) for x, p in zip(xs, pf[meth])]
        ref = [abs(p - x["actual"]) for x, p in zip(xs, pf["全院"])]
        within = lambda es, lim: fl.pc(sum(e <= lim for e in es) / len(es))
        body.append([b, fl.f(fl.pct([x["actual"] for x in xs], 50), 0), within(err, 5), within(err, 10), within(err, 15),
                     fl.f(fl.pct(err, 80)), fl.f(fl.pct(err, 95)), within(ref, 10)])
    fl.table(["分組", "實際等待中位(分)", "±5 分內", "±10 分內", "±15 分內", "誤差p80(分)", "誤差p95(分)", "全院 ±10 分內"], body)


# ---------- 自我檢查 ----------

def selftest():
    t = datetime(2026, 11, 3, 8, 30)
    ob = lambda minute, cur, tot=40: {"ts": t + timedelta(minutes=minute), "cur": cur, "tot": tot, "doctor": "甲", "wait": 2}
    # 08:00 出現，08:30 起每 5 分鐘前進 1 號到 40 號，然後跳到 45（超過最末號）。5 分鐘是為了讓每 10 分鐘的發問剛好落在叫號那一刻
    obs = [ob(-30, 0)] + [ob(5 * i, 1 + i) for i in range(40)] + [ob(200, 45)]
    ps = passes(obs)
    assert len(ps) == 41 and ps[-1][3] is False and ps[39][3] is True
    s = {"obs": obs, "section": "X", "time_flag": "A", "first_seen": t - timedelta(minutes=30), "pace": 5.0}
    flat = [1.0] * NBINS
    assert curve_sum(flat, 5, 9, 40) == 4 and curve_sum(flat, 5, 9, 0) == 4
    xs, cen = make_samples(s, flat, 9.9, lambda *_: 5.0)
    assert cen == 0 and {x["bucket"] for x in xs} >= {"開診前", "差 1–2 號", "差 20–30 號"}
    for x in xs:                                   # 等速的診次：醫師、今天、混合、進度修正都應該剛好命中
        if x["bucket"] == "開診前":
            assert abs(predict("醫師＋進度", x) - x["actual"]) < 1e-9, x
        else:
            c_now = round(x["elapsed"] / 5) + 1     # 發問當下燈號在幾號
            assert x["k"] + c_now <= 40             # 題目不會問超過最末號的號碼
            for meth in ("醫師", "混合", "醫師＋進度", "混合＋進度"):
                assert abs(predict(meth, x) - x["actual"]) < 1e-9, (meth, x)
    assert all(abs(predict("全院", x) - x["pre"] - x["k"] * 9.9) < 1e-9 for x in xs)
    assert all(abs(predict(ORACLE, x) - x["actual"]) < 1e-9 for x in xs)
    # 即時狀態：每 5 分鐘叫一號、每 10 分鐘問一次，所以剛好問在叫號那一刻；滿 30 分鐘後這 30 分鐘前進了 6 號
    post = [x for x in xs if x["bucket"] != "開診前"]
    assert all(x["since"] == 0 and x["wait"] == 2 for x in post)
    assert {x["adv30"] for x in post if x["elapsed"] >= 30} == {6}
    # 校正倍數：全院速度 9.9 是實際 5.0 的兩倍左右，所以開診後每一組的倍數都是 5 ÷ 9.9
    post = [x for x in xs if x["bucket"] != "開診前"]
    mult = ratio_mult(post, [predict("全院", x) for x in post], 50)
    assert all(abs(v - 5 / 9.9) < 1e-9 for v in mult.values()), mult
    # 快慢曲線：等速的診次每一段都是 1
    assert all(abs(v - 1) < 1e-9 for v in fit_curve([s]))
    # 走不到的號碼不計分：把最後幾筆拿掉，40 號就永遠沒被叫到
    s2 = dict(s, obs=obs[:30])
    assert make_samples(s2, flat, 9.9, lambda *_: 5.0)[1] > 0
    print("selftest OK")


def main():
    ap = argparse.ArgumentParser(description="基準線預測：號碼 N 還要幾分鐘")
    ap.add_argument("db", nargs="?", help="收集器的 SQLite 檔")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    if not a.db:
        ap.error("請給資料庫路徑")
    report(run(a.db))


if __name__ == "__main__":
    main()
