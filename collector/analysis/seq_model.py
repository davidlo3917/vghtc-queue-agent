#!/usr/bin/env python3
"""序列模型：直接讀整段燈號紀錄的神經網路，能不能比梯度提升模型準？（放棄點預測之前的最後確認，第二部分）

model.py 和 extra_info.py 用的都是人工整理的特徵加梯度提升。這支腳本換一個模型家族：把診次到發問當下為止的
每一筆燈號變化原樣餵給序列編碼器（GRU 或 Transformer），讓模型自己找規律。題目、切法、評分跟 model.py 完全一樣。
需要 numpy、scikit-learn 和 PyTorch（有 Apple GPU 就用 MPS）。特徵沿用 extra_info.py 的快取。

    python3 analysis/seq_model.py vghtc_calllight_<日期>.db              # 約 60–90 分鐘
    python3 analysis/seq_model.py vghtc_calllight_<日期>.db --new        # 表格特徵連 extra_info.py 的新資訊一起用
    python3 analysis/seq_model.py vghtc_calllight_<日期>.db --fast       # 抽 5% 的診次、每個模型跑 3 個 epoch，只確認流程
    python3 analysis/seq_model.py --selftest

模型
- 輸入一（序列）：這個診次發問當下以前最近 SEQ_LEN 筆紀錄，每筆 12 個數字：距離現在多久、跟上一筆隔多久、
  號碼進度、前進幾號、是不是真叫號、有沒有超過最末號、待看人數與變化、最末號與變化、當時是開診後幾小時。
- 輸入二（表格）：model.py 的 64 個特徵，轉成常態分佈的分位數，空值補 0 並另加一欄標記。科別用嵌入向量。
- 輸出：log(等待分鐘) 相對於基準線預測的修正量。損失是絕對誤差（等於估中位數），跟梯度提升模型的設定一樣。
- 三種組合分開比，才分得清楚差別來自哪裡：只有表格（多層感知器）、只有序列加最少的題目資訊、序列加表格。

流程（跟 model.py 一樣的紀律）
1. 訓練期訓練、驗證期每個 epoch 評一次平均絕對誤差，取最好的那個 epoch。
2. 序列加表格隨機抽 --trials 組超參數，用驗證期挑。
3. 挑出來的設定換 3 個隨機種子；再跟梯度提升模型的預測取平均（集成）。權重用驗證期挑。
4. 用「訓練期＋驗證期」重訓同樣的 epoch 數，到測試期評一次。
"""
import argparse
import math
import random
import sys
import time
from datetime import datetime, timedelta

import baseline as bl
import extra_info as ei
import first_look as fl
import model as md

SEQ_LEN = 64
N_EVENT = 12
EPOCHS = 20
PATIENCE = 5
SEEDS = (0, 1, 2)
MINIMAL = ("k", "S", "d", "base_pred", "tod", "cur", "tot", "wait")       # 「只有序列」那一組還是要知道題目在問什麼
DEFAULT = {"enc": "gru", "hidden": 128, "layers": 1, "drop": 0.1, "lr": 1e-3, "wd": 1e-4, "batch": 1024, "loss": "log"}
SPACE = {"enc": ("gru", "gru", "transformer"), "hidden": (64, 128, 256), "layers": (1, 2), "drop": (0.0, 0.1, 0.3),
         "lr": (5e-4, 1e-3, 2e-3), "wd": (0.0, 1e-4, 1e-2), "batch": (512, 1024, 2048), "loss": ("log", "raw")}


# ---------- 序列 ----------

def events(s):
    """一個診次每一筆紀錄的 (時間戳秒, 10 個不隨發問時間變的數字)。"""
    import numpy as np
    op, rows, ts, hi, pw, pt, prev = fl.OPENS[s["time_flag"]], [], [], 0, 0, 0, None
    for o in s["obs"]:
        cur, tot, w = o["cur"] or 0, o["tot"] or 0, o["wait"] or 0
        rows.append([math.log1p(md.minutes(o["ts"], prev)) if prev else 0.0, min(cur / tot, 1.5) if tot else 0.0,
                     math.log1p(max(cur - hi, 0)), float(cur > hi and (not tot or cur <= tot)), float(bool(tot) and cur > tot),
                     math.log1p(w), max(-10, min(10, w - pw)) / 5, math.log1p(tot) / 5, max(0, min(10, tot - pt)) / 5,
                     (fl.tod(o["ts"]) - op) / 60])
        ts.append(o["ts"].timestamp())
        hi, pw, pt, prev = max(hi, cur), w, tot, o["ts"]
    return np.array(ts), np.array(rows, np.float32)


