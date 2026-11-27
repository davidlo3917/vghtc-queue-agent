#!/usr/bin/env python3
"""不報「幾點輪到」之後還能給使用者什麼：每一種資訊都跟「看官網自己心算」比，贏了才值得留。

extra_info.py 和 seq_model.py 的結論是點預測到頂。這支腳本改問使用者真正要做的決定：
什麼時候出門、能不能先離開一下、什麼時候該回診間。這些決定要的都是「最快還要多久」，所以拿四種估法來比：

- 心算：還差幾號 × 每號 PACE 分鐘 × 一個係數。使用者看官網就做得到；係數幫它用資料挑到最好，是對常識最有利的比法。
- 全院統計：同樣只看還差幾號，但係數依距離分開算（差 1–2 號和差 50 號的不確定程度不一樣）。
- 醫師歷史＋進度：baseline.py 的基準線，知道這位醫師平常多快、號碼越後面越慢。
- 模型：model.py 的梯度提升模型，另外知道即時狀態（多久沒動、現場待看幾人……），每個分位數各訓練一個。

每種估法都有一個「保守程度」的旋鈕：用第幾百分位（QS），比最低的還保守就再打折（SHRINK），相鄰兩格之間內插。
旋鈕一律用驗證期挑、到測試期確認。另外印出測試期「過號率剛好一樣」時各自的空等，才不會因為誰剛好比較保守而比錯。

    python3 analysis/advice.py vghtc_calllight_<日期>.db            # 約 45 分鐘；需 numpy、scikit-learn 1.7 以上
    python3 analysis/advice.py vghtc_calllight_<日期>.db --cache 檔  # 第二次起只重算報告，約 3 分鐘（存檔約 2 GB）
        存檔記著資料庫的檔名和大小、--fast、分位數等設定，不一樣就停下來。
        ponytail: 它不知道程式改過。改了特徵、模型或重播（heavy() 裡面和它用到的東西）要自己刪掉存檔。
    python3 analysis/advice.py vghtc_calllight_<日期>.db --fast     # 抽 5% 的診次試跑，數字不能用
    python3 analysis/advice.py 舊.db --save-picks frozen.json        # 把驗證期挑到的旋鈕存下來（凍結）
    python3 analysis/advice.py 新.db --frozen frozen.json --test-days N   # 在沒看過的 N 天上確認：旋鈕全部照檔案，不看驗證期
        凍結的是：每一節挑到的旋鈕編號，加上心算的係數（心算是固定公式，「差幾號就出門」要一模一樣）。
        模型、全院統計、醫師歷史的係數照常用測試期以前的全部資料重新估（上線時也會這樣做），只有旋鈕不動。
        範圍（P10 到 P80）的修正倍數不凍結。檔案裡的資料如果涵蓋到這次的測試期就停下來。
    python3 analysis/advice.py --selftest

報告各節
1. 「最快還要多久」：說對的比例和下界有多長（同一批題目，跟 baseline.py、model.py 一樣每 10 分鐘出題）。
2. 「接下來 X 分鐘不會輪到」：說錯的比例，以及真的不會輪到的時候有幾成說得出口。附帶比 P10 到 P80 的範圍寬度。
3. 重播出門規則：過號率和空等分鐘。這是主要結果。
4. 穩不穩：逐日、上午下午、只看真的被叫到的號碼。
5. 到場後總共等多久：第 3 節把過號當成失敗；這一節把過號的人重新報到後的等待也算進去，直接比平均等待。

第 5 節怎麼算（2026-11-18 加的；規則的依據見 requeue.py）
- 出門：和第 3 節一樣。一直沒等到通知的人，燈號過了自己的號碼才出門（每 CHECK 分鐘看一次的人，下一次看的時候才發現）。
- 最晚報到時間：建議的到場時間不能晚於它。四種估法都套用。
  公告的時間 = 當天公告寫過的最後一個時間（requeue.final_deadline）；公告是開診後才出現的，從公告那一刻起才知道，
  最快再過路程 T 分鐘到。算三種：
    乙、只有公告寫了才套用（2026-11-19 David 選的）。沒寫的診次不限制，但另外報「到的時候診可能已經關了」的比例：
        到場時已經過了 12:00／17:00（或公告的時間），而且在那之後現場曾經沒人在等（官網：這時醫師結束看診即離開）。
        這是高估，現場沒人不代表醫師一定走了（requeue.py 第 8 節）。這個比例超過 GONE_CAP 的設定不選。
    乙′、同乙，但還要過了當天最後一次看人才算可能已經關了。仍然是高估：最後一次看人之後醫師還在不在，資料看不到。
    甲、公告有寫用公告的，沒寫用官網的 12:00／17:00，一律套用。
- 沒過號的人：等到燈號走到自己；但到場後如果現場沒人在等（待看人數是 0），當成那時候就被叫。
- 過號的人：官網說「過號後須等候兩個順號」。下界 = 到場後第 2 次正常叫號；上界 = 那之後第一個歷史上沒叫過號的空檔
  （歷史上被叫的過號者全部排在他前面）。旋鈕用上界挑，兩個都報。
- 旋鈕：每種做法在驗證期挑平均等待最短的那一格，到測試期確認。
- 「模型＋新訊號」另外知道 requeue.NEW 那幾個訊號（過號的隊伍、被跳過還沒回來的號碼、離最晚報到時間多久……）。

怎麼重播（第 3 節）
- 使用者 =（診次, 號碼 N）。N 不超過第一次叫號當下的最末號，每 STEP 個號碼取一個。
- 輪到 = 燈號第一次走到 ≥N（跟 baseline.py 的答案同一個定義）。
- 規則：從第一次叫號起每分鐘算一次「最快還要多久」。它第一次 ≤ 路程 T 的那一分鐘出門，T 分鐘後到。
  路程 5、10 分鐘代表人已經在醫院附近，等的是「該回診間了」。
- 過號 = 到的時候燈號已經過了 N，包含還沒等到通知就輪到。空等 = 到了之後等幾分鐘才輪到，只算沒過號的人。
- 只算「開診後才需要出門」的人：第一次叫號到輪到 ≥ T 分鐘。其餘的人得在開診前出門，這支腳本不處理，只印出比例。
- 「每 CHECK 分鐘看一次」：模擬自己開官網看的人，只在那幾個時間點套用規則。
- 「開診時看一眼就決定幾點到」：把每號當成固定幾分鐘，照第一次叫號當下還差幾號估一個時間到場，之後不看燈號。
- 心算等於「還差幾號就出門」的固定門檻（還差幾號 × 係數 ≤ 路程），報告把係數換算成門檻印出來。

假設與限制
- 收到通知立刻出門，路程剛好 T 分鐘。實際上兩者都會有誤差，等於要把旋鈕再調保守一點。
- 被跳過的號碼：假設那個人如果在場，也是燈號走到那裡的時候輪到。第 4 節另外只看真的被叫到的號碼。
- 模型只學過還差 1–50 號的題目。重播時問到更遠的，「模型」那一列改用基準線的估計（DESIGN.md 的退路）。
  第 3 節印出「出門當下還差幾號」，看得出有多少人其實是靠基準線出門的。
- ponytail: 全院速度與快慢曲線是 baseline.py 用訓練期＋驗證期算的，驗證期挑旋鈕時因此略偏樂觀；測試期不受影響。
- ponytail: 模型用 64 個特徵的參考設定，沒加 extra_info.py 的新資訊（只多 0.7%）。
- ponytail: 「模型＋新訊號」沿用同一組超參數，沒有為新特徵重新搜尋。
- ponytail: 現場沒人在等就當成立刻被叫，其實要等醫師看完手上那一位，最多低估一位病人的時間。
"""
import argparse
import json
import math
import os
import pickle
import random
import statistics as st
import time
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timedelta

