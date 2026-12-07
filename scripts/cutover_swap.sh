#!/usr/bin/env bash
# 本地无 Docker 环境下模拟「回声端更换 IPv4」的换址动作。
#
# 前置：已用 scripts/cutover_local.sh 起好整套本地演练栈
#   - 旧回声实例绑定 127.0.0.1:9000（pid 记录在 $CUTOVER_DIR/pids/echo-old.pid）
#   - 新回声实例绑定 127.0.0.2:9000（pid 记录在 pids/echo-new.pid，常驻待命）
#   - 两个转发器通过 addr_shim 的 sitecustomize 把主机名 echo-cutover
#     的 A 记录解析交给 $CUTOVER_DIR/echo-addr.txt 指令文件
#
# 用法：
#   bash scripts/cutover_swap.sh new      # 【换址演练】停旧实例 -> 制造约
#                                         # OUTAGE_S 秒旧址不可达窗口 ->
#                                         # 解析切到 127.0.0.2 -> 立即通知
#                                         # 两路转发器重解析
#   bash scripts/cutover_swap.sh old      # 把解析切回 127.0.0.1（旧实例需仍在）
#   bash scripts/cutover_swap.sh fail     # 令 DNS 暂时失败（验证 last-good 粘滞）
#   bash scripts/cutover_swap.sh slow     # 令 DNS 慢 1.5s 后返回 127.0.0.2
#
# 换址过程中转发器与网页演练都不重启；在 http://127.0.0.1:8000 的同一轮
# 演练里可看到少量探测超时后，后续探测在新址恢复成功。
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEMO_DIR="${CUTOVER_DIR:-/tmp/cutover-demo}"
DIRECTIVE="$DEMO_DIR/echo-addr.txt"
PID_DIR="$DEMO_DIR/pids"
OLD_IP="${OLD_ECHO_IP:-127.0.0.1}"
NEW_IP="${NEW_ECHO_IP:-127.0.0.2}"
OUTAGE_S="${OUTAGE_S:-1.2}"
MODE="${1:-new}"

log() { echo "[cutover-swap] $*"; }

write_directive() { # $1 = 整行指令
  local tmp="$DIRECTIVE.tmp.$$"
  printf '%s\n' "$1" > "$tmp"
  mv "$tmp" "$DIRECTIVE"   # 原子替换，转发器每次解析都读到完整一行
}

kick_resolvers() {
  if [ "${NO_KICK:-0}" = "1" ]; then return 0; fi
  # 注意：不加引号，让默认值 "8081 8082" 按空白拆成两个端口。
  for port in ${FWD_CTRL_PORTS:-8081 8082}; do
    if curl -sf -X POST --max-time 6 "http://127.0.0.1:$port/resolve" >/dev/null 2>&1; then
      log "已通知 fwd ctrl :$port 立即重解析"
    else
      log "警告：fwd :$port /resolve 调用失败（周期刷新仍会按间隔自动生效）"
    fi
  done
}

case "$MODE" in
  new)
    log "模拟旧回声实例（$OLD_IP:9000）停止"
    if [ -f "$PID_DIR/echo-old.pid" ]; then
      old_pid="$(cat "$PID_DIR/echo-old.pid" 2>/dev/null || true)"
      if [ -n "${old_pid:-}" ] && kill -0 "$old_pid" 2>/dev/null; then
        kill -TERM "$old_pid" 2>/dev/null || true
        for _ in $(seq 1 20); do kill -0 "$old_pid" 2>/dev/null || break; sleep 0.1; done
        kill -KILL "$old_pid" 2>/dev/null || true
        log "旧回声进程 pid=$old_pid 已停止（旧址 $OLD_IP 不再应答）"
      else
        log "旧回声 pid 文件存在但进程不在，跳过停止"
      fi
    else
      log "未找到 $PID_DIR/echo-old.pid（若用其它方式起的栈，请自行停掉旧回声）"
    fi

    # 关键：解析仍指向旧址一小段时间，如实复现“旧实例已停、缓存/解析未更新”
    # 的黑洞窗口；转发器在这段时间按最近成功地址继续往旧址发包并超时。
    write_directive "OK $OLD_IP"
    log "旧址不可达窗口 ${OUTAGE_S}s（转发器仍按最近成功解析 $OLD_IP 发包）…"
    sleep "$OUTAGE_S"

    log "DNS A 记录切换：echo-cutover -> $NEW_IP"
    write_directive "OK $NEW_IP"
    kick_resolvers
    log "换址完成：后续探测将走 $NEW_IP:9000（新回声实例常驻）；已转发探测不重发"
    ;;
  old)
    log "解析切回 $OLD_IP"
    write_directive "OK $OLD_IP"
    kick_resolvers
    ;;
  fail)
    log "注入 DNS 暂时失败：转发器应粘滞最近一次成功地址继续发包"
    write_directive "FAIL"
    ;;
  slow)
    log "注入 DNS 慢查询（1.5s）后返回 $NEW_IP"
    write_directive "SLOW 1.5 $NEW_IP"
    sleep 2.0
    kick_resolvers
    ;;
  *)
    echo "未知模式: $MODE（支持 new|old|fail|slow）" >&2
    exit 2
    ;;
esac

# 打印两路转发器当前解析状态，便于核对
for port in 8081 8082; do
  echo "----- fwd ctrl :$port /resolution -----"
  curl -sS --max-time 3 "http://127.0.0.1:$port/resolution" 2>/dev/null \
    | python3 -c 'import sys,json; d=json.load(sys.stdin); r=d.get("resolution",{}); print(json.dumps({k:r.get(k) for k in ("current","known_addrs","interval_s","change_count","resolve_failures","last_error","last_change","forwarded_by_addr")}, ensure_ascii=False, indent=2))' \
    || true
done
