#!/usr/bin/env bash
# Docker Compose 环境下的「回声端更换 IPv4」演练动作。
#
# 前置（在 /workspace 下）：
#   docker compose -f docker-compose.yml -f docker-compose.cutover.yml up --build
# 然后浏览器打开 http://localhost:8000，按 README 的换址时序发起一轮长演练
# （切换 4s / 总时长 20s / 间隔 500ms / 等待 1000ms / 旧 12 / 新 24），
# 在约 5–6s（#12 已发出）时另开终端执行本脚本。
#
# 动作对应真实割接事故：
#   1. 停掉并删除旧 echo 服务容器（旧 IPv4 172.31.88.10 下线）；
#   2. 用同一镜像在同一 Compose 网络上启动新回声实例，固定新 IPv4
#      172.31.88.11，并挂网络别名 echo —— Docker 内嵌 DNS 随即把
#      服务名 echo 解析到新址；
#   3. 经发布到宿主机回环的控制端口通知两路转发器立即重解析
#      （不调用也会按 ECHO_RESOLVE_INTERVAL=2s 自动刷新）。
# 转发器与 web 全程不重启；网页上同一轮演练会先出现少量超时，随后恢复。
#
# 环境变量可覆盖：CUTOVER_NET / OLD_ECHO_IP / NEW_ECHO_IP /
#                NEW_ECHO_CONTAINER / IMAGE / FWD_CTRL_PORTS
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if ! command -v docker >/dev/null 2>&1; then
  echo "!! 未找到 docker CLI；本脚本用于 Docker 环境。无 Docker 的本机验证请用" >&2
  echo "   bash scripts/cutover_local.sh + bash scripts/cutover_swap.sh new" >&2
  exit 2
fi

COMPOSE=(docker compose -f docker-compose.yml -f docker-compose.cutover.yml)
NET="${CUTOVER_NET:-udp-cutover-drill_net}"
OLD_IP="${OLD_ECHO_IP:-172.31.88.10}"
NEW_IP="${NEW_ECHO_IP:-172.31.88.11}"
NEW_NAME="${NEW_ECHO_CONTAINER:-echo-new-addr}"
IMAGE="${IMAGE:-udp-cutover-drill:latest}"

log() { echo "[docker-cutover] $*"; }

log "1/3 停止并移除旧 echo 服务容器（旧地址 $OLD_IP 下线）"
${COMPOSE[@]} stop echo
${COMPOSE[@]} rm -sf echo

docker rm -f "$NEW_NAME" >/dev/null 2>&1 || true

log "2/3 在网络 $NET 上启动新回声 $NEW_NAME @ $NEW_IP（网络别名 echo，镜像 $IMAGE）"
docker run -d \
  --name "$NEW_NAME" \
  --network "$NET" \
  --network-alias echo \
  --ip "$NEW_IP" \
  --entrypoint python \
  "$IMAGE" -m app.echo_server

log "等待新回声健康（容器内 :8090/health）…"
for i in $(seq 1 30); do
  if docker exec "$NEW_NAME" python -c \
    "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8090/health',timeout=2).status==200 else 1)" \
    >/dev/null 2>&1; then
    log "新回声健康检查通过"
    break
  fi
  sleep 0.5
  [ "$i" = "30" ] && { log "警告：新回声健康检查未通过，见 docker logs $NEW_NAME"; }
done

log "3/3 通知两路转发器立即重解析（控制端口发布在 127.0.0.1:8081/8082）"
for port in ${FWD_CTRL_PORTS:-8081 8082}; do
  if curl -sf -X POST --max-time 8 "http://127.0.0.1:$port/resolve" >/dev/null 2>&1; then
    log "fwd ctrl :$port 已立即刷新"
  else
    log "fwd ctrl :$port 的 /resolve 调用失败；周期刷新（2s）仍会自动生效"
  fi
done

echo
log "完成：echo 应已从 $OLD_IP 切换到 $NEW_IP。"
log "请回到 http://localhost:8000 观察同一轮探测恢复（地址面板应显示 $NEW_IP:9000）。"
log "收尾：docker rm -f $NEW_NAME && ${COMPOSE[*]} down"

for port in 8081 8082; do
  echo "----- fwd ctrl :$port /resolution -----"
  curl -sS --max-time 3 "http://127.0.0.1:$port/resolution" 2>/dev/null \
    | python3 -c 'import sys,json
try:
    r=json.load(sys.stdin).get("resolution",{})
    print(json.dumps({k:r.get(k) for k in ("current","known_addrs","interval_s","change_count","last_error","last_change")}, ensure_ascii=False, indent=2))
except Exception as exc:
    print("(状态获取失败:", exc, ")")' || true
done
