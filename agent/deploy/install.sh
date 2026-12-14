#!/usr/bin/env bash
# 在 VM 上以 root 執行：安裝／更新 Agent（LINE Bot＋監看迴圈）。可重複執行。由 deploy.sh vm 呼叫。
#   sudo BUNDLE=bundle_2026-11-16.pkl BUCKET=gs://xxx bash install.sh /tmp/vghtc-agent
#
# 不碰收集器：不重啟 vghtc-collector、不改 /opt/vghtc 裡的任何東西，只用唯讀連線讀它的資料庫。
# 裝好之後先跑自我檢查、載入模型、讀一次真的資料庫；任何一步失敗就停在那裡，不會啟動服務。
set -euo pipefail
SRC=${1:-/tmp/vghtc-agent}
BUNDLE=${BUNDLE:?需要 BUNDLE，例如 bundle_2026-11-16.pkl}
BUCKET=${BUCKET:?需要 BUCKET，例如 gs://vghtc-calllight-2026}
DIR=/opt/vghtc-agent
ENVF=/etc/vghtc-agent.env
CDB=/opt/vghtc/data/vghtc_calllight.db
PY=$DIR/venv/bin/python

id vghtc >/dev/null                      # 收集器裝過才有這個帳號
[ -f "$CDB" ] || { echo "找不到收集器的資料庫 $CDB" >&2; exit 1; }

# 1 GB 的機器：加 1 GB swap，裝函式庫和載模型時才不會擠到收集器
if ! swapon --show | grep -q .; then
  [ -f /swapfile ] || { fallocate -l 1G /swapfile; chmod 600 /swapfile; mkswap /swapfile >/dev/null; }
  swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
dpkg -s python3-venv >/dev/null 2>&1 || { apt-get update -q; apt-get install -y -q python3-venv; }

# 目錄的排法和版本庫一樣（agent/ 和 collector/analysis/），estimate.py 用相對路徑找分析程式
mkdir -p "$DIR/agent" "$DIR/collector/analysis" "$DIR/data"
install -m 644 "$SRC"/agent/* "$DIR/agent/"
install -m 644 "$SRC"/analysis/* "$DIR/collector/analysis/"
install -m 644 "$SRC/$BUNDLE" "$DIR/data/"
chown -R vghtc:vghtc "$DIR/data"
chmod -f 600 "$DIR"/data/agent.db* || true      # 之前建的檔也收緊（裡面有 LINE 使用者 ID）
[ -x "$PY" ] || python3 -m venv "$DIR/venv"
nice -n 10 "$DIR/venv/bin/pip" install -q --no-cache-dir --disable-pip-version-check -r "$DIR/agent/requirements.txt"

echo "== 檢查（失敗就不啟動）"
cd "$DIR"
run() { sudo -u vghtc nice -n 10 "$PY" "$@"; }
run agent/store.py --selftest
run agent/linebot.py --selftest
run -c "import sys; sys.path.insert(0, 'agent'); import estimate as es; es.load('data/$BUNDLE'); print('模型載入 OK')"
run agent/estimate.py context "$CDB" "$(TZ=Asia/Taipei date +%F)"      # 讀真的資料庫（唯讀）：看要多久、吃多少記憶體

# LINE 的金鑰：只放在這個檔，不進版本庫。deploy.sh 有帶來（Mac 上填好的 .env）就換上，用完把帶來的那一份刪掉；
# 沒帶來就留著原本的；第一次安裝又沒帶來，先建一個空的
if [ -f "$SRC/line.env" ]; then
  install -m 640 -o root -g vghtc "$SRC/line.env" "$ENVF"
  rm -f "$SRC/line.env"
fi
if [ ! -f "$ENVF" ]; then
  printf 'LINE_CHANNEL_SECRET=\nLINE_CHANNEL_ACCESS_TOKEN=\n' > "$ENVF"
  chown root:vghtc "$ENVF"
  chmod 640 "$ENVF"
fi

cat > /etc/systemd/system/vghtc-agent.service <<UNIT
[Unit]
Description=VGHTC queue agent (LINE bot + monitor loop)
After=network-online.target
Wants=network-online.target

[Service]
User=vghtc
WorkingDirectory=$DIR
EnvironmentFile=$ENVF
Environment=PYTHONUNBUFFERED=1
ExecStart=$PY $DIR/agent/linebot.py serve $CDB $DIR/data/$BUNDLE $DIR/data/agent.db --port 8080
Restart=always
RestartSec=30
# 吃太多記憶體就由 systemd 重啟它，不讓它拖累收集器
MemoryMax=550M
Nice=5
# Agent 的資料庫裡有 LINE 使用者 ID：新建的檔只有服務帳號讀得到
UMask=0077

[Install]
WantedBy=multi-user.target
UNIT

# Agent 自己的資料庫（訂閱、通知、回報）每天備份到 bucket 的 agent/ 底下；使用者測試的結果只有這一份
cat > "$DIR/backup.sh" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
DB=/opt/vghtc-agent/data/agent.db
[ -f "$DB" ] || exit 0
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
f=$tmp/agent_$(TZ=Asia/Taipei date +%F).db
python3 -c 'import sqlite3, sys; s = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True); d = sqlite3.connect(sys.argv[2]); s.backup(d); d.close()' "$DB" "$f"
gzip "$f"
gcloud storage cp "$f.gz" "$BUCKET/agent/"
SH
cat > /etc/systemd/system/vghtc-agent-backup.service <<UNIT
[Unit]
Description=VGHTC agent database backup

[Service]
Type=oneshot
Environment=BUCKET=$BUCKET
ExecStart=/bin/bash $DIR/backup.sh
UNIT
cat > /etc/systemd/system/vghtc-agent-backup.timer <<UNIT
[Unit]
Description=Run vghtc-agent-backup daily at 23:40 (Asia/Taipei)

[Timer]
OnCalendar=*-*-* 23:40:00
Persistent=true

[Install]
WantedBy=timers.target
UNIT

systemctl daemon-reload
systemctl enable --now vghtc-agent-backup.timer
if grep -q '^LINE_CHANNEL_SECRET=.' "$ENVF" && grep -q '^LINE_CHANNEL_ACCESS_TOKEN=.' "$ENVF"; then
  systemctl enable vghtc-agent.service
  systemctl restart vghtc-agent.service
  sleep 8
  systemctl --no-pager --lines=5 status vghtc-agent.service || true
else
  echo "還沒填 LINE 的金鑰，服務沒有啟動。在 Mac 上專案根目錄的 .env 填好兩行，再執行一次 agent/deploy/deploy.sh vm"
fi
systemctl is-active vghtc-collector      # 最後確認收集器還在跑