def window(ev, t):
    """發問時間 t 以前最近 SEQ_LEN 筆，靠右對齊（最後一格是最新的），前面補 0。每筆前面加上「距離現在幾分鐘」和「這格有資料」。"""
    import numpy as np
    ts, rows = ev
    i = int(np.searchsorted(ts, t.timestamp(), side="right"))
    lo = max(0, i - SEQ_LEN)
    out = np.zeros((SEQ_LEN, N_EVENT), np.float32)
    if i > lo:
        out[SEQ_LEN - (i - lo):, 0] = np.log1p((t.timestamp() - ts[lo:i]) / 60)
        out[SEQ_LEN - (i - lo):, 1] = 1
        out[SEQ_LEN - (i - lo):, 2:] = rows[lo:i]
    return out


# ---------- 模型 ----------

def make_net(cfg, n_tab, n_sec, use_seq):
    import torch
    from torch import nn

    class Net(nn.Module):
        def __init__(self):
            super().__init__()
            h = cfg["hidden"]
            self.emb = nn.Embedding(n_sec + 1, 8)
            if use_seq and cfg["enc"] == "gru":
                self.gru = nn.GRU(N_EVENT, h, cfg["layers"], batch_first=True, dropout=cfg["drop"] if cfg["layers"] > 1 else 0.0)
            elif use_seq:
                self.proj, self.pos = nn.Linear(N_EVENT, h), nn.Parameter(torch.zeros(SEQ_LEN, h))
                layer = nn.TransformerEncoderLayer(h, 4, 2 * h, cfg["drop"], batch_first=True)
                self.tf = nn.TransformerEncoder(layer, cfg["layers"], enable_nested_tensor=False)   # 那條捷徑在 MPS 上沒有實作
            d = n_tab + 8 + (h if use_seq else 0)
            self.head = nn.Sequential(nn.Linear(d, 256), nn.ReLU(), nn.Dropout(cfg["drop"]), nn.Linear(256, 128), nn.ReLU(),
                                      nn.Dropout(cfg["drop"]), nn.Linear(128, 1))

        def forward(self, seq, tab, sec):
            parts = [tab, self.emb(sec)]
            if use_seq and cfg["enc"] == "gru":
                parts.append(self.gru(seq)[1][-1])                       # 最後一層讀完最新一筆之後的狀態
            elif use_seq:
                out = self.tf(self.proj(seq) + self.pos, src_key_padding_mask=seq[:, :, 1] == 0)
                parts.append(out[:, -1])                                 # 最新一筆的位置（靠右對齊，一定有資料）
            return self.head(torch.cat(parts, 1)).squeeze(1)

    return Net()


class Data:
    """全部題目搬到裝置上；表格特徵的轉換只用訓練那一段去配。"""

    def __init__(self, F, cols, col, y, seqs, uq, device):
        import numpy as np
        import torch
        self.np, self.torch, self.dev = np, torch, device
        self.X, self.y = F[:, [col[c] for c in cols]], y
        self.cat = cols.index("sec") if "sec" in cols else None
        self.n_sec = int(np.nanmax(F[:, col["sec"]])) + 1
        sec = np.nan_to_num(F[:, col["sec"]], nan=self.n_sec).astype(np.int64)
        self.sec = torch.tensor(sec, device=device)
        self.seq, self.uq = torch.tensor(seqs, device=device), torch.tensor(uq, device=device)
        self.logbase = torch.tensor(np.log(np.maximum(F[:, col["base_pred"]], 0.5)), dtype=torch.float32, device=device)
        self.yt = torch.tensor(y, dtype=torch.float32, device=device)
        self.cache = {}

    def tab(self, fit_rows, key):
        """表格特徵 → 常態分位數；空值補 0 再加一欄「這格是空的」。key 用來記住同一段訓練資料配好的轉換。"""
        if key not in self.cache:
            from sklearn.preprocessing import QuantileTransformer
            np = self.np
            num = [j for j in range(self.X.shape[1]) if j != self.cat]
            qt = QuantileTransformer(n_quantiles=1000, output_distribution="normal", subsample=200_000, random_state=0)
            qt.fit(self.X[np.ix_(fit_rows, num)])
            Z = qt.transform(self.X[:, num])
            miss = np.isnan(Z)
            keep = miss[fit_rows].any(0)
            T = np.hstack([np.nan_to_num(Z), miss[:, keep]]).astype(np.float32)
            self.cache[key] = self.torch.tensor(T, device=self.dev)
        return self.cache[key]


