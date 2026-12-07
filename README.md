# 仓库扫码终端 UDP 上联割接探测演练台

面向「仓库扫码终端 UDP 上联割接」的内网演练工具：FastAPI 单页下发参数并运行**带全局编号的 UDP 探测包**，探测包经**旧路、新路两个转发器**发往**同一个 UDP 回声端**；引擎按编号与时限判定每笔回包，自动标出
**旧路最后一笔成功的发包时刻**与**新路第一笔成功的发包时刻**，列出两者之间未成功的探测号，从而圈定割接断流时段。任一侧缺少成功证据时结论标记为 **「待确认」**。

> **2026-12-07 增补：回声端中途更换 IPv4 的地址更新修复。**
> 旧实现中两个转发器只在启动时解析一次 `echo` 主机名并永久缓存地址；回声端换 IP、旧实例停止后，两路转发器仍向旧址发包，同一轮探测持续超时。
> 现已改为**周期重解析 + 间隔可配 + DNS 慢/失败粘滞最近成功地址 + 新址只接后续包、不重发 + 旧址在途回包按原编号结算**；转发器与演练均无需重启，原定切换时刻与断流判定规则不变。详见第 6.4 节与第 7.5 节，本地换址步骤见第 4.2 / 4.3 节。

---

## 1. 需求对照

| 需求 | 实现位置 | 说明 |
| --- | --- | --- |
| FastAPI 演练页 | `app/main.py` + `app/static/index.html` | 单文件原生 JS 页面，无外部 CDN，内网可直接用 |
| 带编号探测包经两路转发器到同一回声端 | `app/protocol.py`、`app/engine.py`、`app/forwarder.py`、`app/echo_server.py` | JSON 数据报含 `seq/path/run/ts`；两转发器都转发到同一个 `echo:9000`，回声端原样回显 |
| 可设切换时刻 / 总观察时长 / 每路发包上限 / 单包等待时限 | 页面表单 → `RunRequest` → `RunConfig` | 另加「发包间隔」使上限与时长可调度；带范围与交叉校验 |
| 到点后只从新路发，旧路在途回包按原编号和时限判定 | `engine.plan_slots()` + `ProbeRun` | 旧路槽位严格早于切换点，切换点首槽归新路；在途记录不撤销，回包按原 `seq` 关联 |
| 回包须赶在总时限内 | `ProbeRecord.deadline_mono` | 截止时刻 = `min(发送单调时刻 + wait_ms, t0 + total_s)` |
| 标记旧路最后成功 / 新路第一成功的**发包时刻**，列出其间未成功编号 | `engine.analyze()` + 页面结论卡/时间线/chips | 标记取发送时刻极值；区间为两标记编号之间的全部非成功记录 |
| 缺任一侧成功证据标「待确认」 | `analyze()` 返回 `verdict=pending` + 原因 | 页面琥珀色横幅列出缺哪一侧、各发了多少笔 |
| Docker Compose 启动 | `Dockerfile`、`docker-compose.yml` | 4 个服务 + 健康检查 + 依赖顺序；刷新间隔经 `${ECHO_RESOLVE_INTERVAL:-2}` 可配 |
| **回声端换 IPv4 后演练中自动更新地址** | `app/address_watch.py` + `app/forwarder.py` | 周期重解析（间隔/超时可配）；失败粘滞 last-good；新旧地址并集识别回包来源；只切换后续目标、无重传 |
| **刷新间隔可配** | CLI `--echo-resolve-interval`、环境变量 `ECHO_RESOLVE_INTERVAL`、`POST /resolution-config`、Compose 插值 | 默认 3s（Compose 设 2s，本地换址演练设 1s）；运行中也可经控制 HTTP 调整 |
| **DNS 慢/暂时失败按最近成功解析继续发包** | `EchoAddressWatcher`（`asyncio.wait_for` 解析超时 + 异常吸收 + `current` 粘滞） | 单次解析超时默认 2s；任何失败都不清空当前地址，转发不中断 |
| **查到新址后后续探测走新址；已转发不重发；旧址在途回包按原编号/原时限结算** | `RelayProtocol`（`current` 单目标发送、`known` 累积地址集、`pending[seq]`）+ 引擎原判定 | 代码中无任何重传；旧地址回包仍被识别并按 seq 转回；引擎截止/分析逻辑本次未改动 |
| 网页可试跑「旧路慢回」「新路短时丢包」 | 页面两个场景按钮（另加组合、基线） | 故障由后端按本轮排期把**编号级**故障配置下发给对应转发器 |
| 换址可在原网页同一轮看到恢复 | 页面新增「回声端地址自动刷新」面板 + `/api/forwarder_status`；既有 250ms 轮询继续渲染同一 run | 面板显示两路当前地址/间隔/换址次数/最近换址/分地址转发计数 |
| 收尾核对 + 关键操作试跑 + 报告 | `scripts/e2e_check.py`、`scripts/address_watch_check.py`、`scripts/cutover_demo.py`、`scripts/frontend_smoke.cjs`、`scripts/frontend_cutover_smoke.cjs`、`docs/` | 59 项 API 断言 + 24 项页面 DOM 断言 + **34 项地址专项 + 19 项换址 E2E + 16 项页面换址 DOM** 全部通过（见第 7 节） |

