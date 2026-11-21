#!/usr/bin/env python3
"""還沒用過的資訊，能讓「號碼 N 還要幾分鐘」的點預測變準多少？（放棄點預測之前的最後確認）

model.py 的結論是「瓶頸在資訊，不在模型」。這支腳本直接檢查那句話：加進 model.py 沒用過的資訊重訓，
再假設拿得到醫院才有的資訊，看誤差各自能降多少。題目、切法、超參數都跟 model.py 一樣，數字可以直接比。
需要 numpy、scipy 和 scikit-learn 1.7 以上。

    python3 analysis/extra_info.py vghtc_calllight_<日期>.db            # 約 70 分鐘；特徵會存成 <db>.extra.npz，重跑不用再算
    python3 analysis/extra_info.py vghtc_calllight_<日期>.db --fast     # 抽 5% 的題目試跑，數字不能用
    python3 analysis/extra_info.py vghtc_calllight_<日期>.db --group 時刻表   # 只比「參考模型」和「＋某一組新資訊」，約 5 分鐘
    python3 analysis/extra_info.py --selftest

新加的資訊（全部只用發問當下以前的紀錄；醫師的歷史只用當天以前的診次）
- 時刻表：這位醫師過去同午別的診，幾點幾分燈號走到第 N 號（sch_wait）、從現在這一號走到第 N 號花多久（sch_dur）、
  今天比平常超前或落後幾分鐘（sch_lag）。另有依診次進度比例對齊的版本（schf_*）和整個科別的版本（ssch_*）。
  現有特徵描述的都是速度；這一組描述的是時刻，想驗證「病人照號碼分時段來，燈號有一部分跟著時鐘走」。
- 同醫師另一診：同一位醫師當天另一個午別的診現在的狀況（上午診還剩幾號、多久沒動、拖到幾點）。
- 其他診間：同一天、同午別的其他診間，今天比各自的醫師平常快或慢（全院、同科），多少診間正在停滯，全院待看人數比平常多或少。
- 醫師過去的誤差：基準線過去對這位醫師估得偏高或偏低（同樣的還差幾號）、偏差多不穩定。
- 逐號叫號機率：每個號碼過去被叫到（燈號停在那一號）的比例，加總成「走到第 N 號預計要叫幾次號」（pc_*）。
  全院、同科、這位醫師各一個版本，資料少的往上一層靠。號碼本身有結構：11–19 號只有三成被叫到，20 號以後約四到五成。
- 停滯的時刻習慣：過去每一分鐘「看診中的診次有幾成正在停滯」，加總成「從現在到預計輪到之間，預期會停滯幾分鐘」（st_*）。
  全院、同科、這位醫師各一個版本。想驗證「醫師固定在某些時段停下來（查房、會議），所以停滯可以事先知道」。
- 雜項：今天的最末號 ÷ 這位醫師通常的最末號；最近 30 分鐘到了幾個人；到目前為止被跳過幾號。

報告各節
1. 依醫師、科別、預測的等待長度分開看參考模型（model.py 調校後的設定）的誤差；不具名醫師的診間拿掉會怎樣；
   「好估的醫師」是不是穩定的特性（用驗證期分三等份，到測試期看還是不是那樣）。
2. 新資訊：每一組單獨加、全部加、全部加之後各拿掉一組。每個設定換 3 個隨機種子，並用診次為單位的拔靴法算差距的信賴區間。
3. 原有的 64 個特徵分五組，各拿掉一組（model.py 的打亂測試會讓相關的特徵互相分掉功勞，這裡直接移除重訓）。
4. 假設拿得到醫院才有的資訊（用了未來的紀錄，不是可用的方法）：前面還會叫幾次號、當天真實速度、中間會停滯幾分鐘。
5. 驗證期最好的那個新設定重新調超參數，到測試期評一次，跟 model.py 的結果並排。
6. 補充（--only-6 只跑這一節）
   - 上線後可以每天重訓：測試期每一天都用前一天為止的全部資料重訓，會好多少。
   - 誤差從哪裡來：依發問到輪到之間發生了什麼事（停滯、一次連跳很多號、號碼被「超過最末號」那一跳越過）分類，各佔多少誤差。
   - 那些事能不能事先看出來：用同一批特徵訓練分類器預測「會不會遇到停滯／大跳號」，看 AUC 和前一成的命中率。
   - 點預測該報哪個數字：中位數讓平均絕對誤差最小；等待時間右偏，報低一點的分位數會不會讓「落在 ±10 分鐘內」的比例變高。
"""
import argparse
import copy
import math
import os
import random
import sqlite3
import statistics as st
import sys
import time
import warnings
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import datetime, timedelta

import baseline as bl
import first_look as fl
import model as md

NAN = float("nan")
GENERIC = ("不指定醫師", "檢查室", "高階影像")     # 不是具名醫師
GRID = 5                    # 「其他診間」每幾分鐘彙總一次全院狀態
MIN_RES = 20                # 醫師過去的誤差至少要有幾題才算
MIN_Q = 150                 # 依醫師看誤差時，一位醫師在那段期間至少要有幾題
LEAK_CHECKS = 150
BOOT = 2000
SEEDS = (0, 1, 2)
# model.py 搜尋出來的設定（第 53 組），整支腳本固定用它，差別只在特徵
BEST = {"learning_rate": 0.022, "max_leaf_nodes": 31, "min_samples_leaf": 50, "l2_regularization": 1.0,
        "max_features": 0.7, "log_target": True}
GROUPS = {
    "時刻表": ("sch_n", "sch_wait", "sch_lag", "sch_eta", "sch_dur", "sch_sd", "schf_dur", "schf_wait",
            "ssch_n", "ssch_wait", "ssch_dur"),
    "同醫師另一診": ("oth_exists", "oth_left", "oth_wait", "oth_since", "oth_last_rel"),
    "其他診間": ("x_hosp_ratio", "x_sec_ratio", "x_sec_n", "x_stalled", "x_waitratio"),
    "醫師過去的誤差": ("res_med", "res_all", "res_mad", "res_n"),
    "逐號叫號機率": ("pc_all", "pc_sec", "pc_doc", "pc_per_k", "pc_time"),
    "停滯的時刻習慣": ("st_all", "st_sec", "st_doc", "st_doc_30", "st_doc_frac"),
    "雜項": ("tot_over_hist", "arr30", "skipped_sofar"),
}
NEW = tuple(n for g in GROUPS.values() for n in g)
DERIVED = ("pc_time", "tot_over_hist", "arr30")       # 要搭配 model.py 的特徵才算得出來，在 build 裡算
DIRECT = tuple(n for n in NEW if n not in DERIVED)
PC_PRIOR, PC_MIN, PC_SEC_M, PC_DOC_M = 0.45, 20, 5, 2   # 逐號叫號機率：全院資料不足時的預設值、最少幾個診次、往上一層靠的強度
ST_PRIOR, ST_MIN, ST_SEC_M, ST_DOC_M = 0.25, 20, 5, 2   # 停滯的時刻習慣：同上
ST_HORIZON = 240                                        # 預期停滯最多往後看幾分鐘
_N = md.NAMES
OLD_GROUPS = {                                  # model.py 的 64 個特徵，照它註解的五組切
    "基準線知道的（保留還差幾號）": _N[1:_N.index("tod")],
    "時間與位置": _N[_N.index("tod"):_N.index("since")],
    "即時狀態": _N[_N.index("since"):_N.index("hist_n")],
    "醫師過去的習慣": _N[_N.index("hist_n"):_N.index("kw_delay")],
    "公告與科別": _N[_N.index("kw_delay"):],
}
ORACLE = ("o_ncalls", "o_pace", "o_stall")     # 用了未來的紀錄，只在第 4 節用
CAUSE = ("c_bigjump", "c_endjump")             # 也是未來的紀錄，只在第 6 節用來分類誤差
BIG_JUMP = 10                                  # 一次前進幾號算大跳號


def mod(t):
    """當天的第幾分鐘（含秒）。"""
    return t.hour * 60 + t.minute + t.second / 60


def med(v):
    return st.median(v) if v else NAN


def reach_times(s):
    """r[n] = 這個診次燈號第一次走到 ≥ n 的時刻（當天第幾分鐘），n = 1…走到的最大號（不超過最末號）。r[0] 不用。"""
    tot = max((o["tot"] or 0) for o in s["obs"])
    r, hi = [NAN], 0
    if not tot:
        return r, 0
    for ts, num, _, _ in bl.passes(s["obs"]):
        top = min(num, tot)
        if top > hi:
            r.extend([mod(ts)] * (top - hi))
            hi = top
    return r, tot


