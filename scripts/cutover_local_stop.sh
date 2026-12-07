#!/usr/bin/env bash
# 停止 scripts/cutover_local.sh 启动的本地换址演练栈（按 pidfile 清理）。
set -u
DEMO_DIR="${CUTOVER_DIR:-/tmp/cutover-demo}"
PID_DIR="$DEMO_DIR/pids"

for pidfile in "$PID_DIR"/*.pid; do
  [ -e "$pidfile" ] || continue
  name="$(basename "$pidfile" .pid)"
  pid="$(cat "$pidfile" 2>/dev/null || true)"
  if [ -n "${pid:-}" ] && kill -0 "$pid" 2>/dev/null; then
    kill -TERM "$pid" 2>/dev/null || true
    echo "[cutover-stop] TERM $name pid=$pid"
  fi
done

sleep 0.8
for pidfile in "$PID_DIR"/*.pid; do
  [ -e "$pidfile" ] || continue
  pid="$(cat "$pidfile" 2>/dev/null || true)"
  if [ -n "${pid:-}" ] && kill -0 "$pid" 2>/dev/null; then
    kill -KILL "$pid" 2>/dev/null || true
    echo "[cutover-stop] KILL $name pid=$pid"
  fi
done

# 兜底：清理可能残留的本栈模块进程（端口已释放则无副作用）。
pkill -f "app.forwarder --name old.*echo-cutover" 2>/dev/null || true
pkill -f "app.forwarder --name new.*echo-cutover" 2>/dev/null || true
rm -f "$PID_DIR"/*.pid 2>/dev/null || true
echo "[cutover-stop] done"
