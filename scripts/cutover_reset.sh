#!/usr/bin/env bash
# 把 scripts/cutover_local.sh 的栈恢复到「换址前」状态，便于重复演练：
#   - 确保旧回声 127.0.0.1:9000（health :8090）在运行（不在则重新拉起）；
#   - 确保新回声 127.0.0.2:9000（health :8091）在运行；
#   - 指令文件写回 OK 127.0.0.1 并通知两路转发器立即重解析。
# 注意：转发器与 web 始终不重启。
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${VENV_PY:-${PY:-/tmp/drillvenv/bin/python}}"
DEMO_DIR="${CUTOVER_DIR:-/tmp/cutover-demo}"
LOGDIR="$DEMO_DIR/logs"
PID_DIR="$DEMO_DIR/pids"
DIRECTIVE="$DEMO_DIR/echo-addr.txt"
mkdir -p "$LOGDIR" "$PID_DIR"

alive_pidfile() { # $1 pidfile -> 0 if pid alive
  local pf="$1" pid
  [ -f "$pf" ] || return 1
  pid="$(cat "$pf" 2>/dev/null || true)"
  [ -n "${pid:-}" ] && kill -0 "$pid" 2>/dev/null
}

ensure_echo() { # name bind_ip health_port pidfile
  local name="$1" bind_ip="$2" hp="$3" pf="$4"
  if alive_pidfile "$pf"; then
    echo "[cutover-reset] $name 已在运行 pid=$(cat "$pf")"
    return 0
  fi
  ECHO_HOST="$bind_ip" ECHO_PORT=9000 HEALTH_HOST=127.0.0.1 HEALTH_PORT="$hp" \
    nohup "$PY" -m app.echo_server >"$LOGDIR/$name.log" 2>&1 &
  local pid=$!
  echo "$pid" > "$pf"
  echo "[cutover-reset] 重新拉起 $name pid=$pid @ $bind_ip:9000 health :$hp"
  for _ in $(seq 1 40); do
    curl -sf -o /dev/null --max-time 2 "http://127.0.0.1:$hp/health" && return 0
    sleep 0.25
  done
  echo "[cutover-reset] 警告：$name 健康检查未通过，见 $LOGDIR/$name.log"
}

ensure_echo echo-old 127.0.0.1 8090 "$PID_DIR/echo-old.pid"
ensure_echo echo-new 127.0.0.2 8091 "$PID_DIR/echo-new.pid"

printf 'OK 127.0.0.1\n' > "$DIRECTIVE"
echo "[cutover-reset] 解析指令已写回 OK 127.0.0.1"
for port in 8081 8082; do
  curl -sf -X POST --max-time 6 "http://127.0.0.1:$port/resolve" >/dev/null \
    && echo "[cutover-reset] fwd :$port 已重解析回旧址" \
    || echo "[cutover-reset] 警告：fwd :$port /resolve 不可用（栈是否已启动？）"
done
echo "[cutover-reset] 就绪：可重新开始一轮换址演练"