---

## 2. 拓扑与数据流

```
                         Docker Compose 网络（默认 bridge）
  浏览器 ──HTTP──▶ web (FastAPI/uvicorn :8000, 宿主 8000)
                      │  ① POST /api/runs（参数 + 故障选项）
                      │  ② 启动 ProbeRun：按排期生成 #1..#N
                      │     故障配置经控制 HTTP 下发：
                      │       POST http://fwd-old:8081/fault
                      │       POST http://fwd-new:8082/fault
                      │  ③ GET /api/forwarder_status（每 2s）
                      │       → 两路转发器 GET /resolution（当前回声地址/换址计数）
                      │
                      │  ④ UDP 探测（随机源端口，JSON 编号包）
                      ├──────────────▶ fwd-old :9101/udp ──┐
                      │                （旧路转发器+故障注入）│
                      └──────────────▶ fwd-new :9102/udp ──┤
                                       （新路转发器+故障注入）│
                                       每路内部 EchoAddressWatcher
                                       每 2s 重解析 echo:9000 ◀── Docker DNS
                                                           ▼
                                                    echo :9000/udp
                                                    （同一 UDP 回声端，原样回显；
                                                      换址后可由新实例在新 IPv4 承接）
                      ⑤ 回包沿 回声端→转发器→web 引擎 原路返回
                         转发器按包内 seq 找到 web 发起地址；
                         来源属于“任一曾解析到的回声地址（含旧址）”即按回包处理；
                         慢回=在转发器回包方向附加延迟；丢包=直接丢弃指定 seq
```

地址更新时序（本次修复的核心不变量）：

1. 转发器启动先解析一次 `echo`，拿到初始 IPv4 作为 `current`，并把该地址放入累积集合 `known`；
2. 后台任务每 `interval_s` 重解析一次，单次解析受 `resolve_timeout_s` 约束；
3. 解析成功且地址变化 → 更新 `current`、记录 `last_change/history/change_count`、打印醒目日志；**下一笔**探测的 `sendto` 才使用新地址；
4. 解析超时/失败/空结果 → 记录 `last_error` 与失败计数，`current` 保持最近一次成功地址；
5. 换址前已发往旧址、尚在途的回包，其来源旧地址仍在 `known` 中 → 转发器按 `pending[seq]` 找到网页发起方转回；引擎用原 `send_mono + wait_ms / t0+total_s` 截止时刻判定，迟到仍记 `reply_late`、不算成功。

端口：

| 服务 | UDP 数据面（仅内网） | HTTP 控制/健康 | 宿主发布 |
| --- | --- | --- | --- |
| `web` | — | `8000`（FastAPI，含 `/api/forwarder_status`） | `0.0.0.0:8000 → 8000`（页面入口） |
| `fwd-old` | `9101` | `8081`（`/health`、`/resolution`、`/resolve`、`/resolution-config`、`/fault`、`/reset`、`/stats`） | `127.0.0.1:8081` |
| `fwd-new` | `9102` | `8082`（同上） | `127.0.0.1:8082` |
| `echo` | `9000` | `8090`（`/health`） | `127.0.0.1:8090` |

> 三个配套服务的 HTTP 端口只绑定宿主机回环，仅供验收脚本直连健康检查与排障；UDP 数据面不发布，外部只能经 `web` 页面驱动。

---

## 3. 目录结构