def train(data, cfg, fit_rows, eval_rows, key, use_seq, epochs=None, seed=0, max_epochs=EPOCHS, log=None):
    """epochs=None：每個 epoch 用 eval_rows 評分、提早停止，回傳 (最好的 epoch, 那時的預測)。
    給定 epochs：訓練剛好那麼多 epoch（學習率排程跟挑選時一樣），回傳 (epochs, eval_rows 的預測)。"""
    np, torch = data.np, data.torch
    torch.manual_seed(seed)
    T = data.tab(fit_rows, key)
    net = make_net(cfg, T.shape[1], data.n_sec, use_seq).to(data.dev)
    opt = torch.optim.AdamW(net.parameters(), lr=cfg["lr"], weight_decay=cfg["wd"])
    fit_t, eval_t = torch.tensor(fit_rows, device=data.dev), torch.tensor(eval_rows, device=data.dev)
    steps = math.ceil(len(fit_rows) / cfg["batch"])
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, max_lr=cfg["lr"], total_steps=max_epochs * steps)
    gen = torch.Generator(device="cpu").manual_seed(seed)

    def forward(idx):
        seq = data.seq[data.uq[idx]] if use_seq else None
        return data.logbase[idx] + net(seq, T[idx], data.sec[idx])

    def predict():
        net.eval()
        with torch.no_grad():
            out = torch.cat([torch.exp(forward(eval_t[i:i + 8192])) for i in range(0, len(eval_t), 8192)])
        return out.cpu().numpy().astype(float)

    best = (float("inf"), 0, None)
    for ep in range(1, (epochs or max_epochs) + 1):
        net.train()
        perm = fit_t[torch.randperm(len(fit_t), generator=gen).to(data.dev)]
        t0, tot = time.time(), 0.0
        for i in range(0, len(perm), cfg["batch"]):
            idx = perm[i:i + cfg["batch"]]
            out = forward(idx)
            if cfg["loss"] == "log":
                loss = (out - torch.log(data.yt[idx])).abs().mean()
            else:                                                        # 直接以分鐘計的絕對誤差（除以 20 只是讓數字大小接近 1）
                loss = (torch.exp(out) - data.yt[idx]).abs().mean() / 20
            opt.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
            opt.step()
            sched.step()
            tot += loss.item() * len(idx)
        if epochs is None:
            p = predict()
            mae = float(np.abs(p - data.y[eval_rows]).mean())
            if log:
                log(f"      epoch {ep:2d}：訓練損失 {tot / len(perm):.4f}、驗證期平均絕對誤差 {mae:.2f}（{time.time() - t0:.0f} 秒）")
            if mae < best[0]:
                best = (mae, ep, p)
            elif ep - best[1] >= PATIENCE:
                break
    return (best[1], best[2]) if epochs is None else (epochs, predict())


# ---------- 報告 ----------

def gbm(F, col, cols, y, tr, va, cal, te):
    """梯度提升參考模型（extra_info.BEST）：回傳 (驗證期預測, 測試期預測)。"""
    import numpy as np
    idx, cat = [col[c] for c in cols], [cols.index("sec")]
    it, _ = md.fit_early(ei.BEST, 0, cat, F[np.ix_(tr, idx)], y[tr], F[np.ix_(va, idx)], y[va])
    pv, _ = md.fit_predict(ei.BEST, 0.5, 0, it, cat, F[np.ix_(tr, idx)], y[tr], F[np.ix_(va, idx)])
    pt, _ = md.fit_predict(ei.BEST, 0.5, 0, it, cat, F[np.ix_(cal, idx)], y[cal], F[np.ix_(te, idx)])
    return pv, pt


