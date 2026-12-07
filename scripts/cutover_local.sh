#!/usr/bin/env bash
# 无 Docker 时的「回声端换 IPv4」本地演练栈（与 docker-compose 同一套模块/参数）。
#
# 与 scripts/serve_stack.sh 的区别：
#   - 起两个回声实例：旧址 127.0.0.1:9000（health :8090）、
#     新址 127.0.0.2:9000（health :8091，Linux 整个 127.0.0.0/8 都在 lo 上）；
#   - 两个转发器的 --echo-host 改为脚本化主机名 echo-cutover，
#     经 scripts/addr_shim/sitecustomize.py 在 getaddrinfo 边界读取
#     $CUTOVER_DIR/echo-addr.txt 指令，等效 DNS A 记录换址；
#   - 解析刷新间隔显式设为 1s（可由 --echo-resolve-interval 或
#     ECHO_RESOLVE_INTERVAL 覆盖），便于在十几秒的演练内观察恢复。
#
# 启动后：
#   1) 浏览器打开 http://127.0.0.1:8000
#   2) 表单填：切换 4s / 总时长 20s / 间隔 500ms / 等待 1000ms / 旧上限 12 / 新上限 24
#      （或用 node scripts/frontend_cutover_smoke.cjs 自动驱动页面）
#   3) 点「开始割接演练」，约 5–6s 后另开终端执行：
#        bash scripts/cutover_swap.sh new
#   4) 在原网页同一轮演练中观察：少量探测超时 → 地址面板切到 127.0.0.2
#      → 后续探测在新址恢复成功。
# 停止：Ctrl-C 或 kill 本脚本进程（trap 会清理全部子进程）；
#      也可 bash scripts/cutover_local_stop.sh。
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${VENV_PY:-${PY:-/tmp/drillvenv/bin/python}}"
DEMO_DIR="${CUTOVER_DIR:-/tmp/cutover-demo}"
LOGDIR="$DEMO_DIR/logs"
PID_DIR="$DEMO_DIR/pids"
DIRECTIVE="$DEMO_DIR/echo-addr.txt"
INTERVAL="${ECHO_RESOLVE_INTERVAL:-1}"
TIMEOUT="${ECHO_RESOLVE_TIMEOUT:-1.5}"

mkdir -p "$LOGDIR" "$PID_DIR"
printf 'OK 127.0.0.1\n' > "$DIRECTIVE"

if [ ! -x "$PY" ]; then
  echo "!! 找不到解释器 $PY（设置 VENV_PY=/path/to/python，需已装 fastapi/uvicorn）"
  exit 2
fi

PIDS=()
cleanup() {
  echo "[cutover-local] 清理进程: ${PIDS[*]:-}"
  kill "${PIDS[@]}" 2>/dev/null || true
  sleep 0.5
  kill -9 "${PIDS[@]}" 2>/dev/null || true
  rm -f "$PID_DIR"/*.pid 2>/dev/null || true
}
trap cleanup EXIT INT TERM

cd "$ROOT"
export PYTHONUNBUFFERED=1

start() { # name pidfile -- command...
  local name="$1" pidfile="$2"; shift 2
  "$@" >"$LOGDIR/$name.log" 2>&1 &
  local pid=$!
  PIDS+=("$pid")
  echo "$pid" > "$pidfile"
  echo "[cutover-local] started $name pid=$pid log=$LOGDIR/$name.log"
}

echo "[cutover-local] 旧回声 127.0.0.1:9000 health :8090"
ECHO_HOST=127.0.0.1 ECHO_PORT=9000 HEALTH_HOST=127.0.0.1 HEALTH_PORT=8090 \
  start echo-old "$PID_DIR/echo-old.pid" "$PY" -m app.echo_server

echo "[cutover-local] 新回声 127.0.0.2:9000 health :8091（换址后承接）"
ECHO_HOST=127.0.0.2 ECHO_PORT=9000 HEALTH_HOST=127.0.0.1 HEALTH_PORT=8091 \
  start echo-new "$PID_DIR/echo-new.pid" "$PY" -m app.echo_server

SHIM_PYTHONPATH="$ROOT/scripts/addr_shim:$ROOT"
echo "[cutover-local] fwd-old :9101 ctrl :8081 -> echo-cutover（shim，interval=${INTERVAL}s）"
PYTHONPATH="$SHIM_PYTHONPATH" ADDR_SHIM_FILE="$DIRECTIVE" ADDR_SHIM_HOST=echo-cutover \
  start fwd-old "$PID_DIR/fwd-old.pid" "$PY" -m app.forwarder --name old \
  --listen-port 9101 --echo-host echo-cutover --echo-port 9000 \
  --control-port 8081 --echo-resolve-interval "$INTERVAL" \
  --echo-resolve-timeout "$TIMEOUT"

echo "[cutover-local] fwd-new :9102 ctrl :8082 -> echo-cutover（shim，interval=${INTERVAL}s）"
PYTHONPATH="$SHIM_PYTHONPATH" ADDR_SHIM_FILE="$DIRECTIVE" ADDR_SHIM_HOST=echo-cutover \
  start fwd-new "$PID_DIR/fwd-new.pid" "$PY" -m app.forwarder --name new \
  --listen-port 9102 --echo-host echo-cutover --echo-port 9000 \
  --control-port 8082 --echo-resolve-interval "$INTERVAL" \
  --echo-resolve-timeout "$TIMEOUT"

echo "[cutover-local] web FastAPI :8000"
PYTHONPATH="$ROOT" \
FWD_OLD_HOST=127.0.0.1 FWD_OLD_PORT=9101 FWD_OLD_CTRL=http://127.0.0.1:8081 \
FWD_NEW_HOST=127.0.0.1 FWD_NEW_PORT=9102 FWD_NEW_CTRL=http://127.0.0.1:8082 \
  start web "$PID_DIR/web.pid" "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port 8000

wait_http() {
  local url="$1" i
  for i in $(seq 1 80); do
    if curl -sf -o /dev/null --max-time 2 "$url"; then return 0; fi
    sleep 0.5
  done
  echo "[cutover-local] 等待超时: $url"
  return 1
}

echo "[cutover-local] 等待服务就绪…"
wait_http http://127.0.0.1:8090/health || { tail -40 "$LOGDIR/echo-old.log"; exit 1; }
wait_http http://127.0.0.1:8091/health || { tail -40 "$LOGDIR/echo-new.log"; exit 1; }
wait_http http://127.0.0.1:8081/health || { tail -40 "$LOGDIR/fwd-old.log"; exit 1; }
wait_http http://127.0.0.1:8082/health || { tail -40 "$LOGDIR/fwd-new.log"; exit 1; }
wait_http http://127.0.0.1:8000/api/health || { tail -60 "$LOGDIR/web.log"; exit 1; }

cat <<'EOF'

[cutover-local] ✅ 本地换址演练栈已就绪
  网页入口：      http://127.0.0.1:8000
  换址动作：      bash scripts/cutover_swap.sh new   （演练跑到约 5–6s 时执行）
  其它换址指令：  bash scripts/cutover_swap.sh fail|slow|old
  状态核对：      curl -s http://127.0.0.1:8081/resolution | python3 -m json.tool
  日志目录：      /tmp/cutover-demo/logs
  停止栈：        bash scripts/cutover_local_stop.sh （或 Ctrl-C）
EOF

wait