```
/workspace
├── Dockerfile                 # python:3.12-slim + fastapi/uvicorn，四服务共用镜像
├── requirements.txt           # fastapi==0.115.6 / uvicorn[standard]==0.34.0
├── docker-compose.yml         # echo + fwd-old + fwd-new + web，含健康检查与刷新间隔配置
├── docker-compose.cutover.yml # 【换址演练】固定子网/echo 旧 IP 172.31.88.10 的覆盖文件
├── .dockerignore / .gitignore
├── README.md                  # 本文件（实现、换址步骤、实测、待完成）
├── app/
│   ├── __init__.py
│   ├── protocol.py            # 探测包 JSON 线格式编解码
│   ├── echo_server.py         # 共享 UDP 回声端 + 健康 HTTP
│   ├── address_watch.py      # 【新】回声地址周期重解析/超时/last-good 粘滞/状态快照
│   ├── forwarder.py           # 两路 UDP 转发器 + 编号级故障注入 + 控制 HTTP（接入 watcher）
│   ├── engine.py              # 排期、发送/接收/超时判定、窗口分析（本次未改语义）
│   ├── control.py             # web → 转发器控制 HTTP 客户端（新增 get_json）
│   ├── main.py                # FastAPI 路由、请求校验、运行管理、静态页（新增 /api/forwarder_status）
│   └── static/index.html      # 单页演练台（新增回声地址刷新面板，CSS/JS 全内联）
├── scripts/
│   ├── e2e_check.py           # 端到端验收（纯标准库，59 项断言）
│   ├── address_watch_check.py # 【新】地址刷新专项验收（34 项，真实 UDP+控制面+脚本化 DNS）
│   ├── cutover_demo.py        # 【新】对在跑栈发起同一轮演练并中途换址，19 项硬断言+JSON 报告
│   ├── cutover_local.sh       # 【新】无 Docker 起换址栈（双 loopback IPv4 回声 + DNS 桩转发器）
│   ├── cutover_swap.sh        # 【新】本地换址动作 new|old|fail|slow（停旧回声/切指令/踢刷新）
│   ├── cutover_reset.sh       # 【新】恢复换址前状态以便重复演练
│   ├── cutover_local_stop.sh   # 【新】按 pidfile 停止本地换址栈
│   ├── cutover_docker_swap.sh # 【新】Docker 环境换址动作（旧 echo 下线 + 新 IP 容器挂 echo 别名）
│   ├── addr_shim/sitecustomize.py # 【新】getaddrinfo 边界的脚本化 A 记录桩（仅本地换址栈使用）
│   ├── run_local_stack.sh     # 无 Docker 时用本机 Python 起等价四进程并跑 59 项验收
│   ├── serve_stack.sh         # 仅起四进程常驻（手工/页面冒烟用）
│   ├── frontend_smoke.cjs    # jsdom 页面 DOM 冒烟（24 项）
│   └── frontend_cutover_smoke.cjs # 【新】原网页驱动换址恢复（16 项 DOM 断言）
└── docs/
    ├── e2e-验收输出.txt                 # 最近一次 59/59（换址修复后复跑）
    ├── 页面冒烟输出.txt                 # 最近一次 24/24（新页面含地址面板）
    ├── 地址换址-专项验收输出.txt         # 34/34 地址刷新专项
    ├── 地址换址-端到端演练输出.txt       # 19/19 API 换址 E2E + 换址脚本快照
    ├── 地址换址-页面冒烟输出.txt         # 16/16 原网页换址 DOM 冒烟
    ├── e2e-验收输出.txt 之外的历史复核输出（最终复核-*）保留上一轮证据
```

---

## 4. 启动与本地换址步骤

### 4.1 用 Docker Compose 启动（标准交付方式）

在装有 Docker Engine + Docker Compose v2 的主机上：

```bash
cd /workspace
docker compose up --build          # 前台运行看日志；或加 -d 后台
# 浏览器打开
open http://<宿主机IP>:8000        # 本机即 http://localhost:8000
```

首次构建会拉取 `python:3.12-slim` 并安装 `requirements.txt`。四个服务均带健康检查，`web` 依赖三个配套服务健康后才启动。

**刷新间隔配置**（三种方式，优先级：CLI 参数 > 环境变量 > 代码默认 3s；Compose 命令行显式传参并做插值）：

```bash
# 方式一：宿主环境 / .env（Compose 会插值到 command 与容器环境）
ECHO_RESOLVE_INTERVAL=1 ECHO_RESOLVE_TIMEOUT=1.5 docker compose up --build -d
# 或在 /workspace 放 .env：
#   ECHO_RESOLVE_INTERVAL=2
#   ECHO_RESOLVE_TIMEOUT=2

# 方式二：直接改 docker-compose.yml 中两个 fwd 服务的 --echo-resolve-interval

# 方式三：栈运行中经控制面热调整（无需重启转发器/演练）
curl -X POST http://127.0.0.1:8081/resolution-config -H 'Content-Type: application/json' \
  -d '{"interval_s": 1.0}'
curl -X POST http://127.0.0.1:8082/resolution-config -H 'Content-Type: application/json' \
  -d '{"interval_s": 1.0}'
# 立即触发一轮重解析：
curl -X POST http://127.0.0.1:8081/resolve
curl -X POST http://127.0.0.1:8082/resolve
# 查看状态：
curl -s http://127.0.0.1:8081/resolution | python3 -m json.tool
```

验收（另开终端；`scripts/e2e_check.py` 只用 Python 标准库，系统 `python3` 即可）：

```bash
python3 scripts/e2e_check.py http://127.0.0.1:8000
```

收尾：`docker compose down`（停止并删除容器/网络）。演练记录只保存在 `web` 进程内存（最近 30 次），重启容器即清空；转发器故障配置在每轮结束后由 web 自动复位。

### 4.2 Docker 环境的本地换址步骤（推荐复现事故）

使用带固定子网与旧地址的覆盖文件，使换址前后 IP 确定可核对：

```bash
cd /workspace
# 终端 A：用覆盖文件起栈（echo 固定在旧地址 172.31.88.10，网络 172.31.88.0/24）
docker compose -f docker-compose.yml -f docker-compose.cutover.yml up --build

# 浏览器打开 http://localhost:8000，填入换址时序：
#   切换时刻 4.0s、总观察时长 20.0s、发包间隔 500ms、单包等待 1000ms、
#   旧路上限 12、新路上限 24；两个故障勾选都不勾。
# 点「▶ 开始割接演练」。约 5–6 秒后（明细表出现 #12），在终端 B 执行：
bash scripts/cutover_docker_swap.sh
```

`cutover_docker_swap.sh` 自动完成：

