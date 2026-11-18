#!/usr/bin/env python3
"""訊號檢查：發問當下的即時狀態，能不能讓基準線變準？做模型之前先確認值不值得做。

只用標準函式庫，題目、校正期、測試期都跟 baseline.py 完全一樣（週間日診、開診後的題目）。

    python3 analysis/signal_check.py vghtc_calllight_<日期>.db
    python3 analysis/signal_check.py --selftest

做法：一次只看一個狀態。把題目依「還差幾號」和這個狀態分組，在校正期算每一組的
「實際 ÷ 基準線預測」中位數，當成那一組的倍數；再到測試期用這個倍數修正基準線，看誤差降多少。
基準線 = 醫師歷史速度＋進度修正（baseline.py 選出來的方法），它本來就有依「還差幾號」校正。

怎麼讀結果
- 第 1 節的倍數表：某一格離 1 越遠，代表在那個狀態下基準線錯得越有規律，也就是這個狀態有訊號。
- 第 2 節：把倍數用到測試期之後，誤差中位和 ±10 分鐘內的比例變了多少。這是訊號的實際大小。
- 這是下限：一次只用一個狀態、只修正中位數。真正的模型可以同時用全部狀態。
  反過來說，如果這裡每個狀態都沒有改善，模型大概也救不了。
- 第 3 節是極限：假設事先知道兩件實際上不可能知道的事（前面還會叫幾次號、當天真實速度），
  誤差還剩多少。剩下的就是每一次看診要多久的隨機性，API 提供的資訊再怎麼用也消不掉。
"""
import argparse
import statistics as st
from collections import defaultdict

import baseline as bl
import first_look as fl

BASE = "醫師＋進度"
MIN_N = 200          # 校正期某一組少於這麼多題就不用它的倍數，退回基準線
BUCKET_NAMES = [b[2] for b in bl.BUCKETS]


def cut(v, edges, labels):
    """v 落在哪一段。edges 是各段的上界（不含），最後一段沒有上界。None 回 labels 之外的「—」。"""
    if v is None:
        return "—"
    for e, lab in zip(edges, labels):
        if v < e:
            return lab
    return labels[len(edges)]


# 每個狀態：(名稱, 說明, 分組函式, 各組的顯示順序)
FEATURES = [
    ("離上次叫號多久", "發問時距離燈號上一次前進幾分鐘",
     lambda x: cut(x["since"], (2, 5, 10, 20, 40), ("<2 分", "2–5 分", "5–10 分", "10–20 分", "20–40 分", "≥40 分")),
     ("<2 分", "2–5 分", "5–10 分", "10–20 分", "20–40 分", "≥40 分")),
    ("現場待看人數", "CUR_WAITING_CNT：已報到還沒看的人數",
     lambda x: cut(x["wait"], (1, 3, 6, 11), ("0 人", "1–2 人", "3–5 人", "6–10 人", "≥11 人")),
     ("0 人", "1–2 人", "3–5 人", "6–10 人", "≥11 人")),
    ("待看人數÷還差幾號", "現場的人夠不夠填滿前面的號碼；比值小代表前面很多號碼的人還沒到，會被跳過",
     lambda x: cut(x["wait"] / x["k"] if x["wait"] is not None else None, (0.01, 0.5, 1, 2), ("0", "<0.5", "0.5–1", "1–2", "≥2")),
     ("0", "<0.5", "0.5–1", "1–2", "≥2")),
    ("最近30分鐘前進幾號", "燈號在過去 30 分鐘走了幾號；「—」是開診還不到 30 分鐘",
     lambda x: cut(x["adv30"], (1, 4, 9, 16), ("0 號", "1–3 號", "4–8 號", "9–15 號", "≥16 號")),
     ("—", "0 號", "1–3 號", "4–8 號", "9–15 號", "≥16 號")),
    ("今天比平常快或慢", "今天到目前為止的速度 ÷ 這位醫師的歷史速度；>1 是今天比較慢，「—」是才剛開診",
     lambda x: cut(x["today_norm"] / x["d"] if x["today_norm"] else None, (0.7, 0.9, 1.1, 1.4), ("<0.7", "0.7–0.9", "0.9–1.1", "1.1–1.4", "≥1.4")),
     ("—", "<0.7", "0.7–0.9", "0.9–1.1", "1.1–1.4", "≥1.4")),
    ("剩餘號數", "最末號 − 目前號",
     lambda x: cut(x["left"], (6, 16, 31, 61), ("≤5", "6–15", "16–30", "31–60", "≥61")),
     ("≤5", "6–15", "16–30", "31–60", "≥61")),
    ("鐘點", "發問時是幾點",
     lambda x: cut(x["hour"], (9, 10, 11, 12, 13, 14, 15, 16, 17), ("8點前", "9點", "10點", "11點", "12點", "13點", "14點", "15點", "16點", "17點後")),
     ("8點前", "9點", "10點", "11點", "12點", "13點", "14點", "15點", "16點", "17點後")),
]


