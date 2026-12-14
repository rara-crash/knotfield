#!/bin/sh
# KNOTFIELD かんたんセットアップ
#   unzip して bash setup.sh を実行するだけ:
#   ハブ起動 -> 参加者登録とトークン発行 -> 契約テスト -> ダッシュボード生成
# 参加者を変えたいとき:  KF_AGENTS="coordinator:mcp reviewer:mcp remote:rest" bash setup.sh
# ポートを変えたいとき:  KF_PORT=8791 bash setup.sh
set -e
cd "$(dirname "$0")"
PORT="${KF_PORT:-8790}"
URL="http://127.0.0.1:${PORT}"
COORDINATOR="${KF_COORDINATOR_ROLE:-coordinator}"
AGENTS="${KF_AGENTS:-${COORDINATOR}:mcp}"

command -v python3 >/dev/null 2>&1 || { echo "python3 が必要です (3.10以上、検証済みは3.12)"; exit 1; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || { echo "Python 3.10以上が必要です (検証済みは3.12)"; exit 1; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' || echo "注意: Python 3.10/3.11 は未検証です (検証済みは3.12)"
mkdir -p data

healthy() {
  python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('$URL/health', timeout=2).status==200 else 1)" 2>/dev/null
}

if healthy; then
  echo "[1/3] ハブは既に起動しています ($URL)"
else
  echo "[1/3] ハブを起動します ($URL)"
  nohup python3 src/kf_core/server.py --host 127.0.0.1 --port "$PORT" \
      --db data/kf-core.sqlite3 > data/kf-core.log 2>&1 &
  echo $! > data/kf-core.pid
  i=0
  while [ $i -lt 20 ]; do healthy && break; i=$((i+1)); sleep 0.5; done
  healthy || { echo "起動に失敗しました。data/kf-core.log を見てください"; exit 1; }
fi

echo "[2/3] 参加者の登録・トークン発行・契約テスト"
# shellcheck disable=SC2086
python3 src/control/setup.py --url "$URL" --endpoint "$URL/mcp" --agents $AGENTS

echo "[3/3] ダッシュボード生成"
python3 src/control/dashboard.py || { echo "ダッシュボード生成に失敗しました"; exit 1; }

echo ""
echo "SETUP COMPLETE"
echo "  ハブ:         $URL  (健康確認: $URL/health)"
echo "  ダッシュボード: data/dashboard.html"
echo "  止め方:       kill \$(cat data/kf-core.pid)  ※systemd 常駐は deploy/ 参照"