1. `docker compose stop/rm echo` —— 旧回声实例（`172.31.88.10`）下线；
2. 用同一镜像 `udp-cutover-drill:latest` 起 `echo-new-addr`，固定新 IPv4 `172.31.88.11`、挂网络别名 `echo` 到网络 `udp-cutover-drill_net` —— Docker 内嵌 DNS 随即把 `echo` 解析到新址；
3. 等新回声健康后，经 `127.0.0.1:8081/8082` 的 `POST /resolve` 通知两路转发器立即重解析（不调用也会在 2s 间隔内自动生效）；
4. 打印两路 `/resolution` 快照。

回到网页即可看到**同一个演练号**的明细表先出现 `#13/#14` 等超时（旧实例已停、地址尚未刷新的黑洞窗口），随后 `#15…#32` 在新址全部成功；右侧「回声端地址自动刷新」面板两路都变为 `echo → 172.31.88.11:9000` 并出现「已换址 N 次」。

收尾：

```bash
docker rm -f echo-new-addr
docker compose -f docker-compose.yml -f docker-compose.cutover.yml down
```

> 不用覆盖文件也可以：普通 `docker compose up --build` 后，用
> `docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' udp-cutover-drill-echo-1`
> 查到 echo 当前 IP，再按 `cutover_docker_swap.sh` 的思路重建一个挂 `echo` 别名、新 IP 的回声容器即可（Compose 服务名 `echo` 由 Docker DNS 解析）。

### 4.3 无 Docker 环境的等价本地换址步骤（本沙箱实测采用）

本工作区沙箱没有 `docker` CLI / 守护进程 / root（见 7.1），因此交付了一套**与 Compose 相同模块和参数**的裸进程换址栈，并用一个 `sitecustomize` 解析桩在 `getaddrinfo` 边界脚本化 DNS A 记录变化（`echo-cutover → 127.0.0.1` 换为 `127.0.0.2`；Linux 整个 `127.0.0.0/8` 都在 loopback 上，两个回声实例可分别绑定两个 IPv4）。

```bash
# 一次性准备 Python 依赖（系统 Python 3.11 无 pip/ensurepip 时）：
python3 -m venv /tmp/drillvenv            # 若 ensurepip 缺失，先用 get-pip.py 引导 pip
/tmp/drillvenv/bin/python -m pip install fastapi==0.115.6 'uvicorn[standard]==0.34.0'

# 终端 A：启动换址栈（旧回声 127.0.0.1:9000:8090、新回声 127.0.0.2:9000:8091、
#         两个带解析桩的转发器 9101/9102 + 控制 8081/8082、web :8000）
bash scripts/cutover_local.sh

# 浏览器 http://127.0.0.1:8000，按 4.2 的时序填表并开跑；
# 约 5–6s（#12 出现）后终端 B：
bash scripts/cutover_swap.sh new          # 停旧回声 → 1.2s 旧址黑洞 → 解析切 .2 → 踢刷新

# 重复同一轮演练前恢复换址前状态（重启旧回声、指令写回 .1、通知重解析）：
bash scripts/cutover_reset.sh
# 停止整套栈：
bash scripts/cutover_local_stop.sh
```

换址指令支持四种模式，可用来复现不同 DNS 状况：

| 命令 | 行为 | 预期 |
| --- | --- | --- |
| `bash scripts/cutover_swap.sh new` | 停旧回声 pid；保持 `.1` 指令 1.2s；原子改写 `OK 127.0.0.2`；`POST /resolve` 踢两路 | 黑洞窗口内少量超时，随后同轮恢复，面板切 `.2` |
| `bash scripts/cutover_swap.sh fail` | 指令写 `FAIL`（解析抛 gaierror） | watcher 计失败但 `current` 粘滞最近地址，探测照常发出（已实测 #777 回包 RTT 0ms） |
| `bash scripts/cutover_swap.sh slow` | 指令写 `SLOW 1.5 127.0.0.2` | 解析慢；超过 `--echo-resolve-timeout`（本地 1.5s）的一轮判超时，旧地址继续服务，随后切新址 |
| `bash scripts/cutover_swap.sh old` | 指令写回 `OK 127.0.0.1` 并踢刷新 | 切回旧址（旧回声需仍在运行，或先 `cutover_reset.sh`） |

**自动化核验（无需浏览器/Node 也可跑）**：

```bash
# 地址机制专项：34 项断言（系统 python3 即可，纯标准库）
python3 scripts/address_watch_check.py

# 端到端换址：先起 cutover_local.sh，再运行（自带 #12 触发换址与 19 项断言）
/tmp/drillvenv/bin/python scripts/cutover_demo.py
# 报告：/tmp/cutover-demo/report.json；换址脚本输出：/tmp/cutover-demo/swap-output.txt

# 原网页 DOM 驱动换址（需 jsdom；本沙箱装在 /tmp/jsdom-test）
bash scripts/cutover_reset.sh
node scripts/frontend_cutover_smoke.cjs

# 既有 59 项 API 验收（自起自停普通四进程栈）
bash scripts/run_local_stack.sh
# 既有 24 项页面冒烟（先 bash scripts/serve_stack.sh 或 cutover_local.sh）
node scripts/frontend_smoke.cjs
```

---

## 5. 页面操作说明

左侧「演练参数」控件与默认值（不变）：