def fit(cal, cal_pred, key):
    """{(還差幾號的分組, 狀態分組): (倍數, 題數)}，只用校正期。"""
    by = defaultdict(list)
    for x, p in zip(cal, cal_pred):
        if p > 0:
            by[(x["bucket"], key(x))].append(x["actual"] / p)
    return {k: (st.median(v), len(v)) for k, v in by.items()}


def apply(xs, preds, mult, base_mult, key):
    """測試期的修正後預測。那一組在校正期題數不夠就退回只依「還差幾號」的倍數。"""
    out = []
    for x, p in zip(xs, preds):
        m, n = mult.get((x["bucket"], key(x)), (None, 0))
        out.append(p * (m if n >= MIN_N else base_mult[x["bucket"]]))
    return out


def measure(xs, preds):
    """{分組或"全部": (誤差中位, ±10 分內比例)}"""
    by = defaultdict(list)
    for x, p in zip(xs, preds):
        e = abs(p - x["actual"])
        by[x["bucket"]].append(e)
        by["全部"].append(e)
    return {b: (st.median(v), sum(e <= 10 for e in v) / len(v)) for b, v in by.items()}


def report(r):
    post = lambda xs: [x for x in xs if x["bucket"] != "開診前"]
    cal, test = post(r["cal"]), post(r["test"])
    cal_pred = [bl.predict(BASE, x) for x in cal]
    test_pred = [bl.predict(BASE, x) for x in test]
    base_mult = bl.ratio_mult(cal, cal_pred, 50)
    print(f"基準線：{BASE}。校正期 {len(cal)} 題、測試期 {len(test)} 題（測試期從 {r['split']} 起），都是開診後的題目。")

    fl.section("1. 各狀態的倍數表（校正期）：實際 ÷ 基準線預測 的中位數，1.00 = 基準線剛好；括號是題數不足、不採用")
    fits = {}
    for name, desc, key, order in FEATURES:
        m = fits[name] = fit(cal, cal_pred, key)
        print(f"\n  ■ {name}：{desc}")
        body = []
        for lab in order:
            row, total = [lab], 0
            for b in BUCKET_NAMES:
                v, n = m.get((b, lab), (None, 0))
                total += n
                # 除以基準線自己的倍數，讓 1.00 代表「跟基準線校正後一樣」
                cell = "" if v is None else fl.f(v / base_mult[b], 2)
                row.append(cell if n >= MIN_N else f"({cell})" if cell else "")
            if total:
                body.append(row + [total])
        fl.table([name] + BUCKET_NAMES + ["題數"], body)

    fl.section("2. 用到測試期之後：誤差中位（分鐘），括號是 ±10 分鐘內的比例")
    results = {"基準線": measure(test, apply(test, test_pred, {}, base_mult, lambda x: None))}
    for name, _, key, _ in FEATURES:
        results[name] = measure(test, apply(test, test_pred, fits[name], base_mult, key))
    # 三個來源不同的狀態一起用（待看人數、離上次叫號、最近的速度）
    by_name = {f[0]: f[2] for f in FEATURES}
    trio = ("待看人數÷還差幾號", "離上次叫號多久", "最近30分鐘前進幾號")
    three = lambda x: tuple(by_name[n](x) for n in trio)
    results["三個一起：" + "、".join(trio)] = measure(test, apply(test, test_pred, fit(cal, cal_pred, three), base_mult, three))

    def show(results):
        cell = lambda v: f"{v[0]:.1f} ({100 * v[1]:.0f}%)"
        base = results["基準線"]["全部"][0]
        fl.table(["用了什麼"] + BUCKET_NAMES + ["全部", "全部的誤差比基準線"],
                 [[name] + [cell(res[b]) for b in BUCKET_NAMES] + [cell(res["全部"]), f"{100 * (res['全部'][0] / base - 1):+.1f}%"]
                  for name, res in results.items()])
        print("  「全部」受出題時各種距離的比例影響，各距離分開看才準。")

    show(results)

    fl.section("3. 極限在哪：假設事先知道不可能知道的事（同樣的格式）")
    calls = lambda x: min(x["ncalls"], 40)
    pace = lambda x: cut(x["true"] / x["d"] if x["true"] else None, (0.7, 0.9, 1.1, 1.4), ("<0.7", "0.7–0.9", "0.9–1.1", "1.1–1.4", "≥1.4"))
    both = lambda x: (calls(x), pace(x))
    limits = {"基準線": results["基準線"]}
    for name, key in (("知道當天真實速度", pace), ("知道前面還會叫幾次號", calls), ("兩個都知道", both)):
        limits[name] = measure(test, apply(test, test_pred, fit(cal, cal_pred, key), base_mult, key))
    show(limits)
    ks = sorted({x["k"] for x in test})
    print("  還差 k 號時，實際會叫幾次號（p10／中位／p90）：" + "　".join(
        f"k={k}: " + "／".join(f"{fl.pct([x['ncalls'] for x in test if x['k'] == k], q):.0f}" for q in (10, 50, 90)) for k in ks))