def run(path, trials, use_new, fast):
    import numpy as np
    import torch
    T0 = time.time()
    say = lambda msg: print(f"{msg}　［{(time.time() - T0) / 60:.1f} 分］")
    D = ei.build(path, path + ".extra.npz")
    F, y, names = D["F"], D["y"], [str(n) for n in D["names"]]
    col = {n: i for i, n in enumerate(names)}
    date, sid, bucket, is_test = D["date"], D["sid"], D["bucket"], D["is_test"]

    # 題目照 extra_info.build 的順序重排一次，拿每一題的發問時間來切序列
    r = bl.run(path)
    post = lambda xs: [x for x in xs if x["bucket"] != "開診前"]
    rows = post(r["cal"]) + post(r["test"])
    assert len(rows) == len(y) and all(x["sid"] == s_ for x, s_ in zip(rows, sid)) and np.allclose([x["actual"] for x in rows], y)
    by_id = {s["id"]: s for s in r["sessions"]}
    keep = np.ones(len(y), bool)
    if fast:
        keep = np.isin(sid, np.random.default_rng(0).choice(np.unique(sid), len(np.unique(sid)) // 20, replace=False))
    ev, where, wins, uq = {}, {}, [], np.zeros(len(y), np.int64)
    for i, x in enumerate(rows):
        if not keep[i]:
            continue
        k = (x["sid"], x["t"])
        if k not in where:
            if x["sid"] not in ev:
                ev[x["sid"]] = events(by_id[x["sid"]])
            where[k] = len(wins)
            wins.append(window(ev[x["sid"]], x["t"]))
        uq[i] = where[k]
    seqs = np.stack(wins)
    assert (seqs[:, :, 0] >= 0).all() and (seqs[:, -1, 1] == 1).all()        # 沒有未來的紀錄；最新一格一定有資料
    device = "mps" if torch.backends.mps.is_available() else "cpu"

    cal_days = sorted(set(date[~is_test]))
    in_val = np.isin(date, cal_days[-md.VAL_DAYS:])
    tr, va, te = np.flatnonzero(keep & ~is_test & ~in_val), np.flatnonzero(keep & ~is_test & in_val), np.flatnonzero(keep & is_test)
    cal = np.concatenate([tr, va])
    cols = list(md.NAMES + (ei.NEW if use_new else ()))
    yv, yt, BK = y[va], y[te], [b[2] for b in bl.BUCKETS]
    say(f"題目 {int(keep.sum())}（訓練 {len(tr)}、驗證 {len(va)}、測試 {len(te)}），不重複的序列 {len(seqs)} 段 × {SEQ_LEN} 筆 × {N_EVENT} 個數字；"
        f"表格特徵 {len(cols)} 個；裝置 {device}")
    full = Data(F, cols, col, y, seqs, uq, device)
    mini = Data(F, list(MINIMAL) + ["sec"], col, y, seqs, uq, device)
    max_ep = 3 if fast else EPOCHS
    seeds = SEEDS[:1] if fast else SEEDS

    gv, gt = gbm(F, col, cols, y, tr, va, cal, te)
    say(f"梯度提升參考模型：驗證期平均絕對誤差 {md.metrics(yv, gv)[0]:.2f}")

    def row(label, p, yy=yv, rows_=va, vs=gv):
        m = md.metrics(yy, p)
        e = np.abs(p - yy)
        return [label, f"{m[0]:.2f}", f"{m[1]:.2f}", fl.pc(m[2])] + [fl.pc(float(np.mean(e[bucket[rows_] == b] <= 10))) for b in BK] \
            + ["—" if vs is None else ei.boot(np.abs(vs - yy), e, sid[rows_])]

    HEAD = ["", "平均絕對誤差", "絕對誤差中位", "±10 分內"] + [f"{b} ±10" for b in BK] + ["比梯度提升（95% 區間）"]
    fit = lambda data, cfg, use_seq, key, seed=0, log=None: train(data, cfg, tr, va, key, use_seq, None, seed, max_ep, log)

    fl.section("1. 驗證期：三種組合（預設超參數）")
    body, t1 = [row("梯度提升參考模型", gv, vs=None)], time.time()
    ep_m, p_m = fit(full, DEFAULT, False, "tr", log=print)
    body.append(row(f"只有表格（多層感知器，最好在第 {ep_m} 個 epoch）", p_m))
    say(f"  只有表格：{md.metrics(yv, p_m)[0]:.2f}（{time.time() - t1:.0f} 秒）")
    ep_s, p_s = fit(mini, DEFAULT, True, "tr", log=print)
    body.append(row(f"只有序列＋題目的 {len(MINIMAL)} 個數字（第 {ep_s} 個 epoch）", p_s))
    say(f"  只有序列：{md.metrics(yv, p_s)[0]:.2f}")
    ep_d, p_d = fit(full, DEFAULT, True, "tr", log=print)
    body.append(row(f"序列＋表格（第 {ep_d} 個 epoch）", p_d))
    say(f"  序列＋表格：{md.metrics(yv, p_d)[0]:.2f}")
    print()
    fl.table(HEAD, body)

    fl.section(f"2. 驗證期：序列＋表格，隨機抽 {trials} 組超參數")
    rng = random.Random(0)
    cfgs = [dict(DEFAULT)] + [{k: rng.choice(v) for k, v in SPACE.items()} for _ in range(trials - 1)]
    res = [(ep_d, p_d)]
    for i, cfg in enumerate(cfgs[1:], 1):
        res.append(fit(full, cfg, True, "tr"))
        say(f"  第 {i} 組 {cfg}：{md.metrics(yv, res[-1][1])[0]:.2f}（第 {res[-1][0]} 個 epoch）")
    order = sorted(range(len(cfgs)), key=lambda i: md.metrics(yv, res[i][1])[0])
    print()
    fl.table(["組別", "最好的 epoch", "平均絕對誤差", "絕對誤差中位", "±10 分內"] + list(SPACE),
             [[i, res[i][0]] + [f"{v:.2f}" for v in md.metrics(yv, res[i][1])[:2]] + [fl.pc(md.metrics(yv, res[i][1])[2])]
              + [cfgs[i][k] for k in SPACE] for i in order])
    best, best_ep = cfgs[order[0]], res[order[0]][0]

    fl.section("3. 驗證期：挑出來的設定換隨機種子，再跟梯度提升取平均")
    runs = [res[order[0]]] + [fit(full, best, True, "tr", s) for s in seeds[1:]]
    nn_avg = np.exp(np.mean([np.log(p) for _, p in runs], axis=0))
    ws = [i / 10 for i in range(11)]
    mix = lambda w, a, b: np.exp(w * np.log(a) + (1 - w) * np.log(b))
    w_best = min(ws, key=lambda w: np.abs(mix(w, nn_avg, gv) - yv).mean())
    body = [row("梯度提升參考模型", gv, vs=None)] + [row(f"序列＋表格，種子 {s}", p) for s, (_, p) in zip(seeds, runs)]
    body += [row(f"序列＋表格，{len(runs)} 個種子平均", nn_avg), row("集成：一半序列模型、一半梯度提升", mix(0.5, nn_avg, gv)),
             row(f"集成：序列模型佔 {w_best:.1f}（這個權重是看驗證期挑的，數字偏樂觀）", mix(w_best, nn_avg, gv))]
    print()
    fl.table(HEAD, body)

    fl.section("4. 測試期（只評一次）：用訓練期＋驗證期重訓")
    tests = [train(full, best, cal, te, "cal", True, best_ep, s, max_ep)[1] for s in seeds]
    say(f"  重訓完成（{best}，{best_ep} 個 epoch）")
    nn_t = np.exp(np.mean([np.log(p) for p in tests], axis=0))
    body = [row("梯度提升參考模型", gt, yt, te, None)] + [row(f"序列＋表格，種子 {s}", p, yt, te, gt) for s, p in zip(seeds, tests)]
    body += [row(f"序列＋表格，{len(tests)} 個種子平均", nn_t, yt, te, gt), row("集成：一半一半", mix(0.5, nn_t, gt), yt, te, gt),
             row(f"集成：序列模型佔 {w_best:.1f}", mix(w_best, nn_t, gt), yt, te, gt)]
    print()
    fl.table(HEAD, body)
    e = lambda p: np.abs(p - yt)
    print("\n  依還差幾號：絕對誤差中位（±10 分內）")
    cell = lambda p, b: f"{np.median(e(p)[bucket[te] == b]):.1f} ({fl.pc(float(np.mean(e(p)[bucket[te] == b] <= 10)))})"
    fl.table(["", "梯度提升", "序列＋表格（種子平均）", f"集成（序列佔 {w_best:.1f}）"],
             [[b, cell(gt, b), cell(nn_t, b), cell(mix(w_best, nn_t, gt), b)] for b in BK])
    print(f"\n總時間 {(time.time() - T0) / 60:.0f} 分鐘")


# ---------- 自我檢查 ----------

def selftest():
    import numpy as np
    import torch
    t = datetime(2026, 11, 3, 8, 30)
    ob = lambda minute, cur, wait: {"ts": t + timedelta(minutes=minute), "cur": cur, "tot": 40, "wait": wait}
    s = {"time_flag": "A", "obs": [ob(-30, 0, 0), ob(0, 1, 2), ob(5, 3, 2), ob(5.5, 3, 4), ob(20, 45, 0)]}
    ev = events(s)
    assert ev[1].shape == (5, N_EVENT - 2)
    # 第三筆（08:35）：跟上一筆隔 5 分鐘、進度 3/40、前進 2 號、是真叫號；最後一筆超過最末號、不是真叫號
    assert np.allclose(ev[1][2, :5], [math.log1p(5), 3 / 40, math.log1p(2), 1, 0]) and tuple(ev[1][4, 3:5]) == (0, 1)
    assert np.isclose(ev[1][3, 6], 2 / 5) and ev[1][3, 3] == 0              # 第四筆只有待看人數 +2，燈號沒動
    w = window(ev, t + timedelta(minutes=6))                                 # 08:36 發問：只能看到前四筆
    assert w.shape == (SEQ_LEN, N_EVENT) and w[:, 1].sum() == 4 and (w[:SEQ_LEN - 4] == 0).all()
    assert np.isclose(w[-1, 0], math.log1p(0.5)) and np.isclose(w[-2, 0], math.log1p(1))      # 最新一筆是 30 秒前
    assert window(ev, t - timedelta(hours=1))[:, 1].sum() == 0               # 診次出現之前，一筆都看不到
    # 模型學得會嗎：答案只跟序列有關（等待 = 5 分鐘 × 序列裡有幾筆紀錄），表格特徵全是雜訊
    g = np.random.default_rng(0)
    n = 3000
    cnt = g.integers(1, 30, n)
    seqs = np.zeros((n, SEQ_LEN, N_EVENT), np.float32)
    for i, c in enumerate(cnt):
        seqs[i, SEQ_LEN - c:, 1] = 1
        seqs[i, SEQ_LEN - c:, 2:] = g.normal(size=(c, N_EVENT - 2)) * 0.1
    y = 5.0 * cnt
    F = np.column_stack([g.normal(size=(n, 2)), np.full(n, 20.0), g.integers(0, 3, n).astype(float)])
    col = {"a": 0, "b": 1, "base_pred": 2, "sec": 3}
    dev = "mps" if torch.backends.mps.is_available() else "cpu"            # 跟正式執行用同一種裝置，才抓得到裝置專屬的問題
    data = Data(F, ["a", "b", "base_pred", "sec"], col, y, seqs, np.arange(n), dev)
    fit_rows, eval_rows = np.arange(2400), np.arange(2400, n)
    for enc in ("gru", "transformer"):
        cfg = dict(DEFAULT, enc=enc, hidden=32, batch=128, lr=3e-3)
        ep, p = train(data, cfg, fit_rows, eval_rows, "t", True, None, 0, 12)
        naive = np.abs(np.median(y[fit_rows]) - y[eval_rows]).mean()
        assert np.abs(p - y[eval_rows]).mean() < naive / 3, (enc, np.abs(p - y[eval_rows]).mean(), naive)
        ep2, p2 = train(data, cfg, fit_rows, eval_rows, "t", True, ep, 0, 12)   # 固定 epoch 數重訓：同種子應該得到幾乎一樣的誤差
        assert ep2 == ep and abs(np.abs(p2 - y[eval_rows]).mean() / np.abs(p - y[eval_rows]).mean() - 1) < 0.2, enc
    _, p3 = train(data, dict(DEFAULT, hidden=32, batch=128), fit_rows, eval_rows, "t", False, None, 0, 6)   # 沒有序列就學不會
    assert np.abs(p3 - y[eval_rows]).mean() > naive * 0.6
    assert torch.isfinite(torch.tensor(p3)).all()
    print("selftest OK")


def main():
    ap = argparse.ArgumentParser(description="序列模型：直接讀燈號紀錄的神經網路")
    ap.add_argument("db", nargs="?", help="收集器的 SQLite 檔")
    ap.add_argument("--trials", type=int, default=10, help="序列＋表格抽幾組超參數（含預設那一組）")
    ap.add_argument("--new", action="store_true", help="表格特徵加上 extra_info.py 的新資訊")
    ap.add_argument("--fast", action="store_true", help="抽 5% 的診次、每個模型 3 個 epoch，只確認流程；數字不能用")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    sys.stdout.reconfigure(line_buffering=True)
    if a.selftest:
        return selftest()
    if not a.db:
        ap.error("請給資料庫路徑")
    run(a.db, 3 if a.fast else a.trials, a.new, a.fast)


if __name__ == "__main__":
    main()