| 控件 | 默认 | 约束 | 含义 |
| --- | --- | --- | --- |
| 开测后切换时刻 | `4.0 s` | 0.2–60 | 相对开测的路径切换点；此前旧路，到点起仅新路 |
| 总观察时长 | `12.0 s` | 1–180，且比切换点晚 ≥0.2 s | 硬上限：所有回包必须在 `t0+总时长` 前到达才计成功 |
| 探测发包间隔 | `500 ms` | 50–5000 | 同一侧相邻槽位间隔 |
| 单包等待时限 | `700 ms` | 50–10000 | 单笔探测的 RTT 截止 |
| 旧路发包上限 | `12` | 1–100 | 旧路最多发出笔数 |
| 新路发包上限 | `12` | 1–100 | 新路最多发出笔数 |
| 旧路慢回 | 关；延迟 `950 ms`，作用于旧路末尾 `3` 笔 | — | 勾选后对指定编号的**回包转发**附加延迟 |
| 新路短时丢包 | 关；丢弃新路开头 `3` 笔 | — | 勾选后转发器直接丢弃指定编号探测 |

按钮：**▶ 开始割接演练**（运行中禁用，可 **■ 取消**）；四个场景按钮（旧路慢回 / 新路短时丢包 / 组合断流 / 填入基线参数）。

右侧结果区（原有）：状态条、结论横幅、三张标记卡、未成功 chips、SVG 双泳道时间线、各路统计、探测明细表、事件日志；页面每 250 ms 轮询 `GET /api/runs/{id}`，刷新页面若有活跃演练会自动重新接上。

**新增「🔁 回声端地址自动刷新」面板**（状态条下方，每 2 s 经 `GET /api/forwarder_status` 轮询两路转发器的 `GET /resolution`）：

- 每路一行：状态点（绿=最近一轮解析成功；琥珀=最近一轮失败但粘滞旧地址；红=控制面不可达）、`echo → 当前 IPv4:端口`（hover 显示全部已知地址与分地址转发笔数）、间隔/解析成功失败计数、最近一次换址墙钟与 `旧→新`、按目标地址分桶的转发计数；
- 换址后该行出现「已换址 N 次」琥珀徽标，当前地址变为新 IPv4；
- 该面板只做观测，不改变演练参数与判定；换址期间正在轮询的同一个 run 的明细表/时间线/结论会实时呈现恢复。

---

## 6. 判定与分析语义（实现要点）

- **确定性排期**（`plan_slots`）：默认参数下编号严格为
  - 旧路：`#1–#8`，发送时刻 `0, 0.5, …, 3.5 s`（`k*interval < switch`）；
  - 新路：`#9–#20`，发送时刻 `4.0, 4.5, …, 9.5 s`（`switch + k*interval < total`，受 `new_cap` 限制）。
  - 全局编号连续，故障注入的编号区间由同一份排期推导。
- **双截止**：每笔记录 `deadline = min(send_mono + wait_s, t0_mono + total_s)`；超时检查器 20 ms 扫一次。回包在截止前到达才置 `ok` 并记 RTT；截止后到达只记 `late_rtt_ms` 与 `reply_late` 事件，**仍判未成功**。
- **切换不撤旧账**：切换后引擎不再向旧路发新包，但旧路在途记录继续参与接收关联与超时判定。
- **窗口分析规则本次未改**：`old_last_ok` = 旧路 `status=ok` 中 `(send_mono, seq)` 最大者；`new_first_ok` = 新路 `status=ok` 中 `(send_mono, seq)` 最小者；两者都存在 → `confirmed`，`between` = 编号开区间内全部非成功记录；任一缺失 → `pending`。
  - 注意：标准默认时序下旧末 `#8`（t=3.5s）与新首 `#9`（t=4.0s）相邻，所以 `between` 为空；**回声端换址造成的超时发生在更晚的新路段（如 #13–#16），按既定规则它们显示在明细表/时间线/统计与事件日志中，但不进入 `#8→#9` 的圈定区间**——这正是「原定割接时刻和断流判定规则照旧」。换址演练脚本因此使用 `total=20s、new_cap=24` 并在 `#12` 后换址，以便在同一轮里同时看到黑洞超时与后续恢复。
- **并发约束**：转发器故障配置是全局的，因此同一时刻只允许一个运行中的演练；重复 `POST /api/runs` 返回 `409`。

### 6.1 故障注入协议（转发器控制面，不变）

`POST /fault`：`{"latency_ms": 950, "latency_seqs": [6,7,8], "drop_seqs": [9,10,11], "drop_first_n": 0}`；`POST /reset` 清空。web 在每轮结束回调中经线程池异步复位两路。

### 6.2 地址刷新控制面（新增）

- `GET /resolution` 与 `/health`、`/stats` 内嵌的 `resolution` 对象：

```json
{
  "host": "echo", "port": 9000, "interval_s": 2.0, "resolve_timeout_s": 2.0,
  "current": "172.31.88.11:9000",
  "known_addrs": ["172.31.88.10:9000", "172.31.88.11:9000"],
  "resolve_attempts": 12, "resolve_success": 12, "resolve_failures": 0,
  "change_count": 1,
  "last_success_ago_ms": 312, "last_error": null,
  "last_change": {"at_wall": "2026-12-07 11:02:13", "from": "172.31.88.10:9000", "to": "172.31.88.11:9000", "change_no": 1},
  "history": [ ... ],
  "forwarded_by_addr": {"172.31.88.10:9000": 10, "172.31.88.11:9000": 14}
}
```

