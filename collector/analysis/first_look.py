#!/usr/bin/env python3
"""第一輪分析：把 2026-10-22 第一天的觀察，用全部資料分午別、平日／週六重驗一次。

只用標準函式庫。輸入是收集器的 SQLite（備份解壓後的 .db）。

    gcloud storage cp --configuration=nchu gs://vghtc-calllight-2026/backups/vghtc_calllight_<日期>.db.gz .
    gunzip vghtc_calllight_<日期>.db.gz
    python3 analysis/first_look.py vghtc_calllight_<日期>.db
    python3 analysis/first_look.py --selftest

名詞（整份報告共用）：
- 真叫號：cur_seq 創新高，而且沒有超過 tot_seq。cur_seq > tot_seq 是「正常號叫完」的狀態
  （會從 +1 爬到 +5 停住），那段的號碼不是真的病人號，不算進跳號與速度。
- 診次速度：(最後一次真叫號 − 第一次真叫號) ÷ 前進的號數，單位「分鐘／號」。被跳過的號碼也算在號數裡，
  因為使用者問的是「燈號走到我的號碼要多久」。至少 MIN_CALLS 次真叫號、前進 MIN_ADV 號才算，
  否則燈號一分鐘連跳十幾號的診次會算出 0.1 分鐘／號這種沒意義的數字。
- 分組：夜診(N)、週六、平日上午(A)、平日下午(P)。
- 排除的日子（自動判斷）：整天輪詢成功但沒有任何診間 = 停診；過半診次公告含「颱風」= 颱風特別門診。
"""
import argparse
import sqlite3
import statistics as st
from collections import Counter, defaultdict
from datetime import datetime, timedelta

MIN_ADV = 10      # 診次至少前進幾號才算得出穩定的速度
MIN_CALLS = 10    # 而且至少要有幾次真叫號
STALL_MIN = 20    # 兩次真叫號之間隔多久算停滯（分鐘），跟第一天的定義一樣
GROUPS = ("平日上午", "平日下午", "夜診", "週六")
OPENS = {"A": 8 * 60 + 30, "P": 13 * 60 + 30, "N": 18 * 60}    # 各午別表定開診時間（從當天 0 點起算的分鐘）


# ---------- 小工具 ----------

def pct(xs, p):
    """第 p 百分位（線性內插）。空的回 None。"""
    xs = sorted(xs)
    if not xs:
        return None
    k = (len(xs) - 1) * p / 100
    lo = int(k)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def f(x, nd=1):
    return "—" if x is None else f"{x:.{nd}f}"


def share(n, d):
    return "—" if not d else f"{100 * n / d:.1f}%"


def pc(x):
    """比例轉成整數百分比字串。"""
    return "—" if x is None else f"{100 * x:.0f}%"


def hhmm(minutes):
    return "—" if minutes is None else f"{int(minutes) // 60:02d}:{int(minutes) % 60:02d}"


def tod(t):
    return t.hour * 60 + t.minute


def group_of(clinic_date, time_flag):
    if time_flag == "N":
        return "夜診"
    if datetime.fromisoformat(clinic_date).weekday() == 5:
        return "週六"
    return {"A": "平日上午", "P": "平日下午"}.get(time_flag, "其他")


def table(header, rows):
    rows = [[str(c) for c in r] for r in rows]
    w = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h) for i, h in enumerate(header)]
    # ponytail: 中文字寬沒對齊（每個中文字佔兩格），欄位會略歪；要漂亮再用 unicodedata.east_asian_width
    for r in [header] + rows:
        print("  " + "  ".join(c.ljust(w[i]) for i, c in enumerate(r)))


def section(title):
    print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")


# ---------- 診次層級的衍生量 ----------

def real_calls(obs):
    """[(ts, cur_seq)]：cur_seq 創新高且沒超過 tot_seq 的紀錄（tot_seq 為 0／空視為未知，不擋）。"""
    out, hi = [], 0
    for o in obs:
        cur, tot = o["cur"], o["tot"]
        if cur is None or cur <= hi:
            continue
        if tot and cur > tot:
            continue          # 正常號叫完之後的 +1…+5，不是病人號
        out.append((o["ts"], cur))
        hi = cur
    return out


def pace(calls):
    """分鐘／號；號數不夠回 None。"""
    if len(calls) < MIN_CALLS or calls[-1][1] - calls[0][1] < MIN_ADV:
        return None
    return (calls[-1][0] - calls[0][0]).total_seconds() / 60 / (calls[-1][1] - calls[0][1])


