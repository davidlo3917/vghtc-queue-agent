#!/usr/bin/env python3
"""把 Claude Code 的對話紀錄（~/.claude/projects/**/*.jsonl）匯出成 Markdown，用來繳交開發 log。

    python3 tools/export_chat_log.py                     # 匯出路徑含 vghtc 的專案到 ./chat-log/
    python3 tools/export_chat_log.py --match vghtc --out ~/Downloads/VGHTC/chat-log
    python3 tools/export_chat_log.py --mask-file data/chat_log_masks.txt   # 多遮自己列的字
    python3 tools/export_chat_log.py --list              # 只列出找得到的專案
    python3 tools/export_chat_log.py --selftest

只讀不改原始紀錄。每場對話一個檔，依時間排序，另有 README.md 目錄。
保留使用者與 Claude 的文字；工具呼叫只留一行摘要，工具的輸出不匯出（可能很長，也可能帶到資料）。
金鑰、權杖、電子郵件、LINE 使用者 ID、家目錄會遮掉。遮罩靠樣式比對，不保證抓到全部，繳交前請自己再看一遍。
只用標準函式庫。
"""
import argparse, json, re, sys
from datetime import datetime
from pathlib import Path

MASKS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "[已遮：私鑰]"),
    (re.compile(r"\b(sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|AIza[\w-]{30,}|ya29\.[\w.-]+|xox[abpr]-[\w-]+)"), "[已遮：金鑰]"),
    (re.compile(r"(?i)\b((?:[a-z]+_)*(?:secret|token|password|passwd|api_?key|access_?key)(?:_[a-z]+)*)(\s*[=:]\s*[\"']?)(?!\[已遮)[^\s\"',;]{6,}"), r"\1\2[已遮]"),
    (re.compile(r"(?i)\bbearer\s+[\w.~+/=-]{12,}"), "Bearer [已遮]"),
    (re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{120,}={0,2}"), "[已遮：長字串]"),
    (re.compile(r"\bU[0-9a-f]{32}\b"), "[已遮：LINE ID]"),
    (re.compile(r"\b[0-9A-F]{6}-[0-9A-F]{6}-[0-9A-F]{6}\b"), "[已遮：帳單帳戶]"),
    (re.compile(r"[\w-]+\.a\.run\.app"), "[已遮].a.run.app"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+\w"), "[已遮：email]"),
    (re.compile(r"/(?:Users|home)/[^/\s\"']+"), "~"),
]


def mask(s):
    for rx, to in MASKS:
        s = rx.sub(to, s)
    return s


def blocks(content):
    """一則訊息 → [(種類, 文字)]。字串內容和區塊清單兩種格式都認。"""
    if isinstance(content, str):
        return [("text", content)] if content.strip() else []
    out = []
    for b in content or []:
        if b.get("type") == "text" and b.get("text", "").strip():
            out.append(("text", b["text"]))
        elif b.get("type") == "tool_use":
            i = b.get("input") or {}
            hint = i.get("description") or i.get("file_path") or i.get("command") or i.get("pattern") or i.get("url") or ""
            out.append(("tool", f"{b.get('name', '工具')}：{' '.join(str(hint).split())[:140]}"))
    return out


def turns(lines):
    """逐行讀 jsonl，回傳 [(時間, 角色, 區塊)]。略過子代理、系統訊息、讀不懂的行。"""
    out = []
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("type") not in ("user", "assistant") or r.get("isMeta") or r.get("isSidechain"):
            continue
        bs = blocks((r.get("message") or {}).get("content"))
        bs = [(k, re.sub(r"<system-reminder>.*?</system-reminder>", "", t, flags=re.S).strip()) for k, t in bs]
        bs = [(k, t) for k, t in bs if t]
        if bs:
            out.append((r.get("timestamp", ""), r["type"], bs))
    return out


def local(ts):
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return ts


def render(ts, title):
    out, last = [f"# {title}", ""], None
    for t, role, bs in ts:
        if role != last:
            out += [f"## {'使用者' if role == 'user' else 'Claude'}（{local(t)}）", ""]
            last = role
        for k, x in bs:
            out += [f"> 🔧 {mask(x)}" if k == "tool" else mask(x), ""]
    return "\n".join(out)


def selftest():
    fake = "LINE_CHANNEL_SECRET=" + "a1" * 16
    assert "a1a1" not in mask(fake) and "a1a1" not in mask("Authorization: Bearer " + "a1" * 20)
    assert mask("U" + "0f" * 16) == "[已遮：LINE ID]" and mask("/Users/someone/x.py") == "~/x.py"
    assert mask("還差 20 號，token 是憑證的意思") == "還差 20 號，token 是憑證的意思"
    assert mask("billingAccounts/0A1B2C-3D4E5F-6A7B8C") == "billingAccounts/[已遮：帳單帳戶]" and "abc-xyz" not in mask("https://abc-xyz-uw.a.run.app/liff/")
    rows = [{"type": "user", "timestamp": "2026-12-14T01:00:00Z", "message": {"content": "你好<system-reminder>x</system-reminder>"}},
            {"type": "assistant", "timestamp": "2026-12-14T01:00:05Z", "message": {"content": [{"type": "text", "text": "嗨"}, {"type": "tool_use", "name": "Bash", "input": {"description": "跑測試"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "不匯出"}]}}, {"type": "summary"}]
    ts = turns([json.dumps(r) for r in rows] + ["壞掉的行"])
    text = render(ts, "t")
    assert len(ts) == 2 and "你好" in text and "Bash：跑測試" in text and "不匯出" not in text and "system-reminder" not in text
    print("ok")


def main():
    a = argparse.ArgumentParser(description="匯出 Claude Code 對話紀錄")
    a.add_argument("--src", default="~/.claude/projects"); a.add_argument("--match", default="vghtc")
    a.add_argument("--out", default="chat-log"); a.add_argument("--list", action="store_true"); a.add_argument("--selftest", action="store_true")
    a.add_argument("--mask-file", help="自己要多遮的字，一行一個正規表示式（例如公司名稱）；這個檔不要進版本庫")
    a = a.parse_args()
    if a.selftest:
        return selftest()
    if a.mask_file:
        MASKS.extend((re.compile(p), "[已遮]") for p in Path(a.mask_file).expanduser().read_text(encoding="utf-8").split("\n") if p.strip())
    src = Path(a.src).expanduser()
    if not src.is_dir():
        sys.exit(f"找不到 {src}。這台電腦可能沒有用過 Claude Code，或紀錄已被清掉。")
    dirs = sorted(d for d in src.iterdir() if d.is_dir())
    if a.list:
        return print("\n".join(f"{len(list(d.glob('*.jsonl'))):4d} 場  {d.name}" for d in dirs))
    got = []
    for d in dirs:
        if a.match.lower() in d.name.lower():
            for f in d.glob("*.jsonl"):
                with open(f, encoding="utf-8", errors="replace") as fh:
                    ts = turns(fh)
                if ts:
                    got.append((ts[0][0], ts))
    if not got:
        sys.exit(f"沒有路徑含「{a.match}」的對話。用 --list 看有哪些專案，再用 --match 指定。")
    out = Path(a.out).expanduser(); out.mkdir(parents=True, exist_ok=True)
    index = ["# 對話開發 log", "", f"共 {len(got)} 場，由 tools/export_chat_log.py 從 Claude Code 的紀錄匯出。工具輸出未匯出，金鑰與個人識別資料已遮。", "",
             "| # | 開始時間 | 則數 | 第一句 |", "|---|---|---|---|"]
    for n, (t, ts) in enumerate(sorted(got, key=lambda x: x[0]), 1):
        first = next((x for _, r, bs in ts if r == "user" for k, x in bs if k == "text"), "")
        name = f"{n:02d}_{local(t)[:10]}.md"
        (out / name).write_text(render(ts, f"第 {n} 場對話"), encoding="utf-8")
        index.append(f"| [{n:02d}]({name}) | {local(t)} | {len(ts)} | {mask(' '.join(first.split())[:60]).replace('|', '／')} |")
    (out / "README.md").write_text("\n".join(index) + "\n", encoding="utf-8")
    print(f"匯出 {len(got)} 場到 {out}。繳交前請自己再看一遍有沒有不該公開的內容。")


if __name__ == "__main__":
    main()