- `POST /resolve`：在事件循环线程内串行执行一轮刷新并返回最新快照（换址脚本用它把发现新址的延迟压到毫秒级；周期任务本身也会按间隔刷新）；
- `POST /resolution-config`：`{"interval_s": 1.0}` 热调整间隔（允许 0.1–3600s，非法值 400）；
- web 侧 `GET /api/forwarder_status` 并发代理两路 `/resolution`，任一控制面不可达只在该路返回 `ok:false`，不影响演练 API 与页面。

### 6.3 为什么不会误判回包 / 不会重发

- 旧实现用启动时解析出的**单个** `echo_addr` 发送、用固定集合判断来源；换址后新址回包来源不在集合内，会被当成探测。新实现维护累积 `known`（上限 64 个、按最近见时间淘汰），**任何一次成功解析到的地址（含旧址）都可作为回包来源**；
- 每笔探测在 `_on_probe` 中只执行一次 `transport.sendto(data, watcher.state.current)`；watcher 换址只改状态指针，没有任何遍历 `pending` 重发的代码路径（专项验收用回声端收包计数与转发器 `forwarded` 计数证明每笔恰好一次）；
- `pending[seq]` 仍以编号为键保存网页发起方地址；旧址延迟回包到达时正常弹出并转回，网页引擎按原记录的截止时刻结算。

---

## 7. 实测结果

### 7.1 环境说明（如实记录，两轮一致）

- 该沙箱是容器内环境：**没有 `docker`/`docker compose` CLI，也没有 `/var/run/docker.sock`**；无 sudo、无 podman；非特权 `unshare -Urn` 被拒；系统 Python 为 3.11.2 且无 pip/ensurepip；`/etc/hosts`、`/etc/resolv.conf` 不可写。
- 已在 `/tmp/drillvenv` 用 get-pip.py 引导 pip，并安装与 `requirements.txt` 相同的直接依赖（`fastapi 0.115.6`、`uvicorn[standard] 0.34.0`，含 uvloop/PyYAML）与 `pyflakes`；在 `/tmp/jsdom-test` 安装 `jsdom 24.1.3`。
- 因此 **Docker 镜像仍未在本机实际 build/up**；Compose YAML（含覆盖文件）已用 PyYAML 解析、插值渲染逐项核对，Docker 换址脚本已 `bash -n` 语法校验但未在真 Docker 执行。功能验证全部用与 Compose 相同的模块入口/参数启动真实进程完成（uvicorn 同样加载 uvloop；转发器为标准 asyncio 循环）。

### 7.2 第一轮（上一版）结果：59/59 API + 24/24 页面

见 `docs/e2e-验收输出.txt`（本轮已用修复后代码复跑覆盖，结果同为 59/59）与 `docs/页面冒烟输出.txt`（修复后复跑 24/24）。历史轮次数据（基线 `#8→#9`、旧路慢回 `#5→#9` 且 `#6–#8` 迟到 ~952ms、新路丢包 `#8→#12`、组合 `#5→#12`、全慢 pending、409/取消）在 README 旧版与 `docs/最终复核-*` 中仍可追溯。

### 7.3 本轮修复后的回归：59/59 + 24/24

- `bash scripts/run_local_stack.sh` 退出码 0：**验收结果：59 通过 / 0 失败，共 59 项**（完整输出 `docs/e2e-验收输出.txt`）。转发器启动日志确认新 watcher 生效：
  `listening UDP 0.0.0.0:9101 -> echo 127.0.0.1:9000 (resolve interval=3s, timeout=2s, current=('127.0.0.1', 9000))`。
- `node scripts/frontend_smoke.cjs`（jsdom 加载真实页面、点击三个真实按钮驱动三轮真实演练）：**24/24 通过、0 页面脚本错误**（`docs/页面冒烟输出.txt`）；新增地址面板的 2s 轮询与 `/api/forwarder_status` 未引入任何错误。
- 静态核对：`python -m compileall app scripts` 通过；`pyflakes app scripts/...` 无告警；`bash -n` 三个 shell 脚本通过；`node --check` 两个 cjs 通过；两份 Compose YAML 合法且 `${ECHO_RESOLVE_INTERVAL:-2}` 正确渲染为 `2`。

### 7.4 地址刷新专项：34/34

`python3 scripts/address_watch_check.py`（系统 Python、纯标准库；真实 UDP 套接字 + 真实 `RelayProtocol` + 真实控制 HTTP，仅 DNS 解析函数脚本化）：**34 通过 / 0 失败**（`docs/地址换址-专项验收输出.txt`）。关键实测：

