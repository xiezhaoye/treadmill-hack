#!/usr/bin/env bash
# 在 5095（N5095，24h 常开）上安装「跑步机 BLE 断连取证器」systemd 用户服务
# 用法：./tools/install-ble-watch.sh
set -euo pipefail

HOST="${HOST:-5095}"
DIR="${DIR:-treadmill-web}"
UNIT="treadmill-ble-watch.service"

echo "==> 同步脚本到 $HOST:~/$DIR"
scp -q tools/ble-watch.py "$HOST:$DIR/ble-watch.py"
scp -q tools/treadmill-ble-watch.service "$HOST:$DIR/$UNIT"
ssh "$HOST" "chmod +x $DIR/ble-watch.py && mkdir -p $DIR/logs"

echo "==> 安装 systemd 用户服务"
ssh "$HOST" "cp $DIR/$UNIT ~/.config/systemd/user/$UNIT && \
  export XDG_RUNTIME_DIR=/run/user/\$(id -u) && \
  systemctl --user daemon-reload && \
  systemctl --user enable --now $UNIT && \
  sleep 2 && systemctl --user is-active $UNIT"

echo "==> 完成。日志在 $HOST:~/$DIR/logs/ble-YYYY-MM-DD.log"
echo "   实时看：ssh $HOST 'tail -f ~/$DIR/logs/ble-\$(date +%F).log'"
