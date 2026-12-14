#!/usr/bin/env bash
# 在 Mac 上執行（從哪個目錄都可以）。
#   agent/deploy/deploy.sh vm       把 Agent 裝到 VM 或更新它。不碰收集器。
#   agent/deploy/deploy.sh front    開防火牆規則（只准內部網段連 VM 的 8080）、部署 Cloud Run 入口，印出 Webhook 網址
# 第一次：在專案根目錄的 .env 填 LINE 的兩個金鑰（LINE_CHANNEL_SECRET、LINE_CHANNEL_ACCESS_TOKEN；這個檔不進版本庫），
# 先 vm（會把 .env 放到 VM 的 /etc/vghtc-agent.env 並啟動服務），再 front，
# 把印出來的網址貼到 LINE Developers Console 的 Webhook URL，按 Verify。
set -euo pipefail
export CLOUDSDK_ACTIVE_CONFIG_NAME=nchu
cd "$(dirname "$0")/../.."

PROJECT=${PROJECT:-vghtc-calllight-2026}
REGION=us-west1
ZONE=us-west1-b
VM=vghtc-collector
BUCKET=gs://$PROJECT
BUNDLE=${BUNDLE:-data/bundle_2026-11-16.pkl}
PORT=8080
g() { gcloud --project="$PROJECT" "$@"; }

case "${1:-}" in
vm)
  [ -f "$BUNDLE" ] || { echo "找不到模型檔 $BUNDLE" >&2; exit 1; }
  SSH=(g compute ssh "$VM" --zone="$ZONE" --tunnel-through-iap --quiet)
  SCP=(g compute scp --zone="$ZONE" --tunnel-through-iap --quiet)
  "${SSH[@]}" --command="rm -rf /tmp/vghtc-agent && mkdir -m 700 /tmp/vghtc-agent && mkdir /tmp/vghtc-agent/agent /tmp/vghtc-agent/analysis"
  if grep -q '^LINE_CHANNEL_SECRET=.' .env 2>/dev/null && grep -q '^LINE_CHANNEL_ACCESS_TOKEN=.' .env; then
    "${SCP[@]}" .env "$VM:/tmp/vghtc-agent/line.env"        # install.sh 會收進 /etc/vghtc-agent.env，再把這一份刪掉
  else
    echo "專案根目錄的 .env 還沒填 LINE 的金鑰：這次只安裝，不會動 VM 上原本的金鑰。"
  fi
  "${SCP[@]}" agent/*.py agent/*.json agent/*.html agent/requirements.txt "$VM:/tmp/vghtc-agent/agent/"
  "${SCP[@]}" collector/analysis/*.py collector/analysis/*.json "$VM:/tmp/vghtc-agent/analysis/"
  "${SCP[@]}" "$BUNDLE" agent/deploy/install.sh "$VM:/tmp/vghtc-agent/"
  "${SSH[@]}" --command="sudo BUNDLE=$(basename "$BUNDLE") BUCKET=$BUCKET bash /tmp/vghtc-agent/install.sh /tmp/vghtc-agent"
  echo "完成。看 log：gcloud compute ssh $VM --configuration=nchu --zone=$ZONE --tunnel-through-iap -- journalctl -u vghtc-agent -f"
  ;;
front)
  IP=$(g compute instances describe "$VM" --zone="$ZONE" --format='get(networkInterfaces[0].networkIP)')
  SA=vghtc-front@$PROJECT.iam.gserviceaccount.com
  # Cloud Run 經 VPC 出來的流量，來源是整個子網路的範圍（Direct VPC egress 不能用 network tag 當來源）
  g compute firewall-rules describe vghtc-allow-front >/dev/null 2>&1 \
    || g compute firewall-rules create vghtc-allow-front --network=vghtc-net --direction=INGRESS \
         --allow="tcp:$PORT" --source-ranges=10.10.0.0/24 --target-service-accounts="vghtc-vm@$PROJECT.iam.gserviceaccount.com"
  g iam service-accounts describe "$SA" >/dev/null 2>&1 \
    || g iam service-accounts create vghtc-front --display-name="vghtc-front（LINE Webhook 入口，不需要任何權限）"
  # --no-invoker-iam-check：LINE 不會帶 Google 的身分，要讓任何人都能呼叫；擋不擋由 VM 上的簽章檢查決定
  g run deploy vghtc-front --source agent/front --region="$REGION" --service-account="$SA" \
    --network=vghtc-net --subnet=vghtc-subnet --vpc-egress=private-ranges-only \
    --set-env-vars="AGENT_URL=http://$IP:$PORT/" --no-invoker-iam-check --ingress=all --max-instances=2 --quiet
  echo "Webhook URL："
  g run services describe vghtc-front --region="$REGION" --format='value(status.url)'
  ;;
*)
  sed -n '2,6p' "$0"; exit 1 ;;
esac