| 场景 | 实测 |
| --- | --- |
| 首次解析 | `current=127.0.0.1:<port>`，`known` 含旧址；`#1` 往返成功 |
| DNS 连续失败 | `resolve_failures` 递增、`last_error` 含「按最近一次成功地址…继续发包」，`current` 不变；`#2` 仍走旧址成功 |
| DNS 慢查询（脚本睡 3s，超时 0.35s） | 刷新在 **0.35s** 即超时返回，不阻塞；`#3` 照常成功 |
| 解析到新 IPv4 | `current` 切到 `127.0.0.2:<port>`，`change_count=1`、`last_change old→new`，`known` 同时含两址 |
| 切换后发包 | `#4` 只到新址回声（新址收包=1）；旧址收包停在 3；分桶 `旧址×3 / 新址×1`；转发器 `forwarded=4`（每笔恰好一次） |
| 旧址在途延迟回包 | `#5` 发往旧址后立即切新址，旧址对 `#5` 延迟 0.6s 的回包仍被识别并按 seq 转回（切换后 ~0.45s 收到），`orphan_replies=0` |
| 控制面 | `/health` 内嵌 resolution、`/resolution`、`POST /resolve`（解析计数 +1）、`/resolution-config` 改 0.5s、非法 `0` 返回 400；周期任务按间隔刷新、`kick()` 立即触发 |

### 7.5 换址端到端：同一轮探测恢复（API 19/19、原网页 DOM 16/16）

**API 驱动**（`bash scripts/cutover_local.sh` 起真实四进程栈；`python3 scripts/cutover_demo.py`，run `run-1207-105241-7652a7`，参数切换 4s/总时长 20s/间隔 500ms/等待 1000ms/旧 12/新 24；`#12`@5500ms 发出后执行 `cutover_swap.sh new`，修复 kick 引用后换址命令 1.4s 完成）：**19/19 断言通过**（`docs/地址换址-端到端演练输出.txt`，报告 `/tmp/cutover-demo/report.json`）。同一轮实测时间线：

```
#9–#12  新路 t=4000–5500ms 全部 ok（经旧址 127.0.0.1，RTT 0–1ms）
#13      t=6000ms  timeout(wait)   ┐
#14      t=6500ms  timeout(wait)   ├ 旧实例已停、新地址尚未刷新的黑洞窗口
#15      t=7001ms  ok RTT=1ms      ┐ 刷新生效（kick + 1s 周期），
#16–#32  t=7500–15500ms 全部 ok    ┘ 后续探测改走新址 127.0.0.2
```

- 终态 `state=done`、run id 全程不变；结论仍按原规则 `confirmed`：旧末 `#8`@3500ms、新首 `#9`@4000ms、`gap=500ms`；新路统计 `24 发 / 22 成功 / 2 超时`；
- 两路转发器 `/api/forwarder_status` 与直连 `/resolution` 均为 `current=127.0.0.2:9000`、`change_count≥1`、`known_addrs=[127.0.0.1:9000, 127.0.0.2:9000]`；
- 本轮转发增量与引擎发送数**逐路相等**（fwd-old `forwarded` 增量 8 = 旧路 8 笔；fwd-new 增量 24 = 新路 24 笔），分地址桶显示新路本轮 `旧址×6（#9–#14）/ 新址×18（#15–#32）`，证明无重发、无漏发。
- 补充实测：注入 `FAIL` 指令后两路 `resolve_failures` 增加、`current` 仍为 `127.0.0.2:9000`，此时向 `fwd-new:9102` 发裸探测 `#777`，收到同编号回包（RTT 0ms）——DNS 暂时失败期间 last-good 继续发包成立。

**原网页驱动**（`node scripts/frontend_cutover_smoke.cjs`，jsdom 加载真实 `index.html`、点击真实「开始割接演练」按钮；run `run-1207-105313-e6f455`）：**16/16 DOM 断言通过、0 页面脚本错误**（`docs/地址换址-页面冒烟输出.txt`，证据 `/tmp/cutover-demo/page-evidence.json`）。页面上核验到：

- 状态 pill「已完成」，演练号开跑/结束一致（同一轮）；明细表 32 行，`#13/#14` 标「未成功」，`#15…#32` 全部「成功」，统计 `新路 24 / 22 / 2`；
- 新面板两路在换址后均显示 `echo → 127.0.0.2:9000`、徽标「已换址」、元信息含「刷新间隔 1s」与最近换址 `127.0.0.1:9000 → 127.0.0.2:9000`；
- SVG 时间线渲染 60+ 图元（含恢复后的绿色成功圆点与窗口红菱），事件日志含切换事件。

> 说明：上述页面/API 换址测试是在同一个常驻 `cutover_local.sh` 栈上先后多轮执行的（中间用 `cutover_reset.sh` 复位），转发器与 web 进程自始至终未重启；面板上累计的「已换址 N 次」是多轮复位/换址的累计计数，全新栈首次换址时为 1。

### 7.6 验证中发现并修复的两个脚本/集成问题（如实记录）

1. **换址助手 kick 循环的引号陷阱**：`cutover_swap.sh` 初版 `for port in "${FWD_CTRL_PORTS:-8081 8082}"` 因整体加引号把 `8081 8082` 当成一个端口，`POST /resolve` 静默失败；首轮 E2E 因此只靠 1s 周期刷新在 `#16→#17` 之间完成切换（行为本身正确）。改为不加引号的 `for port in ${FWD_CTRL_PORTS:-8081 8082}` 后，kick 生效，第二轮黑洞收敛为 `#13/#14` 两笔。
2. **专项脚本自身的循环线程死锁**：初版在事件循环线程内同步 `urllib` 调 `POST /resolve`，而该端点把刷新协程调度回同一循环，导致 504 超时；改为 `asyncio.to_thread` 发控制面请求后 34/34。生产调用方（curl、web 的 `asyncio.to_thread(control...)`）本来就不在循环线程内，不受此问题影响。