import baseline as bl
import first_look as fl
import model as md
import requeue as rq
from extra_info import BEST

PACE = 3.2                              # 心算用的每號分鐘數（DESIGN.md §11.2 的 B0）
NAIVE = (3.2, 5.0)                      # 不留餘裕的心算：每號幾分鐘
QS = (2, 5, 10, 20, 35, 50, 65, 80, 90, 95)     # 「最快還要多久」用的分位數（%）；50 以上是第 5 節要用的（晚一點到）
GONE_CAP = 0.01                         # 第 5 節：到的時候診可能已經關了的比例，超過這個的設定不選
SHRINK = (0.25, 0.5, 0.75)              # 比 P2 還保守的三格：P2 × 0.25、× 0.5、× 0.75
HI = 80                                 # 範圍的上緣，必須在 QS 裡
TRAVEL = (5, 10, 15, 30, 45, 60)        # 路程（分鐘）
TARGETS = (0.05, 0.10, 0.20)            # 可以接受的過號率
AWAY = (30, 60)                         # 「接下來 X 分鐘不會輪到」
STEP = 3                                # 每幾個號碼取一個當使用者
CHECK = 15                              # 自己看官網的人每幾分鐘看一次
MS = [i / 40 for i in range(1, 81)]     # 「看一眼就決定」那個做法的旋鈕：把每號當成 PACE × m 分鐘
BUFFER = 5                              # Proposal 的出門規則留的緩衝（分鐘）
BOOT = 1000
CHECKS = 300                            # 抽幾題確認重播的出題和 baseline.py 一致
METHODS = ("心算", "全院統計", "醫師歷史＋進度", "模型", "模型＋新訊號")
BK = [b[2] for b in bl.BUCKETS]
N_LO = len(SHRINK) + len(QS)            # 旋鈕有幾格
K = [i / 4 for i in range(4 * (N_LO - 1) + 1)]      # 旋鈕的值：0 = 最保守，N_LO − 1 = 中位數
I_P10, I_P20 = len(SHRINK) + QS.index(10), len(SHRINK) + QS.index(20)


# ---------- 四種估法的欄位 ----------

def fit_mult(raw_k, raw_doc, bk, y):
    """各方法的係數 = 擬合期「實際 ÷ 原始估計」的各個分位數。心算只有一組，另外兩種依距離分組各一組。"""
    import numpy as np
    qs = [q / 100 for q in QS + (HI,)]
    per = lambda raw: np.array([np.quantile(y[bk == b] / raw[bk == b], qs) for b in range(len(BK))])
    return {"心算": np.quantile(y / raw_k, qs), "全院統計": per(raw_k), "醫師歷史＋進度": per(raw_doc)}


def columns(raw_k, raw_doc, bk, gbm, mult):
    """{方法: 矩陣}。每列一題；前 N_LO 欄是由保守到不保守的「最快還要多久」，最後一欄是 P80。gbm = {模型名稱: 矩陣}。"""
    import numpy as np
    raw = {"心算": raw_k[:, None] * mult["心算"][None, :], "全院統計": raw_k[:, None] * mult["全院統計"][bk],
           "醫師歷史＋進度": raw_doc[:, None] * mult["醫師歷史＋進度"][bk], **gbm}
    return {name: knob_cols(c) for name, c in raw.items()}


def knob_cols(c):
    """一個估法的原始矩陣（QS 各一欄＋P80）→ 旋鈕的欄位：前面補上比最低一格還保守的 SHRINK 幾格。"""
    import numpy as np
    lo = np.sort(c[:, :len(QS)], axis=1)                     # 分位數模型偶爾會交叉（P5 比 P10 大），排回來
    return np.column_stack([lo[:, :1] * f for f in SHRINK] + [lo, c[:, len(QS):]]).astype(np.float32)


def at(C, kappa):
    """旋鈕轉到 kappa 時的「最快還要多久」：相鄰兩格之間線性內插。"""
    i = min(int(kappa), N_LO - 2)
    return (1 - (kappa - i)) * C[:, i] + (kappa - i) * C[:, i + 1]


def label(kappa):
    """旋鈕的值換成看得懂的寫法，例如 P7、P2×0.62。"""
    f, q = SHRINK + (1,) * len(QS), (QS[0],) * len(SHRINK) + QS
    i = min(int(kappa), N_LO - 2)
    w = kappa - i
    ff, qq = (1 - w) * f[i] + w * f[i + 1], (1 - w) * q[i] + w * q[i + 1]
    return f"P{qq:.3g}" + (f"×{ff:.2f}" if ff < 1 else "")


def pick(rates, target):
    """由最保守往不保守走，停在出錯率第一次超過 target 之前。回傳旋鈕的編號；連最保守都超過就回 0。"""
    best = 0
    for i, v in enumerate(rates):
        if v > target:
            break
        best = i
    return best


# ---------- 重播 ----------

def replay_day(sessions, rate, r, ctx, step, checks=(), extra=lambda s, t: []):
    """一天的重播資料：每個使用者從第一次叫號起每分鐘問一次，問到輪到為止。
    回傳（特徵, 每列的分鐘與實際還要多久與分組, 每個人的第一列, 每個人的資料）。checks 是要順便核對的原題目。"""
    feats, rows, start, people = [], [], [], []
    for s in sessions:
        if not any(p[3] for p in bl.passes(s["obs"])):
            continue
        P = md.prep(s)
        pts, his, t0 = P["pts"], P["his"], P["t_first"]
        c0 = his[bisect_right(pts, t0) - 1]
        tot0 = s["obs"][bisect_right(P["ots"], t0) - 1]["tot"] or 0
        called = {c for _, c in s["calls"]}
        queries, t_of = [], {}
        for n in range(c0 + 1, tot0 + 1):
            j = bisect_right(his, n - 1)                     # 第一個號碼 ≥ n 的那一跳
            if (n + s["id"]) % step or j == len(his):
                continue
            t_of[n] = pts[j]
            queries += [(t0 + timedelta(minutes=i), n) for i in range(math.ceil(md.minutes(pts[j], t0)))]
        last = None
        for x in bl.make_samples(s, r["m"], r["g"], rate, queries)[0]:
            if x["n"] != last:
                last = x["n"]
                start.append(len(rows))
                people.append((s["id"], md.minutes(t_of[last], t0), last in called, s["time_flag"] == "P"))
            feats.append(md.features(s, P, x, *ctx) + extra(s, x["t"]))
            rows.append((round(md.minutes(x["t"], t0)), x["actual"], BK.index(x["bucket"])))
        for x in checks:
            if x["sid"] == s["id"]:
                again = bl.make_samples(s, r["m"], r["g"], rate, [(x["t"], x["n"])])[0]
                assert again and again[0] == x, f"重播的出題和 baseline.py 不一致：診次 {s['id']}，{x['t']}，{x['n']} 號"
    return feats, rows, start, people


def outcome(L, T, R, every=1):
    """照「最快還要多久 ≤ T 就出門」重播。回傳每個人：有沒有過號、空等幾分鐘（過號的人是負的）、出門那一列的編號。"""
    import numpy as np
    n = len(L)
    hit = np.where((L <= T) & (R["minute"] % every == 0), np.arange(n), n)
    first = np.minimum.reduceat(hit, R["start"])             # 每個人第一次成立的那一列；沒成立過是 n
    left = np.where(first < n, R["actual"][np.minimum(first, n - 1)], -1.0)     # 沒等到通知就輪到：算過號
    return left < T, left - T, first


