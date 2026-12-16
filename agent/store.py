#!/usr/bin/env python3
"""Agent 自己的資料庫：訂閱、通知紀錄、使用者回報。跟收集器的資料庫分開，Agent 不寫收集器那一份。

    python3 agent/store.py --selftest

個資（DESIGN.md §2，2026-11-28 改）
- 只存 LINE 使用者 ID、出門模式、訂閱的內容（日期、午別、診間、號碼、路程分鐘）。不存姓名、身分證、病歷號、位置。
- 訂閱結束時把那筆訂閱的使用者 ID 清掉，留下的紀錄認不出是誰（給事後評估用）。
- users 那一列（使用者 ID 和上次選的模式）會留著，下次訂閱不用再問；使用者說「刪除我的資料」就整個刪掉。
"""
import argparse
import json
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    line_id    TEXT PRIMARY KEY,
    mode       TEXT NOT NULL,            -- 少等／不過號
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS subscriptions (
    id          INTEGER PRIMARY KEY,
    line_id     TEXT,                    -- 結束後清成 NULL
    clinic_date TEXT NOT NULL,           -- YYYY-MM-DD
    time_flag   TEXT NOT NULL,           -- A=上午 P=下午
    room        TEXT NOT NULL,           -- 診間號
    section     TEXT,                    -- 科別代碼；同一個診間同時掛兩個科別時才填
    n           INTEGER NOT NULL,        -- 看診號
    travel      INTEGER NOT NULL,        -- 路程（分鐘）
    mode        TEXT NOT NULL,
    state       TEXT NOT NULL DEFAULT '{}',   -- monitor.tick 的狀態（JSON）
    active      INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL,
    ended_at    TEXT
);
CREATE TABLE IF NOT EXISTS notifications (
    id     INTEGER PRIMARY KEY,
    sub_id INTEGER NOT NULL,
    ts     TEXT NOT NULL,
    kind   TEXT NOT NULL,                -- leave／near／passed／called／ended／stale／doctor／deadline／drift／closing
    text   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS feedback (
    id     INTEGER PRIMARY KEY,
    sub_id INTEGER NOT NULL,
    ts     TEXT NOT NULL,
    kind   TEXT NOT NULL                 -- arrived（我到了）／called（已叫到）
);
"""


UPSERT_USER = "INSERT INTO users VALUES (?,?,?) ON CONFLICT(line_id) DO UPDATE SET mode=excluded.mode, updated_at=excluded.updated_at"


def open_db(path):
    db = sqlite3.connect(path, timeout=30, check_same_thread=False)      # linebot.py 的兩條執行緒共用，它自己上鎖
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def set_mode(db, line_id, mode, now):
    """記住這位使用者選的模式；進行中的訂閱也跟著換。"""
    with db:
        db.execute(UPSERT_USER, (line_id, mode, now))
        db.execute("UPDATE subscriptions SET mode=? WHERE line_id=? AND active=1", (mode, line_id))


def subscribe(db, line_id, clinic_date, time_flag, room, n, travel, mode, now, section=None):
    """新增訂閱並記住這位使用者選的模式。回傳訂閱編號。"""
    with db:
        db.execute(UPSERT_USER, (line_id, mode, now))
        return db.execute("INSERT INTO subscriptions (line_id, clinic_date, time_flag, room, section, n, travel, mode, created_at) "
                          "VALUES (?,?,?,?,?,?,?,?,?)", (line_id, clinic_date, time_flag, str(room), section, n, travel, mode, now)).lastrowid


def mode_of(db, line_id):
    """這位使用者上次選的模式；沒選過回 None（第一次要問）。"""
    r = db.execute("SELECT mode FROM users WHERE line_id=?", (line_id,)).fetchone()
    return r["mode"] if r else None


def active(db, line_id=None):
    """進行中的訂閱，state 已經解成 dict。給 line_id 就只回那位使用者的。"""
    return [dict(r, state=json.loads(r["state"])) for r in db.execute(
        "SELECT * FROM subscriptions WHERE active=1 AND (?1 IS NULL OR line_id=?1) ORDER BY id", (line_id,))]


def one(db, sub_id):
    """一筆訂閱（結束了的也可以），state 已經解成 dict。"""
    r = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
    return dict(r, state=json.loads(r["state"]))


def save(db, sub_id, state, notes, now, done=False):
    """一輪的結果：新的狀態、這一輪發出的通知 [(種類, 文字)]；done 就結束訂閱並清掉使用者 ID。"""
    with db:
        db.executemany("INSERT INTO notifications (sub_id, ts, kind, text) VALUES (?,?,?,?)", [(sub_id, now, k, t) for k, t in notes])
        db.execute("UPDATE subscriptions SET state=? WHERE id=?", (json.dumps(state, ensure_ascii=False), sub_id))
        if done:
            db.execute("UPDATE subscriptions SET active=0, ended_at=?, line_id=NULL WHERE id=?", (now, sub_id))


def feedback(db, sub_id, kind, now):
    with db:
        db.execute("INSERT INTO feedback (sub_id, ts, kind) VALUES (?,?,?)", (sub_id, now, kind))


def forget(db, line_id, now):
    """刪除我的資料：結束這位使用者進行中的訂閱、清掉 ID、刪掉 users 那一列。"""
    with db:
        db.execute("UPDATE subscriptions SET active=0, ended_at=COALESCE(ended_at, ?), line_id=NULL WHERE line_id=?", (now, line_id))
        db.execute("DELETE FROM users WHERE line_id=?", (line_id,))


def selftest():
    db, t = open_db(":memory:"), "2026-11-25T08:00:00+08:00"
    assert mode_of(db, "U1") is None
    a = subscribe(db, "U1", "2026-11-25", "A", 127, 30, 20, "少等", t)
    b = subscribe(db, "U1", "2026-11-25", "P", "55", 12, 45, "不過號", t)
    assert mode_of(db, "U1") == "不過號" and [s["id"] for s in active(db)] == [a, b] and active(db)[0]["room"] == "127"
    c = subscribe(db, "U2", "2026-11-25", "A", "2892", 5, 10, "少等", t, section="PEDO")
    assert [s["id"] for s in active(db, "U2")] == [c] and active(db, "U2")[0]["section"] == "PEDO" and active(db, "U1")[0]["section"] is None
    set_mode(db, "U2", "不過號", t)                          # 換模式：進行中的訂閱跟著換，別人的不動
    assert active(db, "U2")[0]["mode"] == "不過號" and active(db, "U1")[0]["mode"] == "少等"
    save(db, c, {}, [], t, done=True)
    assert one(db, c)["active"] == 0 and one(db, c)["n"] == 5 and one(db, a)["state"] == {}
    save(db, a, {"left": True}, [("leave", "現在出門")], t)
    assert active(db)[0]["state"] == {"left": True} and db.execute("SELECT count(*) FROM notifications").fetchone()[0] == 1
    save(db, a, {"left": True}, [], t, done=True)            # 結束：不再是進行中，使用者 ID 清掉，模式還記得
    assert [s["id"] for s in active(db)] == [b] and db.execute("SELECT line_id FROM subscriptions WHERE id=?", (a,)).fetchone()[0] is None
    assert mode_of(db, "U1") == "不過號"
    forget(db, "U1", t)                                      # 刪除我的資料：什麼都認不出來了
    assert active(db) == [] and mode_of(db, "U1") is None
    assert db.execute("SELECT count(*) FROM subscriptions WHERE line_id IS NOT NULL").fetchone()[0] == 0
    print("selftest OK")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--selftest", action="store_true")
    if ap.parse_args().selftest:
        selftest()
    else:
        ap.error("這個檔只給其他程式匯入；自我檢查用 --selftest")