---

## 8. 改动核对（本次换址修复）

工作区初始 git 提交为空树归档（`initial: platform archive`），上一轮全部为新增未跟踪文件；本次在其基础上修改/新增，**未执行 commit**（按约定仅在明确要求时提交）。

- 修改：`app/forwarder.py`（接入 `EchoAddressWatcher`；`RelayProtocol` 改用状态对象、按 `current` 单目标发送、按累积 `known` 判回包来源；控制 HTTP 新增 `/resolution`、`/resolve`、`/resolution-config`，`/health|/stats` 内嵌 resolution；新增 `--echo-resolve-interval/--echo-resolve-timeout` 与环境变量默认）；
- 新增：`app/address_watch.py`（watcher/状态/挑选策略）；
- 修改：`app/control.py`（新增 `get_json`）、`app/main.py`（新增 `GET /api/forwarder_status`）、`app/static/index.html`（地址刷新面板、样式、2s 轮询与渲染）、`docker-compose.yml`（两路 fwd 的间隔/超时参数与环境变量）；
- 新增交付/验证脚本：`docker-compose.cutover.yml`、`scripts/cutover_local.sh`、`scripts/cutover_swap.sh`、`scripts/cutover_reset.sh`、`scripts/cutover_local_stop.sh`、`scripts/cutover_docker_swap.sh`、`scripts/addr_shim/sitecustomize.py`、`scripts/address_watch_check.py`、`scripts/cutover_demo.py`、`scripts/frontend_cutover_smoke.cjs`；
- 新增实测证据：`docs/地址换址-专项验收输出.txt`、`docs/地址换址-端到端演练输出.txt`、`docs/地址换址-页面冒烟输出.txt`，并以修复后复跑覆盖 `docs/e2e-验收输出.txt`、`docs/页面冒烟输出.txt`；
- **未改动** `app/engine.py`、`app/protocol.py`、`app/echo_server.py` 的判定/线格式/回声语义，保证原定割接时刻与断流判定规则不变。

建议复核命令：

```bash
git -C /workspace status --short
/tmp/drillvenv/bin/python -m pyflakes /workspace/app /workspace/scripts/address_watch_check.py /workspace/scripts/cutover_demo.py
/tmp/drillvenv/bin/python -m compileall -q /workspace/app /workspace/scripts
/tmp/drillvenv/bin/python -c "import yaml; yaml.safe_load(open('/workspace/docker-compose.yml')); yaml.safe_load(open('/workspace/docker-compose.cutover.yml'))"
python3 /workspace/scripts/address_watch_check.py
```

---

## 9. 待完成项 / 后续建议

1. **【首要】在具备 Docker 的主机执行一次容器换址验收**：本沙箱无 Docker 运行时，`docker compose up --build` 与 `scripts/cutover_docker_swap.sh` 未在真实 Docker 上跑过；Compose YAML/插值与脚本语法已核对，本地等价四进程栈已完整验证同一代码路径。建议在目标环境按 4.2 节执行，并用 `python3 scripts/e2e_check.py` 复跑 59 项。重点确认：镜像内 Python 3.12 下依赖构建、uvloop 数据面、Docker 内嵌 DNS 对 `echo` 别名新 IP 的刷新时延（默认 2s 间隔）。
2. **真实浏览器人工点验**：jsdom 验证了 DOM 逻辑与渲染产物，但未做视觉截图/录屏；建议浏览器打开页面执行 4.2/4.3 步骤，确认面板与时间线观感及窄屏布局（新增面板在 ≤720px 单列）。
3. **换址事件进入演练事件流（可选增强）**：目前地址变化在转发器日志与 `/resolution` 中可见、网页面板每 2s 拉取；若希望在演练事件日志里出现 `echo_addr_changed`，可让 web 轮询 `/api/forwarder_status` 时把 `last_change` 与当前 run 关联写入事件（需处理多 run 与单活跃约束）。
4. **对接真实网络设备**：当前回声端/转发器是演练替身；实战可把转发器替换为真实两路 UDP 路径，或让引擎直接向真实网关地址发编号探测；地址 watcher 也可复用在引擎侧对转发器主机名的解析上（目前引擎只在 run 开始解析一次 fwd 主机名——fwd 地址在 Compose 中固定，但若转发器本身也会换 IP，可同样接入周期刷新）。
5. **运行历史持久化与多用户**：历史仍在内存（最近 30 次）、单活跃演练约束；如需审计可加 SQLite/运行列表 API、鉴权，并保持 uvicorn 单 worker 或外置 RunManager。
6. **故障模型增强 / 报告导出 / 生产加固**：时间窗/概率/乱序丢包；`GET /api/runs/{id}/export`（JSON/CSV/Markdown 割接报告，可把换址窗口事件并入）；页面目前无鉴权且绑定 `0.0.0.0:8000`，仅适合内网演练，正式使用应加反代、访问控制与 HTTPS。