def selftest():
    assert cut(None, (1, 2), "abc") == "—" and cut(0, (1, 2), "abc") == "a" and cut(1, (1, 2), "abc") == "b" and cut(9, (1, 2), "abc") == "c"
    # 假資料：基準線都預測 10 分鐘，但實際等待完全由狀態 z 決定（z=0 等 5 分、z=1 等 20 分）
    mk = lambda z: {"bucket": "差 1–2 號", "actual": 5.0 if z == 0 else 20.0, "z": z}
    cal = [mk(i % 2) for i in range(2 * MIN_N)]
    test = [mk(i % 2) for i in range(10)]
    key = lambda x: x["z"]
    m = fit(cal, [10.0] * len(cal), key)
    assert m[("差 1–2 號", 0)] == (0.5, MIN_N) and m[("差 1–2 號", 1)] == (2.0, MIN_N)
    fixed = apply(test, [10.0] * len(test), m, {"差 1–2 號": 1.25}, key)
    assert measure(test, fixed)["全部"] == (0.0, 1.0)                      # 知道 z 之後完全命中
    plain = apply(test, [10.0] * len(test), {}, {"差 1–2 號": 1.25}, key)
    assert measure(test, plain)["全部"][0] == 7.5                          # 只有基準線倍數：都答 12.5，差 7.5
    few = fit(cal[:20], [10.0] * 20, key)                                  # 題數不夠的組不採用
    assert apply(test, [10.0] * len(test), few, {"差 1–2 號": 1.25}, key) == plain
    print("selftest OK")


def main():
    ap = argparse.ArgumentParser(description="訊號檢查：即時狀態能不能讓基準線變準")
    ap.add_argument("db", nargs="?", help="收集器的 SQLite 檔")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    if not a.db:
        ap.error("請給資料庫路徑")
    report(bl.run(a.db))


if __name__ == "__main__":
    main()