def load(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    days = [dict(r) for r in db.execute(
        "SELECT substr(started_at,1,10) d, count(*) polls, sum(sections_fail>0) failed, "
        "sum(finished_at IS NULL) unfinished, sum(records) records, sum(changes) changes "
        "FROM polls GROUP BY d ORDER BY d")]
    skip = {d["d"]: "停診" for d in days if not d["records"]}      # 輪詢都成功但整天沒有診間
    for d, n, typhoon in db.execute(
            "SELECT s.clinic_date, count(*), sum(EXISTS(SELECT 1 FROM notice_changes n "
            "WHERE n.session_id=s.id AND n.notice LIKE '%颱風%')) FROM sessions s GROUP BY 1"):
        if typhoon * 2 > n:
            skip[d] = "颱風特別門診"
    by_day = defaultdict(Counter)        # 每天各午別的診次數（含被排除的日子，給涵蓋範圍表用）
    sessions = {}
    for r in db.execute("SELECT * FROM sessions"):
        by_day[r["clinic_date"]][r["time_flag"]] += 1
        if r["clinic_date"] in skip:
            continue
        s = dict(r)
        s["obs"] = []
        s["group"] = group_of(s["clinic_date"], s["time_flag"])
        s["first_seen"] = datetime.fromisoformat(s["first_seen"])
        s["last_seen"] = datetime.fromisoformat(s["last_seen"])
        sessions[s["id"]] = s
    for r in db.execute("SELECT session_id, ts, cur_seq cur, tot_seq tot, cur_waiting wait, delay_waiting delay, "
                        "max_delay_seq mdelay, doctor, reg_seq, case_no, finish_code FROM observations ORDER BY session_id, ts"):
        s = sessions.get(r["session_id"])
        if s is not None:
            o = dict(r)
            o["ts"] = datetime.fromisoformat(o["ts"])
            s["obs"].append(o)
    notices = Counter(r[0] for r in db.execute("SELECT session_id FROM notice_changes"))
    out = []
    for s in sessions.values():
        if not s["obs"]:
            continue
        s["calls"] = real_calls(s["obs"])
        s["pace"] = pace(s["calls"])
        s["doc"] = (s["section"], s["obs"][-1]["doctor"])          # 分析單位是 (科別, 醫師)
        s["notice_changes"] = notices.get(s["id"], 0)
        out.append(s)
    for d in days:
        d["sessions"] = by_day[d["d"]]
    return days, skip, out


# ---------- 報告各節 ----------

def report_coverage(days, skip, sessions):
    section("0. 涵蓋範圍")
    wd = "一二三四五六日"
    table(["日期", "週", "輪詢", "失敗", "未完成", "變化", "上午", "下午", "夜診", ""],
          [[d["d"], wd[datetime.fromisoformat(d["d"]).weekday()], d["polls"], d["failed"], d["unfinished"], d["changes"],
            d["sessions"]["A"], d["sessions"]["P"], d["sessions"]["N"], skip[d["d"]] + "，已排除" if d["d"] in skip else ""]
           for d in days])
    n = Counter(s["group"] for s in sessions)
    usable = Counter(s["group"] for s in sessions if s["pace"] is not None)
    print(f"\n  以下各節只用沒被排除的日子：診次 {len(sessions)} 個；"
          f"算得出速度的（≥{MIN_CALLS} 次真叫號、前進 ≥{MIN_ADV} 號）{sum(usable.values())} 個")
    table(["分組", "診次", "可算速度", "真叫號次數"],
          [[g, n[g], usable[g], sum(len(s["calls"]) for s in sessions if s["group"] == g)] for g in GROUPS])


def report_fields(sessions):
    section("1. 欄位意義（第一天：待看人數中位只有剩餘號數的 18%、p90 50%、3.7% 超過；DELAY 100% 等於 CUR）")
    rows = []
    for g in GROUPS + ("全部",):
        ratio, over, n_rem, d_ne, md_bad = [], 0, 0, 0, 0
        for s in sessions:
            if g != "全部" and s["group"] != g:
                continue
            for o in s["obs"]:
                cur, tot, w = o["cur"], o["tot"], o["wait"]
                if cur and tot and tot > cur and w is not None:
                    n_rem += 1
                    ratio.append(w / (tot - cur))
                    over += w > tot - cur
                d_ne += o["delay"] is not None and w != o["delay"]
                md_bad += o["mdelay"] is not None and bool(cur) and o["mdelay"] >= cur
        rows.append([g, n_rem, pc(pct(ratio, 50)), pc(pct(ratio, 90)), share(over, n_rem), d_ne, md_bad])
    table(["分組", "筆數", "待看/剩餘 中位", "p90", "待看>剩餘", "DELAY≠CUR 筆數", "過號號≥目前號 筆數"], rows)
    extra = sum(1 for s in sessions for o in s["obs"] if o["reg_seq"] or o["case_no"] or o["finish_code"])
    print(f"\n  REGSEQ／OPDCaseNo／OPDFinishCode 有值的筆數：{extra}")

    print("\n  cur_seq 超過 tot_seq（第一天以為只有 +5 一種）")
    entry, final, ever, n_tot = Counter(), Counter(), 0, 0
    served_after, zero_at_entry, tot_grew, calls_after = 0, 0, 0, 0
    for s in sessions:
        ob = [o for o in s["obs"] if o["tot"]]
        if not ob:
            continue
        n_tot += 1
        i = next((k for k, o in enumerate(ob) if o["cur"] > o["tot"]), None)
        if i is None:
            continue
        ever += 1
        entry[min(ob[i]["cur"] - ob[i]["tot"], 7)] += 1
        final[min(max(ob[-1]["cur"] - ob[-1]["tot"], 0), 7)] += 1
        zero_at_entry += ob[i]["wait"] == 0
        # 進入之後待看人數還有再變動 = 還有人被看（過號、加號），但燈號已經不代表號碼
        served_after += len({o["wait"] for o in ob[i:]}) > 1
        tot_grew += any(o["tot"] > ob[i]["tot"] for o in ob[i:])
        calls_after += sum(1 for t, _ in s["calls"] if t > ob[i]["ts"])
    print(f"  有 tot_seq 的診次 {n_tot} 個，其中 {share(ever, n_tot)} 到過「超過最末號」")
    lab = lambda k: "≥+7" if k == 7 else f"+{k}"
    table(["超過幾號"] + [lab(k) for k in range(0, 8)],
          [["剛超過時"] + [share(entry[k], ever) for k in range(0, 8)],
           ["診次結束時"] + [share(final[k], ever) for k in range(0, 8)]])
    print(f"  剛超過時待看人數為 0：{share(zero_at_entry, ever)}；超過之後待看人數還有變動（還在看人）：{share(served_after, ever)}")
    print(f"  超過之後 tot_seq 又變大（加號）：{share(tot_grew, ever)}；超過之後又出現的真叫號：{calls_after} 次")


def report_quirks(sessions):
    section("2. 怪癖：倒退、跳號、停滯（第一天：倒退 1 次；前進 1 號 55%、2 號 23%、3 號以上 22%；5 小時停滯 89 次）")
    print("  第一天的臨時腳本沒留下來，停滯的算法可能不同，次數不能直接比；比例和分布才是重點。")
    rows, stall_hours, longest, gaps, big_all, big_early = [], Counter(), (0, None), [], 0, 0
    for g in GROUPS + ("全部",):
        back, steps, big, stalls, n_sess, doc_change, notice = 0, Counter(), 0, 0, 0, 0, 0
        for s in sessions:
            if g != "全部" and s["group"] != g:
                continue
            n_sess += 1
            prev = 0
            for o in s["obs"]:
                if prev and o["cur"] is not None and o["cur"] < prev:
                    back += 1
                prev = o["cur"] or prev
            c = s["calls"]
            for (t0, c0), (t1, c1) in zip(c, c[1:]):
                steps[min(c1 - c0, 3)] += 1
                big += c1 - c0 >= 10
                gap = (t1 - t0).total_seconds() / 60
                if g == "全部":
                    gaps.append(gap)
                    if c1 - c0 >= 10:
                        big_all += 1
                        big_early += (t1 - c[0][0]).total_seconds() <= 1800
                if gap >= STALL_MIN:
                    stalls += 1
                    if g == "全部":
                        stall_hours[t0.hour] += 1
                        if gap > longest[0]:
                            longest = (gap, s)
            doc_change += len({o["doctor"] for o in s["obs"] if o["doctor"]}) > 1
            notice += max(s["notice_changes"] - 1, 0)          # 扣掉第一次看到的初始公告
        tot = sum(steps.values())
        rows.append([g, n_sess, back, share(steps[1], tot), share(steps[2], tot), share(steps[3], tot), share(big, tot),
                     stalls, share(stalls, tot), f(stalls / n_sess if n_sess else None, 2), doc_change,
                     f(notice / n_sess if n_sess else None, 2)])
    table(["分組", "診次", "倒退", "前進1號", "2號", "3號以上", "其中≥10號", f"停滯≥{STALL_MIN}分", "佔叫號間隔", "每診次",
           "代診診次", "公告變化/診次"], rows)
    print(f"\n  兩次真叫號的間隔（分鐘）：中位 {f(pct(gaps, 50))}、p80 {f(pct(gaps, 80))}、p90 {f(pct(gaps, 90))}、p99 {f(pct(gaps, 99))}")
    print(f"  一次前進 ≥10 號共 {big_all} 次，其中 {share(big_early, big_all)} 發生在該診次第一次叫號後 30 分鐘內")
    print("  停滯開始的鐘點：" + "  ".join(f"{h}點 {n}" for h, n in sorted(stall_hours.items())))
    if longest[1]:
        s = longest[1]
        print(f"  最長停滯 {longest[0]:.0f} 分鐘：{s['clinic_date']} {s['time_flag']} {s['section_name']} {s['room']} {s['doc'][1]}")
    land, passed = Counter(), Counter()             # 每個號碼：燈號停在那一號的診次數 ÷ 經過那一號的診次數
    for s in sessions:
        nums = {c for _, c in s["calls"]}
        if len(nums) >= 5:
            for i in range(min(nums), max(nums) + 1):
                passed[i] += 1
                land[i] += i in nums
    rng = lambda lo, hi, step=1: share(sum(land[i] for i in range(lo, hi + 1, step)), sum(passed[i] for i in range(lo, hi + 1, step)))
    print("  號碼被叫到（燈號停在那一號，沒被跳過）的比例："
          + "、".join(f"{lo}–{hi} 號 {rng(lo, hi)}" for lo, hi in ((2, 10), (11, 19), (20, 40), (41, 60), (61, 100)))
          + f"；20–40 號裡偶數 {rng(20, 40, 2)}、奇數 {rng(21, 39, 2)}")


def report_lifecycle(sessions):
    section("3. 診次生命週期（第一天：下午診 12:20–13:36 出現、13:31 開始叫號；看完約 9 分鐘消失、p90 85 分）")
    print("  注意：收集器 07:30 才開始，上午診的「出現時間」被截在 07:30。")
    rows = []
    for g in GROUPS:
        ss = [s for s in sessions if s["group"] == g]
        seen = [tod(s["first_seen"]) for s in ss]
        zero = sum(1 for s in ss if s["obs"][0]["cur"] == 0)
        first = [tod(s["calls"][0][0]) for s in ss if s["calls"]]
        dot = sum(1 for s in ss if s["calls"] and 0 <= tod(s["calls"][0][0]) - OPENS.get(s["time_flag"], -9) <= 1)
        second = [tod(s["calls"][1][0]) for s in ss if len(s["calls"]) > 1]
        last = [tod(s["calls"][-1][0]) for s in ss if s["calls"]]
        gone = [(s["last_seen"] - s["obs"][-1]["ts"]).total_seconds() / 60 for s in ss]
        rows.append([g, len(ss), f"{hhmm(pct(seen, 10))}–{hhmm(pct(seen, 90))}", share(zero, len(ss)),
                     f"{hhmm(pct(first, 50))} ({hhmm(pct(first, 10))}–{hhmm(pct(first, 90))})", share(dot, len(first)),
                     f"{hhmm(pct(second, 50))} ({hhmm(pct(second, 10))}–{hhmm(pct(second, 90))})",
                     f"{hhmm(pct(last, 50))} ({hhmm(pct(last, 10))}–{hhmm(pct(last, 90))})",
                     f(pct(gone, 50), 0), f(pct(gone, 90), 0)])
    table(["分組", "診次", "出現 p10–p90", "出現時號碼=0", "第一次叫號 中位 (p10–p90)", "剛好在開診那一分鐘",
           "第二次叫號 中位 (p10–p90)", "最後一次叫號 中位 (p10–p90)", "最後變化到消失 中位(分)", "p90"], rows)
    print("  「剛好在開診那一分鐘」= 第一次叫號落在 08:30、13:30、18:00 起的兩次輪詢內。比例這麼高，第一次亮燈可能是系統或護理師準點按的，")
    print("  醫師實際開始看診比較接近第二次叫號。這是推測，沒有查證。")


def report_pace(sessions):
    section("4. 速度，分鐘／號（第一天：中位 3.2、p10 1.9、p90 6.1；13 點 3.8、14–16 點約 3、17 點後 5.8）")
    ps = [s for s in sessions if s["pace"] is not None]

    def row(label, xs):
        return [label, len(xs), f(pct(xs, 10), 2), f(pct(xs, 50), 2), f(pct(xs, 90), 2)]

    wd = "一二三四五六日"
    table(["分組", "診次", "p10", "中位", "p90"],
          [row(g, [s["pace"] for s in ps if s["group"] == g]) for g in GROUPS]
          + [row("週" + wd[d], [s["pace"] for s in ps if datetime.fromisoformat(s["clinic_date"]).weekday() == d]) for d in range(6)]
          + [row("全部", [s["pace"] for s in ps])])

    print("\n  依鐘點：該鐘點開始的所有「兩次真叫號之間」，總分鐘 ÷ 總前進號數（輪詢 60 秒一次，逐段取中位數會全是整數）")
    by_hour = defaultdict(lambda: [0, 0.0, 0, 0, 0.0, 0])     # 段數、分鐘、號數；不含停滯的 段數、分鐘、號數
    for s in sessions:
        c = s["calls"]
        for (t0, c0), (t1, c1) in zip(c, c[1:]):
            gap, h = (t1 - t0).total_seconds() / 60, by_hour[t0.hour]
            for i in (0, 3) if gap < STALL_MIN else (0,):
                h[i] += 1
                h[i + 1] += gap
                h[i + 2] += c1 - c0
    table(["鐘點", "段數", "分鐘/號", f"不含停滯≥{STALL_MIN}分", "平均一次跳幾號"],
          [[f"{k}點", h[0], f(h[1] / h[2], 2), f(h[4] / h[5], 2), f(h[2] / h[0], 2)] for k, h in sorted(by_hour.items()) if h[0] >= 30])

    print("\n  同一個診次的前、中、後三分之一（依真叫號次數切；至少 15 次真叫號的診次）")
    thirds, later_slower = [[], [], []], 0
    for s in ps:
        c = s["calls"]
        if len(c) < 15:
            continue
        k = len(c) // 3
        seg = [(c[b][0] - c[a][0]).total_seconds() / 60 / (c[b][1] - c[a][1]) for a, b in ((0, k), (k, 2 * k), (2 * k, len(c) - 1))]
        for i in range(3):
            thirds[i].append(seg[i])
        later_slower += seg[2] > seg[0]
    table(["", "診次", "p10", "中位", "p90"], [row(lab, xs) for lab, xs in zip(("前段", "中段", "後段"), thirds)])
    print(f"  後段比前段慢的診次：{share(later_slower, len(thirds[0]))}")

    print("\n  依科別（至少 10 個診次；最快 8 個與最慢 8 個）")
    by_sec = defaultdict(list)
    for s in ps:
        by_sec[s["section_name"]].append(s["pace"])
    secs = sorted(((st.median(v), k, len(v)) for k, v in by_sec.items() if len(v) >= 10))
    table(["科別", "診次", "中位"], [[k, n, f(m, 2)] for m, k, n in secs[:8]] + [["…", "", ""]] + [[k, n, f(m, 2)] for m, k, n in secs[-8:]])

    by_doc = defaultdict(list)
    for s in ps:
        by_doc[s["doc"]].append(s["pace"])
    multi = {k: v for k, v in by_doc.items() if len(v) >= 3}
    med = [st.median(v) for v in multi.values()]
    print(f"\n  醫師（至少 3 個診次，共 {len(multi)} 位）的個人中位數：p10 {f(pct(med, 10), 2)}、中位 {f(pct(med, 50), 2)}、"
          f"p90 {f(pct(med, 90), 2)}、最快 {f(min(med), 2)}、最慢 {f(max(med), 2)}")
    within = st.mean(st.pvariance(v) for v in multi.values())
    between = st.pvariance([st.mean(v) for v in multi.values()])
    cv = st.median(st.pstdev(v) / st.mean(v) for v in multi.values())
    print(f"  速度的變異有 {100 * between / (between + within):.0f}% 來自醫師之間；同一位醫師各診次之間的變異係數中位 {100 * cv:.0f}%")
    n = Counter(len(v) for v in by_doc.values())
    print(f"  每位醫師有幾個可算速度的診次：1 個 {n[1]} 位、2 個 {n[2]} 位、3 個 {n[3]} 位、"
          f"4–6 個 {sum(n[k] for k in (4, 5, 6))} 位、7 個以上 {sum(v for k, v in n.items() if k >= 7)} 位")


def report_holdout(sessions):
    section("5. 醫師的速度學得到嗎：用前面的資料預測最後 7 天每個診次的速度")
    ps = sorted((s for s in sessions if s["pace"] is not None), key=lambda s: s["first_seen"])
    if not ps:
        return
    split = (datetime.fromisoformat(ps[-1]["clinic_date"]) - timedelta(days=6)).date().isoformat()
    train = [s for s in ps if s["clinic_date"] < split]
    test = [s for s in ps if s["clinic_date"] >= split]
    hist = defaultdict(list)
    for s in train:
        hist[s["doc"]].append(s["pace"])
    if not train or not test:
        print("  資料不到兩週，跳過。")
        return
    gmed = st.median(s["pace"] for s in train)
    known = sum(1 for s in test if hist[s["doc"]])
    sub = [s for s in test if len(hist[s["doc"]]) >= 3]
    print(f"  訓練 < {split} 共 {len(train)} 個診次；測試 {len(test)} 個，其中 {share(known, len(test))} 的醫師之前出現過。")
    print(f"  下表只算「之前至少有 3 個診次」的 {len(sub)} 個測試診次，各列是同一批，可以直接比。誤差 = |預測−實際| ÷ 實際。")
    rows = []
    for label, k in (("全院中位數", 0), ("該醫師最近 1 個診次", 1), ("最近 2 個", 2), ("最近 3 個", 3), ("全部歷史", None)):
        rel = []
        for s in sub:
            h = hist[s["doc"]]
            pred = gmed if k == 0 else st.mean(h[-k:] if k else h)
            rel.append(abs(pred - s["pace"]) / s["pace"])
        rows.append([label, pc(pct(rel, 50)), pc(pct(rel, 80))])
    table(["預測方式", "誤差中位", "誤差 p80"], rows)
    print("  這是「整個診次的平均速度」，不是最終目標「號碼 N 還要多久」；後者還要吃跳號和停滯，會更難。")


# ---------- 自我檢查 ----------

def selftest():
    t = datetime(2026, 11, 2, 9, 0)
    ob = lambda m, cur, tot: {"ts": t + timedelta(minutes=m), "cur": cur, "tot": tot}
    obs = [ob(0, 0, 20), ob(5, 1, 20), ob(8, 3, 20), ob(9, 2, 20), ob(40, 12, 20), ob(60, 20, 20),
           ob(61, 21, 20), ob(62, 25, 20)]
    calls = real_calls(obs)
    assert [c for _, c in calls] == [1, 3, 12, 20], calls            # 0、倒退的 2、超過最末號的 21 和 25 都不算
    assert pace(calls) is None                                        # 前進 19 號但只有 4 次真叫號，不夠穩
    steady = [(t + timedelta(minutes=3 * i), 1 + 2 * i) for i in range(MIN_CALLS)]
    assert abs(pace(steady) - 1.5) < 1e-9                             # 每 3 分鐘前進 2 號
    assert pace(steady[:MIN_CALLS - 1]) is None
    assert [c for _, c in real_calls([ob(0, 5, 0), ob(1, 9, None)])] == [5, 9]   # 沒有最末號（CT 櫃臺）不擋
    assert pct([1, 2, 3, 4], 50) == 2.5 and pct([], 50) is None and pct([7], 90) == 7
    assert group_of("2026-11-07", "A") == "週六" and group_of("2026-11-06", "P") == "平日下午"
    assert group_of("2026-11-07", "N") == "夜診" and hhmm(13 * 60 + 31) == "13:31"
    print("selftest OK")


def main():
    ap = argparse.ArgumentParser(description="第一輪分析：用全部資料重驗第一天的觀察")
    ap.add_argument("db", nargs="?", help="收集器的 SQLite 檔")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    if not a.db:
        ap.error("請給資料庫路徑")
    days, skip, sessions = load(a.db)
    if not sessions:
        ap.error("資料庫裡沒有可分析的診次")
    print(f"資料：{a.db}　{days[0]['d']} 到 {days[-1]['d']}，{len(days)} 天有輪詢，排除 {len(skip)} 天")
    report_coverage(days, skip, sessions)
    report_fields(sessions)
    report_quirks(sessions)
    report_lifecycle(sessions)
    report_pace(sessions)
    report_holdout(sessions)


if __name__ == "__main__":
    main()