class Extra:
    """新資訊的特徵。查詢時只用「日期 < 當天」的診次，或當天 ts ≤ 發問時間的紀錄。"""

    def __init__(self, sessions, m):
        self.m = m
        self.by_doc, self.by_sec, self.paces = defaultdict(list), defaultdict(list), defaultdict(list)
        self.day, self.by_name, self.land, self.stalls = defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list)
        for s in sessions:
            ps = bl.passes(s["obs"])
            if len(ps) >= 2:                                             # 這個診次幾點到幾點在看診、其中哪幾段是停滯
                gaps = [(int(mod(a[0])), int(mod(b[0]))) for a, b in zip(ps, ps[1:]) if md.minutes(b[0], a[0]) >= fl.STALL_MIN]
                for key in ("全院", s["section"], s["doc"]):
                    self.stalls[(key, s["time_flag"])].append((s["clinic_date"], int(mod(ps[0][0])), int(mod(ps[-1][0])), gaps))
            real = [p_[1] for p_ in ps if p_[3]]
            if len(real) >= 5:                                           # 這個診次燈號停過哪些號碼
                info = (s["clinic_date"], real[0], real[-1], real)
                for key in ("全院", s["section"], s["doc"]):
                    self.land[(key, s["time_flag"])].append(info)
            r, tot = reach_times(s)
            if len(r) > 1:
                self.by_doc[(s["doc"], s["time_flag"])].append((s["clinic_date"], r, tot))
                self.by_sec[(s["section"], s["time_flag"])].append((s["clinic_date"], r, tot))
            if s["pace"] is not None:
                self.paces[s["doc"]].append((s["clinic_date"], s["pace"]))
            self.day[(s["clinic_date"], s["time_flag"])].append(s)
            for name in {o["doctor"] for o in s["obs"]}:
                self.by_name[(s["clinic_date"], name)].append(s)
        self.res, self.res_all = {}, {}
        self.c_past, self.c_sec, self.c_rate, self.c_grid, self.c_res, self.c_tl, self.c_wmed, self.c_land = {}, {}, {}, {}, {}, {}, {}, {}
        self.c_stall, self.c_stcum = {}, {}

    # ----- 共用的小查詢

    def tl(self, q):
        """診次的時間軸：(紀錄時間, 燈號前進的時間, 前進到幾號, 真叫號的時間, 真叫號的號碼)。"""
        v = self.c_tl.get(q["id"])
        if v is None:
            ps = bl.passes(q["obs"])
            real = [p for p in ps if p[3]]
            v = self.c_tl[q["id"]] = ([o["ts"] for o in q["obs"]], [p[0] for p in ps], [p[1] for p in ps],
                                      [p[0] for p in real], [p[1] for p in real])
        return v

    def rate(self, doc, date):
        """這位醫師當天以前各診次速度的平均（分鐘／號）；沒有歷史回 None。"""
        k = (doc, date)
        if k not in self.c_rate:
            v = [p for d, p in self.paces.get(doc, ()) if d < date]
            self.c_rate[k] = sum(v) / len(v) if v else None
        return self.c_rate[k]

    # ----- 時刻表

    def sched(self, s, x, o, c, n, tc):
        import numpy as np
        date, flag, now, tot = s["clinic_date"], s["time_flag"], mod(x["t"]), o["tot"]
        k = ((s["section"], o["doctor"]), flag, date)
        if k not in self.c_past:
            self.c_past[k] = [(r, t_) for d, r, t_ in self.by_doc.get(k[:2], ()) if d < date]
        past = self.c_past[k]
        vn = [r[n] for r, _ in past if len(r) > n]
        vc = [r[c] for r, _ in past if len(r) > c]
        lag = mod(tc) - st.median(vc) if vc else NAN
        fd, fw = [], []                               # 依進度比例對齊：過去的診次最末號不同，換算成同樣的比例
        for r, ti in past:
            ni, ci = max(1, round(n * ti / tot)), max(1, round(c * ti / tot))
            if len(r) > ni:
                fd.append(r[ni] - r[ci])
                fw.append(r[ni])
        f = {"sch_n": len(vn), "sch_wait": med(vn) - now, "sch_lag": lag, "sch_eta": med(vn) + lag - now,
             "sch_dur": med([r[n] - r[c] for r, _ in past if len(r) > n]),
             "sch_sd": st.pstdev(vn) if len(vn) > 1 else NAN, "schf_dur": med(fd), "schf_wait": med(fw) - now}
        k = ((s["section"], flag), date)              # 整個科別（所有醫師）的時刻表
        if k not in self.c_sec:
            rows = [r for d, r, _ in self.by_sec.get(k[0], ()) if d < date]
            if rows:
                M = np.full((len(rows), max(map(len, rows))), np.nan)
                for i, r in enumerate(rows):
                    M[i, :len(r)] = r
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")                      # 整欄都是空的（第 0 欄）會警告
                    self.c_sec[k] = (np.nanmedian(M, axis=0).tolist(), (~np.isnan(M)).sum(0).tolist())
            else:
                self.c_sec[k] = ([], [])
        sm, sn = self.c_sec[k]
        ok = len(sm) > n and sn[n] > 0
        f.update(ssch_n=sn[n] if ok else 0, ssch_wait=sm[n] - now if ok else NAN, ssch_dur=sm[n] - sm[c] if ok else NAN)
        return f

    # ----- 同醫師另一診

    def other(self, s, x, o):
        t, name = x["t"], o["doctor"]
        f = dict.fromkeys(GROUPS["同醫師另一診"], NAN)
        f["oth_exists"] = 0.0
        if not name or name in GENERIC:
            return f
        best = None
        for q in self.by_name.get((s["clinic_date"], name), ()):
            if q["id"] == s["id"] or q["time_flag"] == s["time_flag"] or q["first_seen"] > t:
                continue
            ots = self.tl(q)[0]
            io = bisect_right(ots, t) - 1
            if io >= 0 and q["obs"][io]["doctor"] == name and (best is None or ots[io] > best[2]):
                best = (q, io, ots[io])
        if best is None:
            return f
        q, io, last = best
        _, pts, his, _, _ = self.tl(q)
        oq, ip = q["obs"][io], bisect_right(pts, t) - 1
        f.update(oth_exists=1.0, oth_wait=oq["wait"] if oq["wait"] is not None else NAN, oth_since=md.minutes(t, last))
        if oq["tot"]:
            f["oth_left"] = max(oq["tot"] - (his[ip] if ip >= 0 else 0), 0)
        if ip >= 0:
            f["oth_last_rel"] = mod(pts[ip]) - fl.OPENS[s["time_flag"]]
        return f

    # ----- 其他診間

    def grid(self, date, flag):
        """(date, flag) 這個午別每 GRID 分鐘的全院彙總，以及每個診次自己貢獻了多少（查詢時要扣掉自己）。"""
        k = (date, flag)
        if k in self.c_grid:
            return self.c_grid[k]
        J = 24 * 60 // GRID
        tot = {n: [0.0] * J for n in ("lr", "lrn", "st", "act", "w")}
        sec, own = defaultdict(lambda: ([0.0] * J, [0] * J)), {}
        for q in self.day.get(k, ()):
            day0 = q["first_seen"].replace(hour=0, minute=0, second=0, microsecond=0)     # 跟紀錄用同一個時區
            ots, pts, his, rts, rhis = self.tl(q)
            mine = own.setdefault(q["id"], {})
            for j in range(math.ceil(mod(q["first_seen"]) / GRID), int(mod(q["last_seen"]) // GRID) + 1):
                g = day0 + timedelta(minutes=j * GRID)
                io = bisect_right(ots, g) - 1
                if io < 0:
                    continue
                o = q["obs"][io]
                lr, stalled, active, ir = None, 0, 0, bisect_right(rts, g) - 1
                if ir >= 0 and o["tot"]:
                    ip = bisect_right(pts, g) - 1
                    if his[ip] < o["tot"]:                               # 已經開始、正常號還沒叫完
                        active, stalled = 1, int(md.minutes(g, pts[ip]) >= fl.STALL_MIN)
                    el, adv = md.minutes(g, rts[0]), rhis[ir] - rhis[0]
                    rate = self.rate((q["section"], o["doctor"]), date)
                    if adv >= 3 and el >= 20 and rate:                   # 今天的速度 ÷ 這位醫師平常的速度，取對數
                        lr = math.log(el / bl.curve_sum(self.m, rhis[0], rhis[ir], o["tot"]) / rate)
                        lr = max(-1.5, min(1.5, lr))
                mine[j] = (lr, stalled, active, o["wait"] or 0)
                if lr is not None:
                    tot["lr"][j] += lr
                    tot["lrn"][j] += 1
                    sec[q["section"]][0][j] += lr
                    sec[q["section"]][1][j] += 1
                tot["st"][j] += stalled
                tot["act"][j] += active
                tot["w"][j] += o["wait"] or 0
        self.c_grid[k] = (tot, dict(sec), own)
        return self.c_grid[k]

    def cross(self, s, x):
        date, flag, j = s["clinic_date"], s["time_flag"], int(mod(x["t"]) // GRID)       # 最近一個不晚於發問時間的彙總
        tot, sec, own = self.grid(date, flag)
        lr, stalled, active, _ = own.get(s["id"], {}).get(j, (None, 0, 0, 0))
        n = tot["lrn"][j] - (lr is not None)
        ss, sc = sec.get(s["section"], ([0.0] * (j + 1), [0] * (j + 1)))
        sn = sc[j] - (lr is not None)
        act = tot["act"][j] - active
        k = (date, flag, j)
        if k not in self.c_wmed:                                         # 過去各天同一時刻的全院待看人數
            v = [self.grid(d, flag)[0]["w"][j] for d in sorted({d for d, f_ in self.day if f_ == flag and d < date})]
            self.c_wmed[k] = st.median(v) if v else None
        return {"x_hosp_ratio": (tot["lr"][j] - (lr or 0.0)) / n if n >= 5 else NAN,
                "x_sec_ratio": (ss[j] - (lr or 0.0)) / sn if sn >= 1 else NAN, "x_sec_n": sn,
                "x_stalled": (tot["st"][j] - stalled) / act if act >= 5 else NAN,
                "x_waitratio": tot["w"][j] / self.c_wmed[k] if self.c_wmed[k] else NAN}

    # ----- 逐號叫號機率

    def land_tab(self, key, date):
        """(停在第 i 號的診次數, 經過第 i 號的診次數)，只算當天以前的診次。"""
        k = (key, date)
        if k not in self.c_land:
            num, den = [], []
            for d, lo, hi, nums in self.land.get(key, ()):
                if d < date:
                    if hi >= len(den):
                        num.extend([0] * (hi + 1 - len(num)))
                        den.extend([0] * (hi + 1 - len(den)))
                    for i in range(lo, hi + 1):
                        den[i] += 1
                    for i in nums:
                        num[i] += 1
            self.c_land[k] = (num, den)
        return self.c_land[k]

    def calls(self, s, o, c, n):
        """從第 c 號走到第 n 號預計要叫幾次號：中間每一號被叫到的機率加總，再加上走到 n 的那一次。"""
        flag, date = s["time_flag"], s["clinic_date"]
        (an, ad), (sn, sd), (dn, dd) = (self.land_tab((key, flag), date) for key in ("全院", s["section"], (s["section"], o["doctor"])))
        ea = es = ed = 1.0
        for i in range(c + 1, n):
            pa = an[i] / ad[i] if i < len(ad) and ad[i] >= PC_MIN else PC_PRIOR
            ps = ((sn[i] if i < len(sn) else 0) + PC_SEC_M * pa) / ((sd[i] if i < len(sd) else 0) + PC_SEC_M)
            ea, es = ea + pa, es + ps
            ed += ((dn[i] if i < len(dn) else 0) + PC_DOC_M * ps) / ((dd[i] if i < len(dd) else 0) + PC_DOC_M)
        return {"pc_all": ea, "pc_sec": es, "pc_doc": ed, "pc_per_k": ed / (n - c)}

    # ----- 停滯的時刻習慣

    def stall_prof(self, key, date):
        """每分鐘一格的 (正在停滯的診次數, 看診中的診次數)，只算當天以前的診次。"""
        import numpy as np
        k = (key, date)
        if k not in self.c_stall:
            num, den = np.zeros(1440), np.zeros(1440)
            for d, a0, a1, gaps in self.stalls.get(key, ()):
                if d < date:
                    den[a0:a1] += 1
                    for g0, g1 in gaps:
                        num[g0:g1] += 1
            self.c_stall[k] = (num, den)
        return self.c_stall[k]

    def stall_habit(self, s, x, o):
        """從現在到基準線預計輪到的時刻之間，預期會有幾分鐘在停滯（全院、同科、這位醫師；資料少的往上一層靠）。"""
        import numpy as np
        flag, date = s["time_flag"], s["clinic_date"]
        k = (s["section"], o["doctor"], flag, date)
        if k not in self.c_stcum:
            (an, ad), (sn, sd), (dn, dd) = (self.stall_prof((key, flag), date) for key in ("全院", s["section"], (s["section"], o["doctor"])))
            pa = np.where(ad >= ST_MIN, an / np.maximum(ad, 1), ST_PRIOR)
            ps = (sn + ST_SEC_M * pa) / (sd + ST_SEC_M)
            pd = (dn + ST_DOC_M * ps) / (dd + ST_DOC_M)
            self.c_stcum[k] = tuple(np.concatenate([[0.0], np.cumsum(p_)]).tolist() for p_ in (pa, ps, pd))
        ca, cs, cd = self.c_stcum[k]
        now = int(mod(x["t"]))
        h = int(min(max(bl.predict("醫師＋進度", x), 1), ST_HORIZON))
        end, e30 = min(now + h, 1440), min(now + 30, 1440)
        return {"st_all": ca[end] - ca[now], "st_sec": cs[end] - cs[now], "st_doc": cd[end] - cd[now],
                "st_doc_30": cd[e30] - cd[now], "st_doc_frac": (cd[end] - cd[now]) / h}

    # ----- 醫師過去的誤差

    def set_resid(self, rows):
        """rows = [(醫師鍵, 還差幾號的分組, 日期, log(實際 ÷ 基準線預測))]。"""
        by, by_all = defaultdict(list), defaultdict(list)
        for key, b, d, v in rows:
            by[(key, b)].append((d, v))
            by_all[key].append((d, v))
        for src, dst in ((by, self.res), (by_all, self.res_all)):
            for k, v in src.items():
                v.sort()
                dst[k] = ([d for d, _ in v], [x for _, x in v])

    def resid(self, key, bucket, date):
        k = (key, bucket, date)
        if k not in self.c_res:
            ds, vs = self.res.get((key, bucket), ((), ()))
            a = vs[:bisect_left(ds, date)]
            ds, vs = self.res_all.get(key, ((), ()))
            b = vs[:bisect_left(ds, date)]
            m = st.median(a) if len(a) >= MIN_RES else NAN
            self.c_res[k] = [m, st.median(b) if len(b) >= MIN_RES else NAN,
                             st.median(abs(v - m) for v in a) if len(a) >= MIN_RES else NAN, float(len(a))]
        return self.c_res[k]

    # ----- 一題的全部新特徵

    def feats(self, s, P, x):
        """順序同 DIRECT（DERIVED 那幾個在 build 裡搭配 model.py 的特徵算）。"""
        t = x["t"]
        ip = bisect_right(P["pts"], t) - 1
        o = s["obs"][bisect_right(P["ots"], t) - 1]
        c = P["his"][ip]
        f = self.sched(s, x, o, c, c + x["k"], P["pts"][ip])
        f.update(self.other(s, x, o))
        f.update(self.cross(s, x))
        f.update(zip(GROUPS["醫師過去的誤差"], self.resid((s["section"], o["doctor"]), x["bucket"], s["clinic_date"])))
        f.update(self.calls(s, o, c, c + x["k"]))
        f.update(self.stall_habit(s, x, o))
        f["skipped_sofar"] = (c - P["his"][0]) - ip                      # 開診到現在前進的號數 − 叫號次數
        return [float(f[n]) for n in DIRECT]

    def truncated(self, date, t, own):
        """假想的世界：當天所有診次都只看得到 t 以前的紀錄（own 是已經處理好的本診次）。洩漏檢查用。"""
        e = copy.copy(self)
        e.c_tl, e.c_wmed = {}, {}
        e.c_grid = {k: v for k, v in self.c_grid.items() if k[0] != date}
        e.day, e.by_name = dict(self.day), dict(self.by_name)
        for k in [k for k in self.by_name if k[0] == date]:
            del e.by_name[k]
        for flag in ("A", "P"):
            out = []
            for q in self.day.get((date, flag), ()):
                if q["id"] == own["id"]:
                    q2 = own
                else:
                    obs = [o for o in q["obs"] if o["ts"] <= t]
                    if not obs or q["first_seen"] > t:
                        continue
                    q2 = dict(q, obs=obs, last_seen=min(q["last_seen"], t))
                out.append(q2)
                for name in {o["doctor"] for o in q2["obs"]}:
                    e.by_name.setdefault((date, name), []).append(q2)
            e.day[(date, flag)] = out
        return e


def oracle(s, P, x):
    """用了未來紀錄的量，順序同 ORACLE + CAUSE：前面還會叫幾次號、當天真實速度、到答案之間 ≥20 分鐘的間隔還剩幾分鐘、
    中間有沒有一次連跳 ≥BIG_JUMP 號、第 N 號是不是被「超過最末號」那一跳越過的（等於沒有真的被叫到）。"""
    t, pts, his = x["t"], P["pts"], P["his"]
    ip = bisect_right(pts, t) - 1
    j = ip + x["ncalls"]
    stall = sum(md.minutes(pts[i + 1], max(pts[i], t))                   # 第一段只算發問之後還剩的部分
                for i in range(ip, j) if md.minutes(pts[i + 1], pts[i]) >= fl.STALL_MIN)
    tot_j = s["obs"][bisect_right(P["ots"], pts[j]) - 1]["tot"]
    return [float(x["ncalls"]), x["true"] if x["true"] is not None else NAN, float(stall),
            float(any(his[i + 1] - his[i] >= BIG_JUMP for i in range(ip, j))), float(bool(tot_j) and his[j] > tot_j)]


def leak_check(r, by_id, ex, n=LEAK_CHECKS):
    """抽 n 題：把當天「所有診次」在發問時間之後的紀錄拿掉，新特徵必須一模一樣。"""
    rng = random.Random(0)
    post = [x for x in r["test"] + r["cal"] if x["bucket"] != "開診前"]
    for x in rng.sample(post, min(n, len(post))):
        s = by_id[x["sid"]]
        want = ex.feats(s, md.prep(s), x)
        past = [o for o in s["obs"] if o["ts"] <= x["t"]]
        fake = dict(past[-1], ts=x["t"] + timedelta(hours=9), cur=10 ** 6)
        s2 = dict(s, obs=past + [fake], last_seen=min(s["last_seen"], x["t"]))
        xs, _ = bl.make_samples(s2, r["m"], r["g"], lambda *_: x["d"])
        x2 = next(q for q in xs if q["t"] == x["t"] and q["k"] == x["k"] and q["bucket"] != "開診前")
        got = ex.truncated(s["clinic_date"], x["t"], s2).feats(s2, md.prep(s2), x2)
        bad = [n_ for n_, a, b in zip(DIRECT, want, got) if not (a == b or (a != a and b != b))]
        if bad:
            raise SystemExit(f"新特徵用到了未來的資訊：{bad}（診次 {x['sid']}，{x['t']}）")
    return min(n, len(post))


# ---------- 準備資料 ----------

def build(path, cache):
    """回傳 dict：F（特徵＋未來資訊）、names、y 和每一題的診次、日期、分組、醫師、科別。有快取就直接讀。"""
    import numpy as np
    if os.path.exists(cache) and os.path.getmtime(cache) > max(os.path.getmtime(path), os.path.getmtime(__file__)):
        return dict(np.load(cache))
    t0 = time.time()
    r = bl.run(path)
    by_id = {s["id"]: s for s in r["sessions"]}
    hist = md.make_history(r["sessions"])
    notices = defaultdict(list)
    for sid, ts, txt in sqlite3.connect(path).execute("SELECT session_id, ts, notice FROM notice_changes ORDER BY session_id, ts"):
        notices[sid].append((datetime.fromisoformat(ts), txt or ""))
    sec_id = {c: i for i, c in enumerate(sorted({s["section"] for s in r["sessions"]}))}
    md.leak_check(r, by_id, hist, notices, sec_id)
    post = lambda xs: [x for x in xs if x["bucket"] != "開診前"]
    rows = [(x, False) for x in post(r["cal"])] + [(x, True) for x in post(r["test"])]
    preps = {sid: md.prep(s) for sid, s in by_id.items() if any(p[3] for p in bl.passes(s["obs"]))}
    doc_of = lambda x: by_id[x["sid"]]["obs"][bisect_right(preps[x["sid"]]["ots"], x["t"]) - 1]["doctor"]

    ex = Extra(r["sessions"], r["m"])
    ex.set_resid([((by_id[x["sid"]]["section"], doc_of(x)), x["bucket"], by_id[x["sid"]]["clinic_date"],
                   math.log(max(x["actual"], 0.5) / bl.predict("醫師＋進度", x))) for x, _ in rows])
    n_leak = leak_check(r, by_id, ex)
    print(f"洩漏檢查：抽 {n_leak} 題，把當天所有診次的未來紀錄拿掉後，新特徵完全相同。（{time.time() - t0:.0f} 秒）")

    ix = {n: i for i, n in enumerate(md.NAMES)}
    F, meta = [], defaultdict(list)
    for i, (x, is_test) in enumerate(rows):
        s, P = by_id[x["sid"]], preps[x["sid"]]
        base = md.features(s, P, x, hist, notices, sec_id)
        f = dict(zip(DIRECT, ex.feats(s, P, x)))
        f.update(pc_time=f["pc_doc"] * base[ix["hist_gap"]], arr30=base[ix["dwait30"]] + base[ix["calls30"]],
                 tot_over_hist=base[ix["tot"]] / base[ix["hist_tot"]] if base[ix["hist_tot"]] else NAN)
        F.append(base + [f[n] for n in NEW] + oracle(s, P, x))
        doctor = doc_of(x)
        for k, v in (("y", x["actual"]), ("sid", x["sid"]), ("date", s["clinic_date"]), ("bucket", x["bucket"]),
                     ("doc", f"{s['section']}|{doctor}"), ("sec_name", s["section_name"] or s["section"]),
                     ("generic", doctor in GENERIC), ("is_test", is_test)):
            meta[k].append(v)
        if i % 100_000 == 0:
            print(f"  特徵 {i}/{len(rows)} 題（{time.time() - t0:.0f} 秒）")
    D = {"F": np.array(F, dtype=float), "names": np.array(md.NAMES + NEW + ORACLE + CAUSE), **{k: np.array(v) for k, v in meta.items()}}
    np.savez(cache, **D)
    print(f"特徵 {D['F'].shape[1]} 欄 × {len(rows)} 題，已存到 {cache}（{time.time() - t0:.0f} 秒）")
    return D


# ---------- 報告 ----------

def boot(ea, eb, sid, n=BOOT):
    """平均絕對誤差 b 比 a 差幾 %，以及 95% 信賴區間。成對比較，以診次為單位重抽（同一診次的題目彼此相關）。"""
    import numpy as np
    _, inv = np.unique(sid, return_inverse=True)
    sa, sb = np.bincount(inv, ea), np.bincount(inv, eb)
    idx = np.random.default_rng(0).integers(0, len(sa), size=(n, len(sa)))
    lo, hi = np.percentile(sb[idx].sum(1) / sa[idx].sum(1) - 1, [2.5, 97.5])
    return f"{100 * (sb.sum() / sa.sum() - 1):+.1f}%（{100 * lo:+.1f}% 到 {100 * hi:+.1f}%）"


def report(D, trials, fast, only6=False, group=None):
    import numpy as np
    from scipy.stats import spearmanr
    T0 = time.time()
    F, y, names = D["F"], D["y"], [str(n) for n in D["names"]]
    col = {n: i for i, n in enumerate(names)}
    date, sid, bucket, doc, generic, is_test = D["date"], D["sid"], D["bucket"], D["doc"], D["generic"], D["is_test"]
    keep = np.ones(len(y), bool)
    if fast:                                           # 試跑：整個診次一起抽，才不會把同一個診次拆開
        keep = np.isin(sid, np.random.default_rng(0).choice(np.unique(sid), len(np.unique(sid)) // 20, replace=False))
    cal_days = sorted(set(date[~is_test]))
    in_val = np.isin(date, cal_days[-md.VAL_DAYS:])
    tr, va, te = np.flatnonzero(keep & ~is_test & ~in_val), np.flatnonzero(keep & ~is_test & in_val), np.flatnonzero(keep & is_test)
    cal = np.concatenate([tr, va])
    BASE, ALL = list(md.NAMES), list(md.NAMES + NEW)
    BK = [b[2] for b in bl.BUCKETS]
    seeds = SEEDS[:1] if fast else SEEDS
    print(f"訓練期 {cal_days[0]} 到 {cal_days[-md.VAL_DAYS - 1]}（{len(tr)} 題）；驗證期 {cal_days[-md.VAL_DAYS]} 到 {cal_days[-1]}"
          f"（{len(va)} 題）；測試期 {min(date[is_test])} 起（{len(te)} 題）。")
    print(f"固定的超參數（model.py 搜尋的結果）：{BEST}")

    def fit(cols, seed=0, params=BEST, rows=tr):
        """用 rows 訓練 P50，驗證期提早停止。回傳 (迭代次數, 驗證期的預測)。"""
        idx, f = [col[c] for c in cols], (np.log if params["log_target"] else (lambda v: v))
        m = md.make_model(params, 0.5, seed, md.MAX_ITER, [cols.index("sec")] if "sec" in cols else None,
                          early_stopping=True, scoring="loss", n_iter_no_change=md.PATIENCE, tol=0.0)
        Xv = F[np.ix_(va, idx)]
        m.fit(F[np.ix_(rows, idx)], f(y[rows]), X_val=Xv, y_val=f(y[va]))
        it = max(1, int(np.argmax(m.validation_score_)))
        for i, p in enumerate(m.staged_predict(Xv), 1):
            if i == it:
                break
        return it, (np.exp(p) if params["log_target"] else p)

    def final(cols, it, seed=0, params=BEST, q=0.5, rows=cal, on=te):
        idx = [col[c] for c in cols]
        return md.fit_predict(params, q, seed, it, [cols.index("sec")] if "sec" in cols else None,
                              F[np.ix_(rows, idx)], y[rows], F[np.ix_(on, idx)])[0]

    yv, yt = y[va], y[te]
    ref_runs = [fit(BASE, s) for s in seeds]
    ref_it, ref_p = ref_runs[0]
    ref_e = np.abs(ref_p - yv)
    ref_mae = float(np.mean([md.metrics(yv, p)[0] for _, p in ref_runs]))

    def supplement():
        fl.section("6. 補充：每天重訓；停滯的影響")
        it_all = fit(ALL, 0)[0]
        once = {"參考模型": final(BASE, ref_it), "＋全部新資訊": final(ALL, it_all)}
        dts, roll = sorted(set(date[te])), {}
        for label, cs, n_it in (("參考模型", BASE, ref_it), ("＋全部新資訊", ALL, it_all)):
            roll[label] = np.empty(len(te))
            for d in dts:                               # 這一天的題目，用這一天以前的全部資料（含較早的測試日）重訓
                roll[label][date[te] == d] = final(cs, n_it, rows=np.concatenate([cal, te[date[te] < d]]), on=te[date[te] == d])
            print(f"  …{label} 每天重訓完成（{time.time() - T0:.0f} 秒）")
        body = []
        for label in once:
            for kind, p in (("只訓練一次", once[label]), ("每天重訓", roll[label])):
                m_ = md.metrics(yt, p)
                body.append([f"{label}，{kind}", f"{m_[0]:.2f}", f"{m_[1]:.2f}", fl.pc(m_[2])]
                            + [f"{np.abs(p - yt)[date[te] == d].mean():.1f}" for d in dts])
        fl.table(["測試期", "平均絕對誤差", "絕對誤差中位", "±10 分內"] + [d[5:] for d in dts], body)
        for label in once:
            print(f"  {label}：每天重訓比只訓練一次 {boot(np.abs(once[label] - yt), np.abs(roll[label] - yt), sid[te])}")
        print("  第一個測試日兩種做法的訓練資料一樣，差別只會出現在後面幾天。")

        print("\n  誤差從哪裡來（驗證期，參考模型）：依發問到輪到之間發生了什麼事分類。一題只算進最前面符合的那一類")
        stall, big, end = (F[va, col[c]] > 0 for c in ("o_stall", "c_bigjump", "c_endjump"))
        cats = (("遇到停滯（≥20 分鐘的叫號間隔）", stall), (f"沒停滯，但有一次連跳 ≥{BIG_JUMP} 號", ~stall & big),
                ("都沒有，但第 N 號是被「超過最末號」那一跳越過的", ~stall & ~big & end), ("以上都沒有", ~stall & ~big & ~end))
        fl.table(["發生了什麼事", "占題數", "占全部絕對誤差", "絕對誤差中位", "±10 分內", "低估比例"],
                 [[label, fl.pc(float(m_.mean())), fl.pc(float(ref_e[m_].sum() / ref_e.sum())), f"{np.median(ref_e[m_]):.1f}",
                   fl.pc(float(np.mean(ref_e[m_] <= 10))), fl.pc(float(np.mean(ref_p[m_] < yv[m_])))] for label, m_ in cats if m_.any()])
        body = []
        for b in BK:
            m_ = bucket[va] == b
            cell = lambda mm: [f"{np.median(ref_e[mm]):.1f}", fl.pc(float(np.mean(ref_e[mm] <= 10)))] if mm.any() else ["—", "—"]
            body.append([b, fl.pc(float(np.mean(stall[m_])))] + cell(m_ & ~stall) + cell(m_ & stall))
        fl.table(["還差幾號", "遇到停滯的比例", "沒遇到：絕對誤差中位", "±10 分內", "有遇到：絕對誤差中位", "±10 分內"], body)

        print("\n  那些事能不能事先看出來：用 64 個特徵訓練分類器，在驗證期評分。AUC 0.5 = 跟亂猜一樣，1 = 完全看得出來")
        print("  「前一成」= 模型認為最可能發生的那 10% 的題目，實際發生的比例；跟「整體」那一欄比才知道有沒有用。")
        from sklearn.ensemble import HistGradientBoostingClassifier
        from sklearn.metrics import roc_auc_score
        idx, since, body = [col[c] for c in BASE], F[va, col["since"]], []
        for label, c, sub in (("停滯", "o_stall", None), ("停滯，只看發問時燈號才剛動過（10 分鐘內）的題目", "o_stall", since < 10),
                              ("大跳號", "c_bigjump", None)):
            clf = HistGradientBoostingClassifier(learning_rate=0.05, max_leaf_nodes=31, min_samples_leaf=50, max_iter=300,
                                                 early_stopping=True, random_state=0, categorical_features=[BASE.index("sec")])
            clf.fit(F[np.ix_(tr, idx)], F[tr, col[c]] > 0)
            pr, hit = clf.predict_proba(F[np.ix_(va, idx)])[:, 1], F[va, col[c]] > 0
            for b in BK:
                m_ = (bucket[va] == b) & (sub if sub is not None else True)
                if m_.sum() < 200 or hit[m_].all() or not hit[m_].any():
                    continue
                top = pr[m_] >= np.quantile(pr[m_], 0.9)
                body.append([label, b, int(m_.sum()), fl.pc(float(hit[m_].mean())), f"{roc_auc_score(hit[m_], pr[m_]):.2f}",
                             fl.pc(float(hit[m_][top].mean()))])
            print(f"  …{label}（{time.time() - T0:.0f} 秒）")
        fl.table(["要預測的事", "還差幾號", "題數", "整體發生比例", "AUC", "前一成的發生比例"], body)

        print("\n  點預測該報哪個數字：各分位數的預測落在實際 ±10 分鐘內的比例。每一組用驗證期挑最好的分位數，到測試期確認")
        qs = (0.25, 0.3, 0.35, 0.4, 0.45)
        pv = {0.5: ref_p, **{q: final(BASE, ref_it, q=q, rows=tr, on=va) for q in qs}}
        hit = lambda p_, y_, m_: float(np.mean(np.abs(p_ - y_)[m_] <= 10))
        pick = {b: max(sorted(pv), key=lambda q: hit(pv[q], yv, bucket[va] == b)) for b in BK}
        pt = {q: once["參考模型"] if q == 0.5 else final(BASE, ref_it, q=q) for q in set(pick.values())}
        mixed = np.select([bucket[te] == b for b in BK], [pt[pick[b]] for b in BK])
        body = [[b] + [fl.pc(hit(pv[q], yv, bucket[va] == b)) for q in sorted(pv)]
                + [f"P{100 * pick[b]:.0f}", fl.pc(hit(once["參考模型"], yt, bucket[te] == b)), fl.pc(hit(mixed, yt, bucket[te] == b)),
                   f"{np.abs(once['參考模型'] - yt)[bucket[te] == b].mean():.1f} → {np.abs(mixed - yt)[bucket[te] == b].mean():.1f}"] for b in BK]
        every = np.ones(len(te), bool)
        body.append(["全部"] + [fl.pc(hit(pv[q], yv, np.ones(len(va), bool))) for q in sorted(pv)]
                    + ["", fl.pc(hit(once["參考模型"], yt, every)), fl.pc(hit(mixed, yt, every)),
                       f"{np.abs(once['參考模型'] - yt).mean():.1f} → {np.abs(mixed - yt).mean():.1f}"])
        fl.table(["還差幾號"] + [f"驗證期 P{100 * q:.0f}" for q in sorted(pv)] + ["挑哪個", "測試期 報中位數", "測試期 報挑出來的", "測試期 平均絕對誤差"], body)
        print("  報比中位數低的分位數，代價是平均絕對誤差變大，而且過半的時候實際會比報的數字久。")

    def line(label, runs, vs=ref_e):
        """一個設定在驗證期的一列：各種子的平均、最好最差、依分組的 ±10 分內、跟參考模型的差距。"""
        sc = [md.metrics(yv, p) for _, p in runs]
        p0 = runs[0][1]
        w10 = [fl.pc(float(np.mean(np.abs(p0 - yv)[bucket[va] == b] <= 10))) for b in BK]
        mae = [s[0] for s in sc]
        print(f"  …{label}：{np.mean(mae):.2f}（{time.time() - T0:.0f} 秒）")
        return [label, f"{np.mean(mae):.2f}", f"{min(mae):.2f}–{max(mae):.2f}", f"{np.mean([s[1] for s in sc]):.2f}",
                fl.pc(float(np.mean([s[2] for s in sc])))] + w10 + ["—" if vs is None else boot(vs, np.abs(p0 - yv), sid[va])]

    HEAD = ["設定", "平均絕對誤差", "各種子", "絕對誤差中位", "±10 分內"] + [f"{b} ±10" for b in BK] + ["比參考模型（95% 區間）"]
    if only6:
        return supplement()
    if group:                                          # 只比一組新資訊
        fl.table(HEAD, [line("參考模型（64 個特徵）", ref_runs, None),
                        line(f"＋{group}（{len(GROUPS[group])} 個）", [fit(BASE + list(GROUPS[group]), s) for s in seeds])])
        return

    # ---- 1. 依醫師、科別、等待長度分開看
    fl.section("1. 參考模型（64 個特徵）在驗證期的誤差，分開看")
    mult = {b: float(np.median(y[tr][bucket[tr] == b] / F[tr, col["base_pred"]][bucket[tr] == b])) for b in BK}
    base_p = F[va, col["base_pred"]] * np.array([mult[b] for b in bucket[va]])
    fl.table(HEAD, [["基準線（醫師歷史速度＋進度）"] + [f"{md.metrics(yv, base_p)[0]:.2f}", "", f"{md.metrics(yv, base_p)[1]:.2f}",
                                              fl.pc(md.metrics(yv, base_p)[2])]
                    + [fl.pc(float(np.mean(np.abs(base_p - yv)[bucket[va] == b] <= 10))) for b in BK] + [""],
                    line("參考模型", ref_runs, None)])
    print(f"  （model.py 的報告：基準線 23.50、調校後 20.97。對得上才代表這支腳本的資料和設定跟它一樣。）")

    print("\n  1a. 不具名醫師的診間（醫師欄是「不指定醫師」等）")
    g = generic[va]
    row = lambda label, m_: [label, int(m_.sum()), fl.share(int(m_.sum()), len(yv)), f"{np.abs(base_p - yv)[m_].mean():.2f}",
                             f"{ref_e[m_].mean():.2f}", f"{np.median(ref_e[m_]):.2f}", fl.pc(float(np.mean(ref_e[m_] <= 10)))]
    fl.table(["", "題數", "占比", "基準線 平均絕對誤差", "模型 平均絕對誤差", "模型 絕對誤差中位", "模型 ±10 分內"],
             [row("全部", g | ~g), row("具名醫師", ~g), row("不具名", g)])
    named = fit(BASE, 0, rows=tr[~generic[tr]])[1]
    no22 = fit(BASE, 0, rows=tr[date[tr] != cal_days[0]])[1]
    print(f"  訓練時也拿掉不具名的診間：具名醫師那部分的平均絕對誤差 {ref_e[~g].mean():.2f} → {np.abs(named - yv)[~g].mean():.2f}")
    print(f"  訓練時拿掉第一天（{cal_days[0]}，只有半天）：全部題目 {ref_e.mean():.2f} → {np.abs(no22 - yv).mean():.2f}")

    print("\n  1b. 依「模型預測還要多久」分（使用者看到的是這個數字，不是還差幾號）")
    body = []
    for lo, hi in ((0, 10), (10, 20), (20, 40), (40, 80), (80, 160), (160, 9999)):
        m_ = (ref_p >= lo) & (ref_p < hi)
        if m_.sum():
            body.append([f"{lo}–{hi} 分" if hi < 9999 else f"{lo} 分以上", int(m_.sum()), f"{np.median(yv[m_]):.0f}",
                         f"{np.median(ref_e[m_]):.1f}", fl.pc(float(np.mean(ref_e[m_] <= 5))), fl.pc(float(np.mean(ref_e[m_] <= 10))),
                         fl.pc(float(np.median(ref_e[m_] / yv[m_]))), fl.pc(float(np.mean(yv[m_] < ref_p[m_] / 2)))])
    fl.table(["預測", "題數", "實際等待中位", "絕對誤差中位", "±5 分內", "±10 分內", "相對誤差中位", "實際不到預測的一半"], body)

    # 難度：每一題的絕對誤差 ÷ 同分組全體的平均絕對誤差，再取平均。1 = 跟平均一樣難估，越小越好估
    def difficulty(err, rows):
        scale = {b: err[bucket[rows] == b].mean() for b in BK}
        rel = err / np.array([scale[b] for b in bucket[rows]])
        keys, inv = np.unique(doc[rows], return_inverse=True)
        n = np.bincount(inv)
        return {k: v for k, v, c in zip(keys, np.bincount(inv, rel) / n, n) if c >= MIN_Q}, rel

    print("\n  1c. 依科別（驗證期至少 3,000 題；難度 1 = 跟全院平均一樣難估）")
    dv, rel_v = difficulty(ref_e, va)
    secs = []
    for name in np.unique(D["sec_name"][va]):
        m_ = D["sec_name"][va] == name
        if m_.sum() >= (150 if fast else 3000):
            b_ = m_ & (bucket[va] == "差 8–12 號")
            secs.append((float(rel_v[m_].mean()), name, int(m_.sum()), f"{np.median(yv[b_]):.0f}" if b_.sum() else "—",
                         f"{np.median(ref_e[b_]):.1f}" if b_.sum() else "—", fl.pc(float(np.mean(ref_e[b_] <= 10))) if b_.sum() else "—"))
    secs.sort()
    fmt = lambda s_: [s_[1], s_[2], f"{s_[0]:.2f}", s_[3], s_[4], s_[5]]
    fl.table(["科別", "題數", "難度", "差 8–12 號 實際等待中位", "同 絕對誤差中位", "同 ±10 分內"],
             [fmt(s_) for s_ in secs] if len(secs) <= 16 else [fmt(s_) for s_ in secs[:8]] + [["…"] + [""] * 5] + [fmt(s_) for s_ in secs[-8:]])

    print("\n  1d. 「好估的醫師」是穩定的特性嗎：用驗證期的難度把醫師分三等份，到測試期（沒參與分組）看各份的誤差")
    ref_t = final(BASE, ref_it)
    ref_te = np.abs(ref_t - yt)
    dt, _ = difficulty(ref_te, te)
    both = sorted(set(dv) & set(dt))
    if len(both) >= 9:
        rho = spearmanr([dv[k] for k in both], [dt[k] for k in both])
        pace = {k: float(np.mean(F[va, col["d"]][doc[va] == k])) for k in both}
        rho_p = spearmanr([dv[k] for k in both], [pace[k] for k in both])
        print(f"  兩段期間都至少有 {MIN_Q} 題的醫師 {len(both)} 位。驗證期難度和測試期難度的等級相關 {rho.statistic:.2f}；"
              f"驗證期難度和醫師平常速度（分鐘／號）的等級相關 {rho_p.statistic:.2f}")
        order = sorted(both, key=dv.get)
        third, body = len(order) // 3, []
        for label, ks in (("最好估的三分之一", order[:third]), ("中間", order[third:2 * third]), ("最難估的三分之一", order[2 * third:]), ("全部醫師", None)):
            m_ = np.isin(doc[te], ks) if ks is not None else np.ones(len(te), bool)
            cells = [f"{np.median(ref_te[m_ & (bucket[te] == b)]):.1f} ({fl.pc(float(np.mean(ref_te[m_ & (bucket[te] == b)] <= 10)))})"
                     if (m_ & (bucket[te] == b)).sum() else "—" for b in BK]
            body.append([label, len(ks) if ks is not None else "", fl.share(int(m_.sum()), len(te)),
                         f"{np.median(F[te, col['d']][m_]):.2f}", f"{ref_te[m_].mean():.2f}"] + cells)
        fl.table(["依驗證期難度", "醫師數", "占測試題數", "醫師速度中位", "平均絕對誤差"] + [f"{b} 誤差中位(±10)" for b in BK], body)

    # ---- 2. 新資訊
    fl.section("2. 新資訊：加進參考模型重訓（驗證期）")
    cover = lambda n_: fl.pc(float(np.mean(~np.isnan(F[va, col[n_]]))))
    print("  各組在驗證期有值的比例：" + "、".join(f"{g_} {cover(v[1] if g_ != '同醫師另一診' else 'oth_left')}" for g_, v in GROUPS.items()
                                           if g_ not in ("逐號叫號機率", "停滯的時刻習慣", "雜項"))
          + f"；訓練期的時刻表 {fl.pc(float(np.mean(~np.isnan(F[tr, col['sch_wait']]))))}")
    ok = ~np.isnan(F[va, col["sch_dur"]])               # 時刻表本身當預測，跟基準線在同一批題目上比
    okt = ~np.isnan(F[tr, col["sch_dur"]])
    if ok.sum() and okt.sum():
        raw = lambda rows, m_: np.maximum(F[rows, col["sch_dur"]][m_], 0.5)
        sm = {b: float(np.median(y[tr][okt][bucket[tr][okt] == b] / raw(tr, okt)[bucket[tr][okt] == b])) for b in BK if (bucket[tr][okt] == b).any()}
        sp = raw(va, ok) * np.array([sm.get(b, 1.0) for b in bucket[va][ok]])
        print(f"  時刻表單獨當預測（這位醫師過去從這一號走到第 N 號的時間中位數，依分組校正），有歷史的 {int(ok.sum())} 題：")
        fl.table(["", "全部"] + BK, [
            ["基準線 絕對誤差中位"] + [f"{np.median(np.abs(base_p - yv)[ok][m_]):.1f}" for m_ in [ok[ok]] + [bucket[va][ok] == b for b in BK]],
            ["時刻表 絕對誤差中位"] + [f"{np.median(np.abs(sp - yv[ok])[m_]):.1f}" for m_ in [ok[ok]] + [bucket[va][ok] == b for b in BK]]])
    body, runs = [line("參考模型（64 個特徵）", ref_runs, None)], {}
    for g_, cols in GROUPS.items():
        runs[g_] = [fit(BASE + list(cols), s) for s in seeds]
        body.append(line(f"＋{g_}（{len(cols)} 個）", runs[g_]))
    runs["全部"] = [fit(ALL, s) for s in seeds]
    body.append(line(f"＋全部新資訊（{len(NEW)} 個）", runs["全部"]))
    all_e = np.abs(runs["全部"][0][1] - yv)
    late_day = cal_days[min(4, len(cal_days) - md.VAL_DAYS - 1)]
    body.append(line(f"＋全部，訓練期只用 {late_day} 之後（歷史比較夠）", [fit(ALL, s, rows=tr[date[tr] >= late_day]) for s in seeds]))
    for g_, cols in GROUPS.items():
        body.append(line(f"全部新資訊，拿掉{g_}", [fit([c for c in ALL if c not in cols], s) for s in seeds]))
    print()
    fl.table(HEAD, body)
    print("  「比參考模型」是平均絕對誤差差幾 %，負的代表變準；區間不含 0 才算有差。各種子之間本來就會差一點，見「各種子」欄。")

    # ---- 3. 原有特徵分組移除
    fl.section("3. 原有的 64 個特徵，一次拿掉一組重訓（驗證期）")
    body = [line("參考模型（64 個特徵）", ref_runs, None)]
    for g_, cols in OLD_GROUPS.items():
        body.append(line(f"拿掉 {g_}（{len(cols)} 個）", [fit([c for c in BASE if c not in cols], s) for s in seeds]))
    body.append(line("只留還差幾號、進度修正後的號數、基準線預測值", [fit(["k", "S", "base_pred"], s) for s in seeds]))
    print()
    fl.table(HEAD, body)

    # ---- 4. 醫院才有的資訊
    fl.section("4. 假設拿得到醫院才有的資訊（用了未來的紀錄，不是可用的方法；驗證期）")
    body = [line("參考模型（64 個特徵）", ref_runs, None)]
    for label, cols in (("＋前面還會叫幾次號（等於知道誰會來、誰被跳過）", ["o_ncalls"]), ("＋當天真實速度", ["o_pace"]),
                        ("＋叫號次數和當天速度", ["o_ncalls", "o_pace"]),
                        ("＋到輪到之前 ≥20 分鐘的間隔共幾分鐘（等於知道醫師什麼時候離開）", ["o_stall"]), ("＋以上全部", list(ORACLE))):
        body.append(line(label, [fit(BASE + cols, 0)]))
    print()
    fl.table(HEAD, body)
    print("  停滯那兩列要小心讀：只差一兩號時，等待本身就是一段間隔，知道它是不是停滯幾乎等於知道答案，所以是很寬鬆的上限。")
    print("  最後一列剩下的誤差，是「知道前面要看幾個人、醫師多快、中間停多久」之後，每個人實際看多久的隨機性。")

    # ---- 5. 測試期
    fl.section("5. 驗證期最好的新設定，重新調超參數後到測試期評一次")
    cand = dict(runs)
    best_g = min(cand, key=lambda g_: np.mean([md.metrics(yv, p)[0] for _, p in cand[g_]]))
    cols = ALL if best_g == "全部" else BASE + list(GROUPS[best_g])
    new_mae = float(np.mean([md.metrics(yv, p)[0] for _, p in cand[best_g]]))
    print(f"  驗證期平均絕對誤差最低的新設定：＋{best_g}（{new_mae:.2f}，參考模型 {ref_mae:.2f}）。以下用這一組特徵。")
    plan, rng = md.schedule(trials, len(tr)), random.Random(1)
    params_of = {0: dict(BEST), **{i: {k: draw(rng) for k, draw in md.SPACE.items()} for i in range(1, trials)}}
    order = np.random.default_rng(0).permutation(len(tr))
    early = np.random.default_rng(1).permutation(len(va))[:md.VAL_ROWS_EARLY]
    idx, cat = [col[c] for c in cols], [cols.index("sec")]
    alive, rec = list(params_of), {}
    for rung, (n, rows) in enumerate(plan, 1):
        alive, t1 = alive[:n], time.time()
        vr = va if rung == len(plan) else va[early]
        for i in alive:
            rec[i] = md.fit_early(params_of[i], 0, cat, F[np.ix_(tr[order[:rows]], idx)], y[tr[order[:rows]]], F[np.ix_(vr, idx)], y[vr])
        alive.sort(key=lambda i: rec[i][1][0])
        print(f"  搜尋第 {rung} 輪：{len(alive)} 組 × {rows} 題，分數 {rec[alive[0]][1][0]:.2f} 到 {rec[alive[-1]][1][0]:.2f}，{time.time() - t1:.0f} 秒")
    tuned = params_of[alive[0]]
    it_fixed, p_fixed = cand[best_g][0]
    it_tuned, p_tuned = fit(cols, 0, tuned)
    use_tuned = md.metrics(yv, p_tuned)[0] < md.metrics(yv, p_fixed)[0]
    params, it = (tuned, it_tuned) if use_tuned else (BEST, it_fixed)
    print(f"  驗證期：固定超參數 {md.metrics(yv, p_fixed)[0]:.2f}、重新調校 {md.metrics(yv, p_tuned)[0]:.2f}（{tuned}）。"
          f"測試期用{'重新調校的' if use_tuned else '固定的'}。")

    ref_ts = [ref_t] + [final(BASE, ref_it, s) for s in seeds[1:]]
    new_ts = [final(cols, it, s, params) for s in seeds]
    mt = lambda ps: [np.mean([md.metrics(yt, p)[j] for p in ps]) for j in range(3)]
    mult_t = {b: float(np.median(y[cal][bucket[cal] == b] / F[cal, col["base_pred"]][bucket[cal] == b])) for b in BK}
    base_t = F[te, col["base_pred"]] * np.array([mult_t[b] for b in bucket[te]])
    rows = [("基準線", [base_t]), ("參考模型（model.py 調校後，64 個特徵）", ref_ts), (f"＋{best_g}", new_ts)]
    print()
    fl.table(["測試期", "平均絕對誤差", "絕對誤差中位", "±10 分內"] + [f"{b} 誤差中位(±10)" for b in BK],
             [[n, f"{mt(ps)[0]:.2f}", f"{mt(ps)[1]:.2f}", fl.pc(float(mt(ps)[2]))]
              + [f"{np.median(np.abs(ps[0] - yt)[bucket[te] == b]):.1f} ({fl.pc(float(np.mean(np.abs(ps[0] - yt)[bucket[te] == b] <= 10)))})" for b in BK]
              for n, ps in rows])
    print(f"  新設定比參考模型（平均絕對誤差，診次拔靴法）：{boot(np.abs(ref_t - yt), np.abs(new_ts[0] - yt), sid[te])}")
    print("  各種子的平均絕對誤差：參考 " + "／".join(f"{md.metrics(yt, p)[0]:.2f}" for p in ref_ts)
          + "；新設定 " + "／".join(f"{md.metrics(yt, p)[0]:.2f}" for p in new_ts))
    dts = sorted(set(date[te]))
    print("  逐日（參考 → 新設定）：" + "　".join(
        f"{d[5:]}: {np.abs(ref_t - yt)[date[te] == d].mean():.1f} → {np.abs(new_ts[0] - yt)[date[te] == d].mean():.1f}" for d in dts))

    print("\n  區間（P10 到 P80，修正倍數用驗證期算）：寬度中位（分鐘），括號是實際落在範圍內的比例")
    band = {}
    for label, cs, ps_, n_it in (("參考", BASE, BEST, ref_it), ("新設定", cols, params, it)):
        for q in (10, 80):
            pv = final(cs, n_it, 0, ps_, q / 100, rows=tr, on=va)
            band[label, q] = final(cs, n_it, 0, ps_, q / 100) * float(np.quantile(yv / pv, q / 100))
    wide = lambda lab, m_: (f"{np.median((band[lab, 80] - band[lab, 10])[m_]):.0f} "
                            f"({fl.pc(float(np.mean((yt[m_] >= band[lab, 10][m_]) & (yt[m_] <= band[lab, 80][m_]))))})")
    pin = lambda p: float(np.where(yt > p, 0.8 * (yt - p), 0.2 * (p - yt)).mean())
    fl.table(["還差幾號", "參考", "新設定"], [[b, wide("參考", bucket[te] == b), wide("新設定", bucket[te] == b)] for b in BK]
             + [["全部", wide("參考", bucket[te] == bucket[te]), wide("新設定", bucket[te] == bucket[te])]])
    print(f"  P80 的分位數損失：參考 {pin(band['參考', 80]):.2f}、新設定 {pin(band['新設定', 80]):.2f}；"
          f"P80 涵蓋率：參考 {fl.pc(float(np.mean(yt <= band['參考', 80])))}、新設定 {fl.pc(float(np.mean(yt <= band['新設定', 80])))}")
    supplement()
    print(f"\n總時間 {(time.time() - T0) / 60:.0f} 分鐘")


# ---------- 自我檢查 ----------

def selftest():
    assert len(NEW) == len(set(NEW)) and not set(NEW) & set(md.NAMES) and sum(map(len, OLD_GROUPS.values())) == len(md.NAMES) - 1
    day = lambda d: datetime(2026, 11, d, 8, 30)
    sid = iter(range(1, 999))

    def sess(d, doctor, flag="A", sec="X", step=5, n=20, last=None):
        """d 日 08:00（下午 13:00）出現，開診後每 step 分鐘前進 1 號到 n 號。"""
        t = day(d) + (timedelta(hours=5) if flag == "P" else timedelta())
        obs = [{"ts": t - timedelta(minutes=30), "cur": 0, "tot": n, "doctor": doctor, "wait": 0, "mdelay": None}]
        obs += [{"ts": t + timedelta(minutes=step * i), "cur": 1 + i, "tot": n, "doctor": doctor, "wait": 3, "mdelay": None} for i in range(n)]
        s = {"id": next(sid), "obs": obs, "section": sec, "section_name": sec, "time_flag": flag, "clinic_date": day(d).date().isoformat(),
             "first_seen": obs[0]["ts"], "last_seen": last or obs[-1]["ts"] + timedelta(minutes=9)}
        s["calls"] = fl.real_calls(obs)
        s["pace"] = fl.pace(s["calls"])
        s["doc"] = (sec, doctor)
        return s

    docs = ["甲", "乙", "丙", "丁", "戊", "己", "庚"]
    ss = [sess(d, name) for d in (2, 3, 4) for name in docs]
    slow = sess(4, "辛", step=10)                         # 今天才出現、沒有歷史的醫師
    pm = sess(4, "甲", flag="P")
    ss += [slow, pm]
    r, tot = reach_times(ss[0])
    assert tot == 20 and len(r) == 21 and r[1] == 510 and r[12] == 565
    ex = Extra(ss, [1.0] * bl.NBINS)
    s = next(q for q in ss if q["doc"] == ("X", "甲") and q["clinic_date"] == "2026-11-04" and q["time_flag"] == "A")
    xs, _ = bl.make_samples(s, [1.0] * bl.NBINS, 5.0, lambda *_: 5.0)
    x = next(q for q in xs if q["elapsed"] == 30 and q["k"] == 5)          # 09:00 發問，燈號在 7，問第 12 號
    ex.set_resid([(("X", "甲"), x["bucket"], d, v) for d, v in (("2026-11-02", 0.2), ("2026-11-03", 0.4), ("2026-11-04", 9.0)) for _ in range(MIN_RES)])
    f = dict(zip(DIRECT, ex.feats(s, md.prep(s), x)))
    # 時刻表：前兩天都在 09:25 走到 12 號、09:00 走到 7 號，今天沒有落後
    assert (f["sch_n"], f["sch_wait"], f["sch_lag"], f["sch_eta"], f["sch_dur"], f["sch_sd"]) == (2, 25, 0, 25, 25, 0), f
    assert (f["schf_dur"], f["schf_wait"], f["ssch_n"], f["ssch_wait"], f["ssch_dur"]) == (25, 25, 14, 25, 25), f
    # 其他診間：另外六位醫師今天的速度跟平常一樣（比值的對數 = 0），沒有人停滯；辛沒有歷史所以不算在比值裡
    assert abs(f["x_hosp_ratio"]) < 1e-9 and abs(f["x_sec_ratio"]) < 1e-9 and f["x_sec_n"] == 6 and f["x_stalled"] == 0, f
    assert f["x_waitratio"] == (7 * 3 + 3) / (7 * 3), f                    # 今天多一個診間，全院待看人數比過去多
    # 醫師過去的誤差：只算當天以前的（0.2 和 0.4 各 20 題），當天的 9.0 不能進來
    assert abs(f["res_med"] - 0.3) < 1e-9 and f["res_n"] == 2 * MIN_RES and abs(f["res_mad"] - 0.1) < 1e-9, f
    assert f["oth_exists"] == 0                                             # 09:00 下午診還沒出現
    # 停滯的時刻習慣：歷史裡沒有停滯。全院不到 ST_MIN 個診次用預設值；同科 14 個、這位醫師 2 個診次都沒停過，越往下預期越少
    h = int(bl.predict("醫師＋進度", x))                                      # 基準線預計 25 分鐘後輪到
    q_sec = ST_SEC_M * ST_PRIOR / (14 + ST_SEC_M)
    assert h == 25 and abs(f["st_all"] - ST_PRIOR * h) < 1e-9 and abs(f["st_sec"] - q_sec * h) < 1e-9, f
    assert abs(f["st_doc"] - ST_DOC_M * q_sec / (2 + ST_DOC_M) * h) < 1e-9 and abs(f["st_doc_frac"] * h - f["st_doc"]) < 1e-9, f
    # 逐號叫號機率：過去 14 個診次（同科）每一號都被叫到；全院不到 PC_MIN 個診次所以用預設值；這位醫師有 2 個診次
    p_sec = (14 + PC_SEC_M * PC_PRIOR) / (14 + PC_SEC_M)
    p_doc = (2 + PC_DOC_M * p_sec) / (2 + PC_DOC_M)
    want = (1 + 4 * PC_PRIOR, 1 + 4 * p_sec, 1 + 4 * p_doc, (1 + 4 * p_doc) / 5)
    assert all(abs(f[n_] - w) < 1e-9 for n_, w in zip(("pc_all", "pc_sec", "pc_doc", "pc_per_k"), want)) and f["skipped_sofar"] == 0, f
    # 同醫師另一診：下午 13:40 發問，上午診 10:05 就看完了（剩 0 號，最後一次叫號比下午開診早 205 分鐘）
    xp = next(q for q in bl.make_samples(pm, [1.0] * bl.NBINS, 5.0, lambda *_: 5.0)[0] if q["elapsed"] == 10 and q["k"] == 5)
    fp = dict(zip(DIRECT, ex.feats(pm, md.prep(pm), xp)))
    assert (fp["oth_exists"], fp["oth_left"], fp["oth_wait"], fp["oth_last_rel"], fp["oth_since"]) == (1, 0, 3, -205, 215), fp
    # 未來資訊：每 5 分鐘叫一號、沒有停滯
    assert oracle(s, md.prep(s), x) == [5.0, 5.0, 0.0, 0.0, 0.0]
    jump = dict(s, obs=s["obs"][:9] + [dict(s["obs"][9], cur=25)])        # 09:05 之後停了 30 分鐘，然後從 8 號直接跳到 25（超過最末號 20）
    jump["obs"][-1]["ts"] = day(4) + timedelta(minutes=65)
    xj = next(q for q in bl.make_samples(jump, [1.0] * bl.NBINS, 5.0, lambda *_: 5.0)[0] if q["elapsed"] == 40 and q["k"] == 5)
    assert oracle(jump, md.prep(jump), xj) == [1.0, 5.0, 25.0, 1.0, 1.0]   # 09:10 問第 13 號：再叫 1 次、還要停 25 分鐘、大跳號、沒被真的叫到
    num, den = Extra([jump], [1.0] * bl.NBINS).stall_prof(("全院", "A"), "2026-11-05")     # 那個診次 09:05–09:35 停滯、08:30–09:35 看診
    assert (num[544], num[545], num[574], num[575]) == (0, 1, 1, 0) and (den[509], den[510], den[574], den[575]) == (0, 1, 1, 0)
    # 洩漏：把當天所有診次 09:00 以後的紀錄拿掉，新特徵不變；而且真的有拿掉（辛 09:00 之後的紀錄不見了）
    past = [o for o in s["obs"] if o["ts"] <= x["t"]]
    s2 = dict(s, obs=past + [dict(past[-1], ts=x["t"] + timedelta(hours=9), cur=10 ** 6)], last_seen=x["t"])
    x2 = next(q for q in bl.make_samples(s2, [1.0] * bl.NBINS, 5.0, lambda *_: 5.0)[0] if q["t"] == x["t"] and q["k"] == 5)
    e2 = ex.truncated("2026-11-04", x["t"], s2)
    assert e2.feats(s2, md.prep(s2), x2) == ex.feats(s, md.prep(s), x)
    assert max(o["ts"] for q in e2.day[("2026-11-04", "A")] if q["id"] != s["id"] for o in q["obs"]) <= x["t"]
    assert not e2.day[("2026-11-04", "P")]                                 # 下午診 09:00 還沒出現
    import numpy as np
    assert boot(np.ones(40), np.full(40, 0.9), np.repeat(np.arange(8), 5), 50).startswith("-10.0%")
    print("selftest OK")


def main():
    ap = argparse.ArgumentParser(description="還沒用過的資訊能讓點預測變準多少")
    ap.add_argument("db", nargs="?", help="收集器的 SQLite 檔")
    ap.add_argument("--trials", type=int, default=18, help="第 5 節重新調超參數時起跑幾組（預設 18：18 → 6 → 2 → 1）")
    ap.add_argument("--fast", action="store_true", help="只抽 5% 的診次試跑，確認流程會動；數字不能用")
    ap.add_argument("--only-6", action="store_true", help="只跑第 6 節（每天重訓、誤差從哪裡來、停滯能不能預測）")
    ap.add_argument("--group", choices=list(GROUPS), help="只比「參考模型」和「＋這一組新資訊」（驗證期）")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    sys.stdout.reconfigure(line_buffering=True)
    if a.selftest:
        return selftest()
    if not a.db:
        ap.error("請給資料庫路徑")
    report(build(a.db, a.db + ".extra.npz"), 3 if a.fast else a.trials, a.fast, a.only_6, a.group)


if __name__ == "__main__":
    main()