def curve(C, T, R, every=1):
    """旋鈕每一格的（過號率, 空等中位, 空等平均）。只算開診後才需要出門的人。"""
    import numpy as np
    ok, out = R["a0"] >= T, []
    for kappa in K:
        late, wait, _ = outcome(at(C, kappa), T, R, every)
        w = wait[ok & ~late]
        out.append((late[ok].mean(), np.median(w) if len(w) else math.nan, w.mean() if len(w) else math.nan))
    return np.array(out)


def static_curve(R, T):
    """不看燈號的人：開診時看一眼還差幾號，估「差幾號 × PACE × m」分鐘後輪到，照那個時間到場，之後不再更新。
    回傳 MS 每一格的（過號率, 空等中位, 空等平均），格式同 curve。"""
    import numpy as np
    ok, k0, out = R["a0"] >= T, R["k"][R["start"]], []
    for m in MS:
        arrive = np.maximum(k0 * PACE * m, T)                # 第一次叫號後最快也要 T 分鐘才到得了
        late, wait = arrive > R["a0"], R["a0"] - arrive
        w = wait[ok & ~late]
        out.append((late[ok].mean(), np.median(w) if len(w) else math.nan, w.mean() if len(w) else math.nan))
    return np.array(out)


def clamp(a, T, R):
    """到場不晚於最晚報到時間；但最快也要在知道這個時間之後 T 分鐘才到得了（known = 公告是第一次叫號後第幾分鐘出現的）。"""
    import numpy as np
    return np.minimum(a, np.maximum(R["dl"], R["known"] + T))


def leave(L, T, R, every=1):
    """每個人第幾分鐘出門（從第一次叫號起算）。「最快還要多久 ≤ T」第一次成立就出門；
    一直沒成立的人，下一次看燈號（每 every 分鐘一次）發現過了自己的號碼才出門。"""
    import numpy as np
    n = len(L)
    hit = np.where((L <= T) & (R["minute"] % every == 0), np.arange(n), n)
    first = np.minimum.reduceat(hit, R["start"])
    return np.where(first < n, R["minute"][np.minimum(first, n - 1)], np.ceil(R["a0"] / every) * every)


def arrive(L, T, R, every=1):
    """每個人第幾分鐘到場：出門後 T 分鐘，再套最晚報到時間。"""
    return clamp(leave(L, T, R, every) + T, T, R)


def waits(a, R):
    """到場後總共等幾分鐘：(上界, 下界, 有沒有過號, 到的時候診是不是可能已經關了)。
    沒過號：等到燈號走到自己，或到場後現場第一次沒人在等，取較早的。過號：requeue.timeline 的上界和下界。
    診可能已經關了的人照樣算等待（當成還看得到），比例另外報。"""
    import numpy as np
    idx = R["base"] + np.clip(np.ceil(a), 0, R["len"] - 1).astype(int)
    late = a > R["a0"]
    ok = np.maximum(np.minimum(R["a0"], R["zn"][idx]) - a, 0)
    return np.where(late, R["late_hi"][idx], ok), np.where(late, R["late_lo"][idx], ok), late, a > R["close"]


def wstat(a, ok, R):
    """一種到場方式的（平均等待〔上界〕, 平均〔下界〕, 中位, P90, 過號率, 診可能已經關了的比例）。只算 ok 的人。"""
    import numpy as np
    hi, lo, late, gone = waits(a, R)
    return hi[ok].mean(), lo[ok].mean(), np.median(hi[ok]), np.percentile(hi[ok], 90), late[ok].mean(), gone[ok].mean()


def boot_mean(wa, wb, ok, ses, n=BOOT):
    """a 比 b 的平均等待差幾分鐘，附 95% 區間。以診次為單位重抽。"""
    import numpy as np
    _, g = np.unique(ses[ok], return_inverse=True)
    d, c = np.bincount(g, wa[ok] - wb[ok]), np.bincount(g)
    i = np.random.default_rng(0).integers(0, len(c), (n, len(c)))
    lo, hi = np.percentile(d[i].sum(1) / c[i].sum(1), [2.5, 97.5])
    return f"{d.sum() / c.sum():+.1f}（{lo:+.1f} 到 {hi:+.1f}）"


def boot(a, b, ok, ses, n=BOOT):
    """a 比 b：過號率差幾個百分點、空等中位差幾分鐘，各附 95% 區間。以診次為單位重抽（同一診次的人彼此相關）。"""
    import numpy as np
    (la, wa), (lb, wb) = a, b
    order = np.flatnonzero(ok)[np.argsort(ses[ok], kind="stable")]
    groups = np.split(order, np.flatnonzero(np.diff(ses[order])) + 1)
    rng, d = np.random.default_rng(0), []
    for _ in range(n):
        i = np.concatenate([groups[g] for g in rng.integers(0, len(groups), len(groups))])
        d.append((la[i].mean() - lb[i].mean(), np.median(wa[i][~la[i]]) - np.median(wb[i][~lb[i]])))
    (l0, w0), (l1, w1) = np.percentile(d, [2.5, 97.5], axis=0)
    ok_a, ok_b = ok & ~la, ok & ~lb
    return (f"{100 * (la[ok].mean() - lb[ok].mean()):+.1f}（{100 * l0:+.1f} 到 {100 * l1:+.1f}）",
            f"{np.median(wa[ok_a]) - np.median(wb[ok_b]):+.1f}（{w0:+.1f} 到 {w1:+.1f}）")


# ---------- 主流程 ----------

def run(path, fast, cache=None, save=None, frozen=None):
    import numpy as np
    T0 = time.time()
    tick = lambda msg: print(f"  …{msg}（{time.time() - T0:.0f} 秒）", flush=True)
    r = bl.run(path)
    by_id = {s["id"]: s for s in r["sessions"]}
    notices = rq.load_notices(path)
    ctx = (md.make_history(r["sessions"]), notices, {c: i for i, c in enumerate(sorted({s["section"] for s in r["sessions"]}))})
    keep = lambda sid: not fast or sid % 20 == 0             # 試跑：整個診次一起抽
    post = lambda xs: [x for x in xs if x["bucket"] != "開診前" and keep(x["sid"])]
    cal, test = post(r["cal"]), post(r["test"])
    date_of = lambda x: by_id[x["sid"]]["clinic_date"]
    cal_days = sorted({date_of(x) for x in cal})
    val_days = set(cal_days[-md.VAL_DAYS:])
    preps, sigs, steps = {}, {}, {}

    def prep(s):
        if s["id"] not in preps:
            preps[s["id"]] = md.prep(s)
        return preps[s["id"]]

    def extra(s, t):
        """requeue.py 的新訊號。最晚報到時間照 t 當下的公告。"""
        if s["id"] not in sigs:
            sigs[s["id"]] = rq.signals(s, dl_steps(s))
        return rq.feats(sigs[s["id"]], t)

    def dl_steps(s):
        if s["id"] not in steps:
            steps[s["id"]] = rq.deadline_steps(notices.get(s["id"], ()), s["time_flag"])
        return steps[s["id"]]

    def heavy():
        """訓練和重播（最花時間的部分）。結果跟最晚報到時間的規則無關，可以存檔。"""
        def matrix(xs):
            return np.array([md.features(by_id[x["sid"]], prep(by_id[x["sid"]]), x, *ctx) + extra(by_id[x["sid"]], x["t"]) for x in xs],
                            dtype=float)

        X_cal, X_te = matrix(cal), matrix(test)
        y_cal, y_te = np.array([x["actual"] for x in cal]), np.array([x["actual"] for x in test])
        bk_cal, bk_te = (np.array([BK.index(x["bucket"]) for x in xs]) for xs in (cal, test))
        is_val = np.array([date_of(x) in val_days for x in cal])
        Xtr, ytr, Xva, yva = X_cal[~is_val], y_cal[~is_val], X_cal[is_val], y_cal[is_val]
        print(f"題目：訓練期 {cal_days[0]} 到 {cal_days[-md.VAL_DAYS - 1]}（{len(ytr)} 題）；驗證期 {min(val_days)} 到 {max(val_days)}"
              f"（{len(yva)} 題）；測試期 {r['split']} 起（{len(y_te)} 題）。")
        tick("題目的特徵算好了")

        # 每個分位數兩個模型：只看過訓練期的（驗證期用）、訓練期＋驗證期重訓的（測試期用）
        cat, models = [md.NAMES.index("sec")], {"val": {}, "test": {}}
        use = {"模型": slice(0, len(md.NAMES)), "模型＋新訊號": slice(None)}      # 各自用哪幾欄特徵
        for name, sl in use.items():
            for q in QS:
                m = md.make_model(BEST, q / 100, 0, md.MAX_ITER, cat, early_stopping=True, scoring="loss",
                                  n_iter_no_change=md.PATIENCE, tol=0.0)
                m.fit(Xtr[:, sl], np.log(ytr), X_val=Xva[:, sl], y_val=np.log(yva))
                it = max(1, int(np.argmax(m.validation_score_)))
                models["val"][name, q] = m   # ponytail: 提早停止的模型比最佳迭代多 PATIENCE 棵樹，直接用，不為了驗證期再重訓一次
                models["test"][name, q] = md.fit_predict(BEST, q / 100, 0, it, cat, X_cal[:, sl], y_cal, X_cal[:1, sl])[1]
                tick(f"{name} P{q}（{it} 棵樹）")
        iK, iB = md.NAMES.index("k"), md.NAMES.index("base_pred")
        mult = {"val": fit_mult(Xtr[:, iK] * PACE, Xtr[:, iB], bk_cal[~is_val], ytr),
                "test": fit_mult(X_cal[:, iK] * PACE, X_cal[:, iB], bk_cal, y_cal)}

        def cols(which, X, bk):
            far, gbm = X[:, iK] > bl.HORIZONS[-1], {}            # 模型只學過還差 1–50 號的題目，更遠的退回基準線
            for name, sl in use.items():
                pred = {q: np.exp(models[which][name, q].predict(X[:, sl])) for q in QS}
                g = np.column_stack([pred[q] for q in QS + (HI,)])
                g[far] = X[far, iB][:, None] * mult[which]["醫師歷史＋進度"][bk[far]]
                gbm[name] = g
            return columns(X[:, iK] * PACE, X[:, iB], bk, gbm, mult[which])

        Cv, Ct = cols("val", Xva, bk_cal[is_val]), cols("test", X_te, bk_te)
        kt = X_te[:, iK]

        # 重播：醫師歷史速度逐日往前滾，跟 baseline.run 一樣
        by_date, pace_hist = defaultdict(list), defaultdict(list)
        for s in r["sessions"]:
            by_date[s["clinic_date"]].append(s)

        def rate(section, doctor):
            h = pace_hist.get((section, doctor))
            return st.mean(h) if h else r["sec_rate"].get(section, r["g"])

        checks = random.Random(0).sample(test + [x for x, v in zip(cal, is_val) if v], min(CHECKS, len(test)))
        for x in checks:                                         # 新訊號沒有用到未來：把發問之後的紀錄換掉，必須一樣
            s = by_id[x["sid"]]
            past = [o for o in s["obs"] if o["ts"] <= x["t"]]
            s2 = dict(s, obs=past + [dict(past[-1], ts=x["t"] + timedelta(hours=9), cur=10 ** 6)])
            a, b = extra(s, x["t"]), rq.feats(rq.signals(s2, [st_ for st_ in dl_steps(s) if st_[0] is None or st_[0] <= x["t"]]), x["t"])
            assert all(u == v or (u != u and v != v) for u, v in zip(a, b)), f"新訊號用到了未來：診次 {x['sid']}，{x['t']}"
        parts = {"val": [], "test": []}
        for d in sorted(by_date):
            which = "test" if d >= r["split"] else "val" if d in val_days else None
            if which:
                feats, rows, start, people = replay_day([s for s in by_date[d] if keep(s["id"])], rate, r, ctx, STEP,
                                                        [x for x in checks if date_of(x) == d], extra)
                X, rows = np.array(feats, dtype=float), np.array(rows)
                parts[which].append((cols(which, X, rows[:, 2].astype(int)), X[:, iK], rows, start, people, d))
                tick(f"{d} 重播完成：{len(people)} 人、{len(rows)} 列")
            for s in by_date[d]:
                if s["pace"] is not None:
                    pace_hist[s["doc"]].append(s["pace"])
        print(f"  重播的出題和 baseline.py 的題目完全一致（抽 {len(checks)} 題核對）。")

        R = {}
        for which, ps in parts.items():
            off = np.cumsum([0] + [len(p[2]) for p in ps])
            ppl = [q + (p[5],) for p in ps for q in p[4]]
            R[which] = {"C": {m: np.concatenate([p[0][m] for p in ps]) for m in METHODS},
                        "k": np.concatenate([p[1] for p in ps]), "minute": np.concatenate([p[2][:, 0] for p in ps]).astype(int),
                        "actual": np.concatenate([p[2][:, 1] for p in ps]),
                        "start": np.concatenate([np.array(p[3]) + o for p, o in zip(ps, off)]),
                        "ses": np.array([q[0] for q in ppl]), "a0": np.array([q[1] for q in ppl]),
                        "called": np.array([q[2] for q in ppl]), "pm": np.array([q[3] for q in ppl]),
                        "date": np.array([q[4] for q in ppl])}
        return R, Cv, Ct, yva, y_te, bk_te, kt, mult

    key = (os.path.basename(path), os.path.getsize(path), fast, QS, SHRINK, HI, STEP, PACE, METHODS, rq.NEW, bl.TEST_DAYS)
    if cache and os.path.exists(cache):
        with open(cache, "rb") as fh:
            got = pickle.load(fh)
        if got[0] != key:
            raise SystemExit(f"存檔 {cache} 是用別的資料庫或別的設定做的，不能用。刪掉它或換一個檔名。")
        R, Cv, Ct, yva, y_te, bk_te, kt, mult = got[1]
        tick(f"讀了存檔 {cache}，跳過訓練和重播")
    else:
        saved = R, Cv, Ct, yva, y_te, bk_te, kt, mult = heavy()
        if cache:
            with open(cache + ".tmp", "wb") as fh:           # 先寫到旁邊再改名：寫到一半被中斷不會留下壞掉的存檔
                pickle.dump((key, saved), fh, protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(cache + ".tmp", cache)
            tick(f"訓練和重播的結果存到 {cache}")
    for Rw in R.values():                                    # 第 5 節要的：每個人的最晚報到時間、每個診次每分鐘的時間軸
        pos, zn, lo, hi = {}, [], [], []
        for sid in Rw["ses"]:
            if sid not in pos:
                t0 = prep(by_id[sid])["t_first"]
                tl = rq.timeline(by_id[sid], t0)
                v, stated, told = rq.final_deadline(dl_steps(by_id[sid]))         # 當天公告寫過的最後一個時間
                D = v - (t0.hour * 60 + t0.minute + t0.second / 60)               # 最晚報到時間是第一次叫號後第幾分鐘
                close = tl[0][min(max(math.ceil(D), 0), len(tl[0]) - 1)]          # 那之後現場第一次沒人在等
                ac = rq.after_close(by_id[sid]["obs"], t0 + timedelta(minutes=D))  # ac[4] = 那之後最後一次看人的時刻
                last = max(close, (ac[4] - t0).total_seconds() / 60) if ac and ac[4] else close
                pos[sid] = (len(zn), len(tl[0]), D, D if stated else math.inf, close, last,
                            max(0.0, (told - t0).total_seconds() / 60) if told else 0.0)
                zn += tl[0]
                lo += tl[1]
                hi += tl[2]
        col = lambda j: np.array([pos[i][j] for i in Rw["ses"]], dtype=float)
        Rw.update(base=col(0).astype(int), len=col(1).astype(int), dl_all=col(2), dl_stated=col(3), close_first=col(4),
                  close_last=col(5), known=col(6), zn=np.array(zn, dtype=float), late_lo=np.array(lo), late_hi=np.array(hi))
    Rv, Rt = R["val"], R["test"]
    picks, fz = {}, None
    if frozen:
        with open(frozen, encoding="utf-8") as fh:
            fz = json.load(fh)
        if fz["資料到"] >= r["split"] or fz["fast"] != fast:
            raise SystemExit(f"{frozen} 不能用：它的資料到 {fz['資料到']}，這次的測試期從 {r['split']} 起（凍結的設定不能看過測試期）；或者 --fast 不一致。")
        M = np.array(fz["心算係數"])
        mult["test"]["心算"] = M
        Rt["C"]["心算"], Ct["心算"] = knob_cols((Rt["k"] * PACE)[:, None] * M[None, :]), knob_cols((kt * PACE)[:, None] * M[None, :])
        print(f"【凍結模式】旋鈕全部讀自 {os.path.basename(frozen)}（用 {fz['資料庫']} 挑的，資料到 {fz['資料到']}），沒有用這次的驗證期挑。"
              "下面寫「驗證期挑」的地方，都是那組凍結的設定；心算的係數也是當時的。")

    def pk(key_, i):
        """旋鈕的編號：平常用驗證期挑到的 i 並記下來（--save-picks 會存檔）；--frozen 時改用檔案裡的。"""
        picks[key_] = fz["picks"][key_] if fz else int(i)
        return picks[key_]

    print(f"重播：驗證期 {len(Rv['a0'])} 人（{len(Rv['actual'])} 列）、測試期 {len(Rt['a0'])} 人（{len(Rt['actual'])} 列），"
          f"測試期 {len(set(Rt['ses']))} 個診次。")
    p1 = lambda v: f"{100 * v:.1f}%"
    _, one = np.unique(Rt["ses"], return_index=True)             # 每個診次取一個人
    st5 = np.isfinite(Rt["dl_stated"])
    print(f"  測試期的診次：公告寫了最晚報到時間的 {p1(st5[one].mean())}，其中第一次叫號之後才公告的 {p1((Rt['known'][one] > 0)[st5[one]].mean())}；"
          f"現場第一次沒人之後還有看人的 {p1((Rt['close_last'] > Rt['close_first'])[one].mean())}。")

    # ---- 1
    fl.section("1. 「最快還要多久」：說對的比例／下界中位（分鐘）。測試期，旋鈕用驗證期挑到出錯 ≤ 5%")
    body = []
    for name in METHODS:
        i = pk(f"1|{name}", pick([np.mean(yva < at(Cv[name], kappa)) for kappa in K], 0.05))
        L = at(Ct[name], K[i])
        pin = np.where(y_te >= L, 0.05 * (y_te - L), 0.95 * (L - y_te)).mean()
        body.append([name, label(K[i]), p1(np.mean(y_te >= L))] + [f"{p1(np.mean(y_te[bk_te == b] >= L[bk_te == b]))}／{np.median(L[bk_te == b]):.0f}"
                                                                   for b in range(len(BK))] + [f"{pin:.2f}"])
    for c in NAIVE:
        L = kt * c
        body.append([f"不留餘裕的心算（每號 {c:g} 分）", "", p1(np.mean(y_te >= L))]
                    + [f"{p1(np.mean(y_te[bk_te == b] >= L[bk_te == b]))}／{np.median(L[bk_te == b]):.0f}" for b in range(len(BK))] + [""])
    fl.table(["估法", "旋鈕", "全部說對"] + BK + ["P5 分位數損失"], body)
    print("  同樣說對九成五，下界越長越有用。分位數損失同時看準不準和夠不夠長，越小越好。")
    print("  各距離實際等待的中位數（分鐘）：" + "、".join(f"{n} {np.median(y_te[bk_te == b]):.0f}" for b, n in enumerate(BK)))

    # ---- 2
    fl.section("2. 「接下來 X 分鐘不會輪到」和範圍。測試期，旋鈕用驗證期挑到說錯 ≤ 5%")
    body = []
    for name in METHODS:
        row = [name]
        for X_ in AWAY:
            def stat(C, y, kappa):                           # （說錯的比例, 說得出口的比例）
                said = at(C, kappa) >= X_
                return (float(np.mean(y[said] < X_)) if said.any() else 0.0), float(np.mean(said[y >= X_]))
            i = pk(f"2|{name}|{X_}", pick([stat(Cv[name], yva, kappa)[0] for kappa in K], 0.05))
            te = np.array([stat(Ct[name], y_te, kappa) for kappa in K])
            x = np.maximum.accumulate(te[:, 0])
            row += [label(K[i]), p1(te[i, 0]), p1(te[i, 1]), p1(np.interp(0.05, x, te[:, 1])) if x[0] <= 0.05 <= x[-1] else "做不到"]
        body.append(row)
    for c in NAIVE:
        row = [f"不留餘裕的心算（每號 {c:g} 分）"]
        for X_ in AWAY:
            said = kt * c >= X_
            row += ["", p1(np.mean(y_te[said] < X_)), p1(np.mean(said[y_te >= X_])), ""]
        body.append(row)
    fl.table(["估法"] + [h for X_ in AWAY for h in (f"{X_} 分：旋鈕", "說錯", "說得出口", "說錯剛好 5% 時說得出口")], body)
    print("  說得出口 = 真的不會輪到的那些時候，有幾成我們敢說。最後一欄沿著測試期的曲線內插，只用來公平比較。")
    print("  真的不會輪到的比例：" + "、".join(f"{X_} 分 {p1(np.mean(y_te >= X_))}" for X_ in AWAY)
          + f"；差 20–30 號的人 30 分鐘內就輪到的比例 {p1(np.mean(y_te[bk_te == 3] < 30))}")

    print("\n  範圍（P10 到 P80）：寬度中位（分鐘），括號是實際落在範圍內的比例。上下緣各用驗證期修正一次")
    band = {}
    for name in METHODS:
        fix = [np.quantile(yva / Cv[name][:, j], q) for j, q in ((I_P10, 0.10), (-1, 0.80))]
        band[name] = (Ct[name][:, I_P10] * fix[0], Ct[name][:, -1] * fix[1])
    cell = lambda lo, hi, m: f"{np.median(hi[m] - lo[m]):.0f} ({fl.pc(float(np.mean((y_te[m] >= lo[m]) & (y_te[m] <= hi[m]))))})"
    fl.table(["還差幾號"] + list(METHODS), [[n] + [cell(*band[name], bk_te == b) for name in METHODS] for b, n in enumerate(BK)]
             + [["全部"] + [cell(*band[name], bk_te == bk_te) for name in METHODS]])

    # ---- 3
    fl.section("3. 重播出門規則（測試期）：過號率和空等")
    variants = [("心算，持續盯著官網", "心算", 1), (f"心算，每 {CHECK} 分鐘看一次", "心算", CHECK), ("全院統計", "全院統計", 1),
                ("醫師歷史＋進度", "醫師歷史＋進度", 1), ("模型", "模型", 1)]
    cv = {(v[0], T): curve(Rv["C"][v[1]], T, Rv, v[2]) for v in variants for T in TRAVEL}
    tick("驗證期的取捨曲線算好了")
    ct = {(v[0], T): curve(Rt["C"][v[1]], T, Rt, v[2]) for v in variants for T in TRAVEL}
    tick("測試期的取捨曲線算好了")
    ok = {T: Rt["a0"] >= T for T in TRAVEL}
    print("  開診後才需要出門的人（第一次叫號到輪到 ≥ 路程）。其餘的人得在開診前出門，不在這裡評。")
    fl.table(["路程（分鐘）"] + [str(T) for T in TRAVEL], [["人數"] + [int(ok[T].sum()) for T in TRAVEL], ["占全部"] + [fl.pc(float(ok[T].mean())) for T in TRAVEL],
                                           ["一開診就到場的空等中位"] + [f"{np.median(Rt['a0'][ok[T]]):.0f}" for T in TRAVEL]])
    print("\n  對照：過號率／空等中位")
    print(f"  不留餘裕的心算 = 還差幾號 × 每號幾分鐘 ≤ 路程就出門，持續盯著官網。Proposal 的規則 = P20 ≤ 路程 + {BUFFER} 分鐘就出門。")

    def rule(L, T, every=1):
        late, wait, _ = outcome(L, T, Rt, every)
        return f"{p1(late[ok[T]].mean())}／{np.median(wait[ok[T] & ~late]):.0f} 分"

    head = ["做法"] + [f"路程 {T} 分" for T in TRAVEL]
    fl.table(head, [[f"不留餘裕的心算（每號 {c:g} 分）"] + [rule(Rt["k"] * c, T) for T in TRAVEL] for c in NAIVE]
             + [[f"Proposal 的規則，用{name}的 P20"] + [rule(Rt["C"][name][:, I_P20] - BUFFER, T) for T in TRAVEL] for name in METHODS[2:]])
    STATIC = "開診時看一眼就決定幾點到，之後不看"
    for T in TRAVEL:
        cv[(STATIC, T)], ct[(STATIC, T)] = static_curve(Rv, T), static_curve(Rt, T)
    coef = np.concatenate([mult["test"]["心算"][0] * np.array(SHRINK), mult["test"]["心算"][:len(QS)]])     # 心算每一格的係數

    def knob(name, i, T):
        if name == STATIC:
            return f"每號當 {PACE * MS[i]:.1f} 分"
        gap = f"（差 {int(T / (PACE * at(coef[None, :], K[i])[0]))} 號就出門）" if name.startswith("心算") else ""
        return label(K[i]) + gap

    names, chosen = [STATIC] + [v[0] for v in variants], {}
    for target in TARGETS:
        print(f"\n  可以接受的過號率 {fl.pc(target)}。旋鈕用驗證期挑，下面是測試期的過號率／空等中位（括號是空等平均）")
        body, knobs, same = [], [], []
        for name in names:
            row, kn, sm = [name], [name], [name]
            for T in TRAVEL:
                c = ct[(name, T)]
                i = chosen[(name, T, target)] = pk(f"3|{name}|{T}|{target}", pick(cv[(name, T)][:, 0], target))
                row.append(f"{p1(c[i, 0])}／{c[i, 1]:.0f} 分（{c[i, 2]:.0f}）")
                kn.append(knob(name, i, T) + ("，驗證期做不到" if cv[(name, T)][0, 0] > target else ""))
                x = np.maximum.accumulate(c[:, 0])
                sm.append(f"{np.interp(target, x, c[:, 1]):.0f} 分" if x[0] <= target <= x[-1] else "做不到")
            body.append(row)
            knobs.append(kn)
            same.append(sm)
        fl.table(head, body)
        print("\n  驗證期挑到的旋鈕")
        fl.table(head, knobs)
        print(f"\n  公平比較：測試期過號率剛好 {fl.pc(target)} 時的空等中位（沿著測試期的取捨曲線內插，不是可以事先選到的設定）")
        fl.table(head, same)
        near = {(v[0], T): int(np.argmin(np.abs(ct[(v[0], T)][:, 0] - target))) for v in variants for T in TRAVEL}
        res = lambda v, T: outcome(at(Rt["C"][v[1]], K[near[(v[0], T)]]), T, Rt, v[2])[:2]
        body = []
        for other in (variants[0], variants[1], variants[3]):
            got = [boot(res(variants[-1], T), res(other, T), ok[T], Rt["ses"]) for T in TRAVEL]
            body += [[f"模型比「{other[0]}」：過號率差（百分點）"] + [g[0] for g in got], ["　　空等中位差（分鐘）"] + [g[1] for g in got]]
        print(f"\n  差距有多確定：各自轉到測試期過號率最接近 {fl.pc(target)} 的那一格再比（以診次為單位重抽 {BOOT} 次的 95% 區間）")
        fl.table(["", *head[1:]], body)
    tick("拔靴法算好了")

    print("\n  模型的整條取捨曲線（測試期）：旋鈕每一格的過號率／空等中位。挑可以接受的過號率時看這張")
    fl.table(["旋鈕"] + head[1:], [[label(K[i])] + [f"{p1(ct[('模型', T)][i, 0])}／{ct[('模型', T)][i, 1]:.0f} 分" for T in TRAVEL]
                                 for i in range(0, len(K), 2)])

    print(f"\n  模型在過號率目標 {fl.pc(TARGETS[0])} 的設定下，出門那一刻的狀況")
    body = []
    for T in TRAVEL:
        late, wait, first = outcome(at(Rt["C"]["模型"], K[chosen[("模型", T, TARGETS[0])]]), T, Rt)
        went = ok[T] & (first < len(Rt["k"]))
        k = Rt["k"][np.minimum(first, len(Rt["k"]) - 1)][went]
        body.append([T, f"{np.median(k):.0f}", f"{np.percentile(k, 95):.0f}", p1(np.mean(k > 50)), p1(np.mean(~went[ok[T]])),
                     f"{np.median(-wait[went & late]):.0f}" if (went & late).any() else ""])
    fl.table(["路程（分鐘）", "還差幾號：中位", "p95", "超過 50 號的比例", "沒等到通知就輪到", "過號的人晚到幾分鐘（中位）"], body)

    # ---- 4
    fl.section(f"4. 穩不穩（測試期，過號率目標 {fl.pc(TARGETS[0])}）：過號率／空等中位")
    days = sorted(set(Rt["date"]))
    subsets = [("全部", np.ones(len(Rt["a0"]), bool))] + [(d[5:], Rt["date"] == d) for d in days] + [
        ("上午", ~Rt["pm"]), ("下午", Rt["pm"]), ("只看真的被叫到的號碼", Rt["called"]), ("只看被跳過的號碼", ~Rt["called"])]
    for v in (variants[-1], variants[0]):
        print(f"\n  {v[0]}")
        body = []
        for name, m in subsets:
            row = [name]
            for T in TRAVEL:
                late, wait, _ = outcome(at(Rt["C"][v[1]], K[chosen[(v[0], T, TARGETS[0])]]), T, Rt, v[2])
                mm = m & ok[T]
                row.append(f"{p1(late[mm].mean())}／{np.median(wait[mm & ~late]):.0f} 分")
            body.append(row)
        fl.table(["範圍"] + [f"路程 {T} 分" for T in TRAVEL], body)
    LV = {}

    def left(Rw, v, T, kappa):
        """leave() 的結果記下來：出門時刻跟最晚報到時間的規則無關，第 5 節三種規則共用，只掃一次。約 0.3 GB。"""
        k = (id(Rw), v[0], T, kappa)
        if k not in LV:
            LV[k] = leave(at(Rw["C"][v[1]], kappa), T, Rw, v[2]).astype(np.float32)      # 都是整數分鐘，float32 不會失真
        return LV[k]

    for tag, key, ckey, how in (
            ("乙", "dl_stated", "close_first", "只有公告寫了最晚報到時間才套用。診可能已經關了 = 過了 12:00／17:00（或公告的時間）、現場第一次沒人之後才到"),
            ("乙′", "dl_stated", "close_last", "同乙，但診可能已經關了 = 還要過了當天最後一次看人才算（看人 = 叫號、過號叫號、待看人數減少）"),
            ("甲", "dl_all", "close_first", "最晚報到時間一律套用（公告沒寫用 12:00／17:00）")):
        # ---- 5
        fl.section(f"5{tag}. 到場後總共等多久（測試期）：過號的人重新報到後的等待也算進去。{how}")
        print("  平均等待用上界（歷史上被叫的過號者全部排在前面）。旋鈕 = 每種做法在驗證期平均等待最短的那一格"
              f"（診可能已經關了的比例 ≤ {fl.pc(GONE_CAP)} 的設定裡挑）。")
        Rv["dl"], Rt["dl"], Rv["close"], Rt["close"] = Rv[key], Rt[key], Rv[ckey], Rt[ckey]
        v5 = variants + [("模型＋新訊號", "模型＋新訊號", 1)]
        okv = {T: Rv["a0"] >= T for T in TRAVEL}
        k0 = {id(Rw): Rw["k"][Rw["start"]] for Rw in (Rv, Rt)}
        sweep = lambda Rw, o, v, T: np.array([wstat(clamp(left(Rw, v, T, kappa) + T, T, Rw), o[T], Rw) for kappa in K])
        static = lambda Rw, o, T: np.array([wstat(clamp(np.maximum(k0[id(Rw)] * PACE * m, T), T, Rw), o[T], Rw) for m in MS])
        wv = {(v[0], T): sweep(Rv, okv, v, T) for v in v5 for T in TRAVEL}
        tick("驗證期的等待曲線算好了")
        wt = {(v[0], T): sweep(Rt, ok, v, T) for v in v5 for T in TRAVEL}
        for T in TRAVEL:
            wv[(STATIC, T)], wt[(STATIC, T)] = static(Rv, okv, T), static(Rt, ok, T)
        tick("測試期的等待曲線算好了")
        names5 = [STATIC] + [v[0] for v in v5]
        allowed = lambda c: np.where(c[:, 5] <= max(GONE_CAP, c[:, 5].min()), c[:, 0], np.inf)      # 都超過就挑比例最低的
        best = {(name, T): pk(f"5{tag}|{name}|{T}", np.argmin(allowed(wv[(name, T)]))) for name in names5 for T in TRAVEL}
        fixed = [("一開診就到場", lambda T: np.zeros(len(Rt["a0"])))] + [
            (f"不留餘裕的心算（每號 {c:g} 分）", lambda T, c=c: arrive(Rt["k"] * c, T, Rt)) for c in NAIVE] + [
            (f"模型，第 3 節過號率 {fl.pc(TARGETS[0])} 的設定", lambda T: arrive(at(Rt["C"]["模型"], K[chosen[("模型", T, TARGETS[0])]]), T, Rt))]
        rows5 = [(name, {T: wstat(fn(T), ok[T], Rt) for T in TRAVEL}) for name, fn in fixed] + [
            (name, {T: wt[(name, T)][best[(name, T)]] for T in TRAVEL}) for name in names5]
        print("\n  平均等待（分鐘），括號是過號率")
        fl.table(head, [[name] + [f"{r_[T][0]:.0f}（{p1(r_[T][4])}）" for T in TRAVEL] for name, r_ in rows5])
        print("\n  同一批設定：平均等待的下界／中位／P90")
        fl.table(head, [[name] + [f"{r_[T][1]:.0f}／{r_[T][2]:.0f}／{r_[T][3]:.0f}" for T in TRAVEL] for name, r_ in rows5])
        print("\n  同一批設定：到的時候診可能已經關了的比例")
        fl.table(head, [[name] + [p1(r_[T][5]) for T in TRAVEL] for name, r_ in rows5])
        print("\n  驗證期挑到的旋鈕；括號是測試期自己的最低點（事先選不到，只用來看挑得準不準）")
        fl.table(head, [[name] + [f"{knob(name, best[(name, T)], T)}（{wt[(name, T)][:, 0].min():.0f} 分）" for T in TRAVEL] for name in names5])

        arr5 = lambda v, T: clamp(left(Rt, v, T, K[best[(v[0], T)]]) + T, T, Rt)
        w5 = {(v[0], T): waits(arr5(v, T), Rt)[0] for v in v5 for T in TRAVEL}
        for name, fn in fixed:
            for T in TRAVEL:
                w5[(name, T)] = waits(fn(T), Rt)[0]
        pairs = [("模型", "心算，持續盯著官網"), ("模型", f"心算，每 {CHECK} 分鐘看一次"), ("模型", fixed[1][0]), ("模型", "醫師歷史＋進度"),
                 ("模型", "一開診就到場"), ("模型", fixed[3][0]), ("模型＋新訊號", "模型")]
        print(f"\n  差距有多確定：平均等待差幾分鐘（負的是前者等比較少；以診次為單位重抽 {BOOT} 次的 95% 區間）")
        fl.table(["", *head[1:]], [[f"{a} 比「{b}」"] + [boot_mean(w5[(a, T)], w5[(b, T)], ok[T], Rt["ses"]) for T in TRAVEL] for a, b in pairs])
        tick("拔靴法算好了")

        for name in ("模型", "心算，持續盯著官網"):
            print(f"\n  {name}的整條曲線（測試期）：旋鈕每一格的平均等待／過號率／診可能已經關了")
            fl.table(["旋鈕"] + head[1:], [[knob(name, i, T0_) if name != "模型" else label(K[i])] + [f"{wt[(name, T)][i, 0]:.0f} 分／{p1(wt[(name, T)][i, 4])}／{p1(wt[(name, T)][i, 5])}" for T in TRAVEL]
                                         for i in range(0, len(K), 2) for T0_ in TRAVEL[3:4]])
        print(f"  心算那張表的「差幾號就出門」是路程 {TRAVEL[3]} 分鐘的換算。")

        print("\n  最晚報到時間的影響（模型，驗證期挑的旋鈕）")
        body = []
        for T in TRAVEL:
            a = arr5(v5[4], T)
            early = (a >= Rt["dl"] - 1e-9) & ok[T]               # 被最晚報到時間提早到場的人
            w = w5[("模型", T)]
            body.append([T, p1(early[ok[T]].mean()), f"{w[early].mean():.0f}" if early.any() else "", f"{w[ok[T] & ~early].mean():.0f}"])
        fl.table(["路程（分鐘）", "被最晚報到時間提早的人", "他們的平均等待", "其他人的平均等待"], body)

        print("\n  穩不穩：平均等待，模型／心算（持續盯著官網）")
        body = []
        turn_late = Rt["a0"] > Rt["dl_all"]
        for name, m in subsets + [("輪到的時間在 12:00／17:00（或公告的時間）以前", ~turn_late), ("在那之後", turn_late)]:
            body.append([name] + [f"{w5[('模型', T)][m & ok[T]].mean():.0f}／{w5[('心算，持續盯著官網', T)][m & ok[T]].mean():.0f}" for T in TRAVEL])
        fl.table(["範圍"] + [f"路程 {T} 分" for T in TRAVEL], body)
    if save:
        with open(save, "w", encoding="utf-8") as fh:
            json.dump({"資料庫": os.path.basename(path), "資料到": max(s["clinic_date"] for s in r["sessions"]), "測試期起": r["split"], "fast": fast,
                       "心算係數": mult["test"]["心算"].tolist(), "picks": picks}, fh, ensure_ascii=False, indent=1)
        print(f"\n旋鈕存到 {save}（{len(picks)} 個）")
    print(f"\n總時間 {(time.time() - T0) / 60:.0f} 分鐘")


# ---------- 自我檢查 ----------

def selftest():
    import numpy as np
    # 旋鈕：整數格就是那一欄，中間是內插；寫法看得懂
    C = np.array([[2.0 ** i for i in range(N_LO)] + [999]])
    assert at(C, 0)[0] == 1 and at(C, 2.5)[0] == 6 and at(C, N_LO - 1)[0] == 2 ** (N_LO - 1)
    assert label(0) == "P2×0.25" and label(3) == "P2" and label(4) == "P5" and label(4.5) == "P7.5" and label(K[-1]) == f"P{QS[-1]}"
    assert HI in QS
    assert pick([0.01, 0.03, 0.06, 0.02], 0.05) == 1 and pick([0.2, 0.01], 0.05) == 0
    # 欄位：交叉的分位數會排回來；比最低一格還保守的幾格是打折
    nq = len(QS) + 1
    mult = {"心算": np.arange(1.0, nq + 1), "全院統計": np.ones((len(BK), nq)), "醫師歷史＋進度": np.ones((len(BK), nq))}
    got = columns(np.array([10.0]), np.array([20.0]), np.array([0]), {"模型": np.array([[5.0, 3] + list(range(6, 4 + len(QS))) + [30]])}, mult)
    assert json.loads(json.dumps((np.arange(1.0, 4) / 3).tolist())) == (np.arange(1.0, 4) / 3).tolist()      # 凍結的係數存成 JSON 再讀回來不失真
    assert list(got["模型"][0]) == [0.75, 1.5, 2.25, 3, 5] + list(range(6, 4 + len(QS))) + [30] and list(got["心算"][0][:4]) == [2.5, 5, 7.5, 10]
    # 重播：兩個人。第一個人第 2 分鐘下界掉到 ≤ 3，那時實際還要 5 分鐘 → 沒過號、空等 2 分鐘；
    # 第二個人下界一直沒掉下來 → 沒等到通知就輪到，算過號
    R = {"minute": np.array([0, 1, 2, 3, 0, 1]), "actual": np.array([7.0, 6, 5, 4, 2, 1]), "start": np.array([0, 4]),
         "a0": np.array([7.0, 2.0])}
    L = np.array([9.0, 9, 3, 1, 9, 9])
    late, wait, first = outcome(L, 3, R)
    assert list(late) == [False, True] and wait[0] == 2 and list(first) == [2, 6]
    late, wait, first = outcome(L, 3, R, every=3)            # 每 3 分鐘才看一次：第 3 分鐘才出門，實際只剩 4 分鐘
    assert first[0] == 3 and wait[0] == 1
    late, _, _ = outcome(L, 6, R)                            # 路程 6 分鐘：第 2 分鐘出門時只剩 5 分鐘 → 過號
    assert list(late) == [True, True]
    # 到場後總共等多久：第一個人第 2 分鐘出門、第 5 分鐘到，等到第 7 分鐘輪到 → 2 分鐘；
    # 第二個人沒等到通知，第 2 分鐘燈號過了才出門、第 5 分鐘到 → 過號，等待查時間軸（上界 9、下界 4）
    R.update(dl=np.array([100.0, 100.0]), known=np.zeros(2), close=np.array([100.0, 4.0]), base=np.array([0, 20]), len=np.array([20, 20]), zn=np.full(40, 19.0),
             late_lo=np.full(40, 4.0), late_hi=np.full(40, 9.0))
    assert list(leave(L, 3, R)) == [2, 2] and list(leave(L, 3, R, every=3)) == [3, 3]      # 每 3 分鐘看一次：第二個人第 3 分鐘才發現過號
    a = arrive(L, 3, R)
    assert list(a) == [5, 5] and [list(x) for x in waits(a, R)] == [[2, 9], [2, 4], [False, True], [False, True]]
    assert np.allclose(wstat(a, np.array([True, True]), R), (5.5, 3.0, 5.5, 8.3, 0.5, 0.5))
    R["zn"][5] = 6                                           # 第 6 分鐘現場沒人在等：第一個人那時候就被叫
    assert waits(a, R)[0][0] == 1
    R["dl"] = np.array([4.0, 1.0])                           # 最晚報到時間：第一個人提早到第 4 分鐘；第二個人最快也要 3 分鐘
    assert list(arrive(L, 3, R)) == [4, 3] and waits(arrive(L, 3, R), R)[0][0] == 3
    R["known"] = np.array([2.0, 0.0])                        # 第 2 分鐘才公告：第一個人最快第 5 分鐘到
    assert list(arrive(L, 3, R)) == [5, 3]
    assert boot_mean(np.array([1.0, 2, 3]), np.array([2.0, 2, 5]), np.array([True, True, True]), np.array([7, 7, 8])).startswith("-1.0（")
    # 看一眼就決定：兩個人開診時各差 10、2 號，各在 40、5 分鐘後輪到。每號當 PACE 分鐘 → 32、6.4 分鐘後到 → 第二個人過號
    one = static_curve({"k": np.array([10.0, 2.0]), "start": np.array([0, 1]), "a0": np.array([40.0, 5.0])}, 3)[MS.index(1.0)]
    assert one[0] == 0.5 and abs(one[1] - (40 - 10 * PACE)) < 1e-9
    # 出題：指定（時間, 號碼）問出來的題目，和格點上同一題完全一樣
    t0 = datetime(2026, 11, 2, 8, 30)
    obs = [{"ts": t0 + timedelta(minutes=3 * i), "cur": i + 1, "tot": 30, "wait": 5, "doctor": "甲", "mdelay": None} for i in range(25)]
    s = {"id": 3, "obs": obs, "section": "X", "time_flag": "A", "pace": 3.0, "first_seen": t0 - timedelta(minutes=30)}
    grid = [x for x in bl.make_samples(s, [1.0] * bl.NBINS, 3.3, lambda *_: 3.0)[0] if x["bucket"] != "開診前"]
    x = grid[len(grid) // 2]
    assert bl.make_samples(s, [1.0] * bl.NBINS, 3.3, lambda *_: 3.0, [(x["t"], x["n"])])[0] == [x]
    assert all(bl.bucket_of(k) == next(b[2] for b in bl.BUCKETS if b[0] <= k <= b[1]) for k in bl.HORIZONS)
    print("selftest OK")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("db", nargs="?")
    ap.add_argument("--fast", action="store_true", help="只抽 5% 的診次試跑，確認流程會動；數字不能用")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--cache", help="訓練和重播的結果存在這個檔；檔案已經在就直接讀，只重算報告（改第 5 節的規則時用，約 5 分鐘）")
    ap.add_argument("--save-picks", help="把驗證期挑到的旋鈕和心算的係數存成這個 JSON 檔（凍結設定用）")
    ap.add_argument("--frozen", help="旋鈕讀這個 JSON 檔，不用驗證期挑。在沒看過的資料上確認時用")
    ap.add_argument("--test-days", type=int, help=f"測試期 = 最後幾天（預設 {bl.TEST_DAYS}）。配合 --frozen，讓測試期剛好是沒看過的那幾天")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    if not a.db:
        ap.error("請給資料庫路徑，或用 --selftest")
    if a.test_days:
        bl.TEST_DAYS = a.test_days
    run(a.db, a.fast, a.cache, a.save_picks, a.frozen)


if __name__ == "__main__":
    main()
