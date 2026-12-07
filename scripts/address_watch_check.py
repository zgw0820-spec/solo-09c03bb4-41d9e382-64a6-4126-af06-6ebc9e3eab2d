#!/usr/bin/env python3
"""回声端地址刷新专项验收（纯标准库 + app 模块，无需 FastAPI/venv）。

覆盖本次修复的全部关键语义，全部使用真实 asyncio UDP 套接字与真实
``RelayProtocol`` / 控制 HTTP，仅把 DNS 解析函数替换为脚本化协程：

1. 首次解析拿到旧址，探测经转发器到达旧址回声并原路回包；
2. DNS 暂时失败 → 解析计数增加但 current 仍是旧址，继续发包成功（last-good）；
3. DNS 查得慢（超过解析超时）→ 本轮刷新超时失败，current 不变，发包不受影响；
4. 解析到新 IPv4 → current 切换；**后续**探测只走新址，旧址收到的包数
   不再增加；每笔探测在转发器恰好发送一次（无重发）；
5. 换址瞬间，已发往旧址、回包延迟在途的 #5，仍由转发器按原编号从
   「已知旧址地址」识别并转回发起方；
6. 控制面 ``GET /resolution``、``POST /resolve``、
   ``POST /resolution-config``（含非法值 400）与周期刷新任务、kick 均工作。

用法：python3 scripts/address_watch_check.py
退出码 0 表示全部通过。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.address_watch import EchoAddressWatcher, pick_echo_addr  # noqa: E402
from app.forwarder import RelayProtocol, FaultState, start_control_http  # noqa: E402
from app.protocol import decode_probe, encode_probe  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    return bool(ok)


def free_tcp_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def addrinfo_for(addr: tuple[str, int]):
    return [(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP, "", addr)]


class EchoPeer(asyncio.DatagramProtocol):
    """最小回声端：可对指定编号附加回包延迟，用于制造旧址在途回包。"""

    def __init__(self, delay_seqs: set[int] | None = None, delay_s: float = 0.0) -> None:
        self.transport: asyncio.DatagramTransport | None = None
        self.received: list[bytes] = []
        self.delay_seqs = delay_seqs or set()
        self.delay_s = delay_s

    def connection_made(self, transport: asyncio.BaseTransport) -> None:  # type: ignore[override]
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:  # type: ignore[override]
        self.received.append(data)
        probe = decode_probe(data)
        seq = int(probe["seq"]) if probe and probe.get("seq") is not None else None
        delay = self.delay_s if seq in self.delay_seqs else 0.0
        if delay:
            asyncio.get_running_loop().call_later(delay, self._reply, data, addr)
        else:
            self._reply(data, addr)

    def _reply(self, data: bytes, addr: tuple[str, int]) -> None:
        if self.transport is not None:
            self.transport.sendto(data, addr)


class ClientProtocol(asyncio.DatagramProtocol):
    """模拟网页引擎侧的 UDP 端点，收集转发器转回的回包。"""

    def __init__(self) -> None:
        self.transport: asyncio.DatagramTransport | None = None
        self.inbox: asyncio.Queue[tuple[bytes, tuple[str, int]]] = asyncio.Queue()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:  # type: ignore[override]
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:  # type: ignore[override]
        self.inbox.put_nowait((data, addr))


class ScriptedResolver:
    """按脚本返回解析结果 / 抛错 / 慢查询的 getaddrinfo 替身。"""

    def __init__(self, old_addr: tuple[str, int], new_addr: tuple[str, int]) -> None:
        self.old_addr = old_addr
        self.new_addr = new_addr
        self.mode = "old"  # old | new | fail | slow
        self.calls = 0
        self.slow_s = 3.0

    async def __call__(self, host: str, port: int, *, type: int = 0, **_kw):
        self.calls += 1
        if self.mode == "fail":
            raise socket.gaierror(-2, "scripted DNS failure")
        if self.mode == "slow":
            await asyncio.sleep(self.slow_s)
            return addrinfo_for(self.old_addr)
        if self.mode == "new":
            return addrinfo_for(self.new_addr)
        return addrinfo_for(self.old_addr)


async def wait_seq(client: ClientProtocol, seq: int, timeout: float = 3.0) -> dict | None:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return None
        try:
            data, _addr = await asyncio.wait_for(client.inbox.get(), timeout=remaining)
        except asyncio.TimeoutError:
            return None
        probe = decode_probe(data)
        if probe and int(probe["seq"]) == seq:
            return probe


def http_json(method: str, url: str, body: dict | None = None, timeout: float = 5.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"_raw": raw}


async def main_async() -> int:
    print("== 回声端地址刷新专项验收 ==")
    loop = asyncio.get_running_loop()

    # 纯函数挑选策略
    check("pick_echo_addr 优先 IPv4 且保持顺序",
          pick_echo_addr(
              [(socket.AF_INET6, socket.SOCK_DGRAM, 0, "", ("::1", 9000, 0, 0)),
               (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("127.0.0.9", 9000))],
              9000) == ("127.0.0.9", 9000))
    check("pick_echo_addr 空结果返回 None", pick_echo_addr([], 9000) is None)

    # 两个真实回声端：旧址 127.0.0.1:PA，新址 127.0.0.2:PB（端口各自分配）。
    echo_old = EchoPeer()
    echo_new = EchoPeer()
    old_transport, _ = await loop.create_datagram_endpoint(
        lambda: echo_old, local_addr=("127.0.0.1", 0))
    new_transport, _ = await loop.create_datagram_endpoint(
        lambda: echo_new, local_addr=("127.0.0.2", 0))
    old_addr = old_transport.get_extra_info("sockname")[:2]
    new_addr = new_transport.get_extra_info("sockname")[:2]
    print(f"  旧址回声 {old_addr} / 新址回声 {new_addr}")

    resolver = ScriptedResolver(old_addr, new_addr)
    watcher = EchoAddressWatcher(
        host="echo-cutover", port=old_addr[1], interval_s=0.5,
        resolve_timeout_s=0.35, loop=loop, getaddrinfo=resolver,
    )
    fault = FaultState()
    ctrl_port = free_tcp_port()
    ctrl_server = start_control_http("old", ctrl_port, fault, watcher, loop)

    relay_proto = RelayProtocol("old", watcher.state, fault, loop)
    relay_transport, _ = await loop.create_datagram_endpoint(
        lambda: relay_proto, local_addr=("127.0.0.1", 0))
    relay_addr = relay_transport.get_extra_info("sockname")[:2]

    client = ClientProtocol()
    client_transport, _ = await loop.create_datagram_endpoint(
        lambda: client, local_addr=("127.0.0.1", 0))

    async def send_seq(seq: int, path: str = "old") -> None:
        payload = encode_probe(seq, path, "addr-check-run")
        client_transport.sendto(payload, relay_addr)

    try:
        # ---- 1. 首次解析 + 基本往返 -------------------------------------
        snap = await watcher.refresh()
        check("首次解析 current=旧址", snap["current"] == f"{old_addr[0]}:{old_addr[1]}",
              snap["current"])
        check("known 含旧址", f"{old_addr[0]}:{old_addr[1]}" in snap["known_addrs"])
        await send_seq(1)
        got = await wait_seq(client, 1)
        check("#1 经转发器到旧址并收到回包", got is not None and int(got["seq"]) == 1)
        await asyncio.sleep(0.1)
        check("旧址回声收到 #1（1 个数据报）", len(echo_old.received) == 1,
              str(len(echo_old.received)))
        check("转发计数按地址分桶记录旧址 1 笔",
              watcher.state.forwarded_by_addr.get(f"{old_addr[0]}:{old_addr[1]}") == 1,
              str(watcher.state.forwarded_by_addr))

        # ---- 2. DNS 暂时失败 → last-good 粘滞 ----------------------------
        resolver.mode = "fail"
        snap = await watcher.refresh()
        check("解析失败计 failure", snap["resolve_failures"] == 1)
        check("失败后 current 仍粘滞旧址", snap["current"] == f"{old_addr[0]}:{old_addr[1]}")
        check("last_error 已记录且提示继续使用旧地址",
              bool(snap["last_error"]) and "最近一次成功地址" in (snap["last_error"] or ""),
              snap["last_error"])
        await send_seq(2)
        got = await wait_seq(client, 2)
        check("DNS 失败期间 #2 仍按旧址发包并成功", got is not None)
        await asyncio.sleep(0.1)
        check("旧址回声累计收到 #1/#2", len(echo_old.received) == 2)

        # ---- 3. DNS 慢查询超过超时 → 不阻塞、粘滞旧地址 -------------------
        resolver.mode = "slow"  # 脚本睡眠 3s，watcher 超时 0.35s
        t0 = loop.time()
        snap = await watcher.refresh()
        elapsed = loop.time() - t0
        check("慢解析在超时阈值附近返回（<1.2s）", elapsed < 1.2, f"{elapsed:.2f}s")
        check("超时计 failure 且 current 不变",
              snap["resolve_failures"] == 2 and snap["current"] == f"{old_addr[0]}:{old_addr[1]}",
              f"failures={snap['resolve_failures']} current={snap['current']}")
        await send_seq(3)
        got = await wait_seq(client, 3, timeout=3.0)
        check("慢 DNS 期间 #3 照常发往旧址并成功", got is not None)
        await asyncio.sleep(0.1)
        check("旧址回声累计收到 3 个探测", len(echo_old.received) == 3)

        # ---- 4. 解析到新地址 → 后续探测走新址，无重发 --------------------
        resolver.mode = "new"
        snap = await watcher.refresh()
        check("解析到新址后 current=新址", snap["current"] == f"{new_addr[0]}:{new_addr[1]}",
              snap["current"])
        check("change_count=1 且 last_change 记录 old→new",
              snap["change_count"] == 1 and snap["last_change"]
              and snap["last_change"]["to"] == f"{new_addr[0]}:{new_addr[1]}"
              and snap["last_change"]["from"] == f"{old_addr[0]}:{old_addr[1]}",
              str(snap["last_change"]))
        check("known 同时保留旧址与新址",
              f"{old_addr[0]}:{old_addr[1]}" in snap["known_addrs"]
              and f"{new_addr[0]}:{new_addr[1]}" in snap["known_addrs"],
              str(snap["known_addrs"]))
        old_packets_before = len(echo_old.received)
        await send_seq(4)
        got = await wait_seq(client, 4)
        check("#4 经新址回声成功回包", got is not None)
        await asyncio.sleep(0.15)
        check("新址回声恰好收到 #4（1 个）", len(echo_new.received) == 1,
              str(len(echo_new.received)))
        check("旧址在切换后未再收到任何探测（无重发/无回退）",
              len(echo_old.received) == old_packets_before == 3,
              f"old received={len(echo_old.received)}")
        check("转发分桶：旧址 3、新址 1",
              watcher.state.forwarded_by_addr.get(f"{old_addr[0]}:{old_addr[1]}") == 3
              and watcher.state.forwarded_by_addr.get(f"{new_addr[0]}:{new_addr[1]}") == 1,
              str(watcher.state.forwarded_by_addr))
        check("转发器 forwarded 计数=4（每笔恰好一次）", fault.stats()["forwarded"] == 4,
              str(fault.stats()["forwarded"]))

        # ---- 5. 换址瞬间旧址在途回包按原编号结算 -------------------------
        # 先把当前目标切回旧址，并让旧址对 #5 的回包延迟 0.6s；
        # #5 发出后立刻再把解析切到新址，模拟“包已发往旧址、回包在途”。
        echo_old.delay_seqs = {5}
        echo_old.delay_s = 0.6
        resolver.mode = "old"
        await watcher.refresh()
        await send_seq(5)
        await asyncio.sleep(0.15)  # 确保 #5 已转发到旧址且延迟回包已排程
        resolver.mode = "new"
        await watcher.refresh()
        t_reply = loop.time()
        got = await wait_seq(client, 5, timeout=3.0)
        rtt = loop.time() - t_reply
        check("旧址延迟在途回包 #5 换址后仍按原编号转回", got is not None and int(got["seq"]) == 5,
              f"rtt_after_switch={rtt:.2f}s")
        await asyncio.sleep(0.2)
        st = fault.stats()
        check("#5 被计为已中继回包且无 orphan",
              st["replies_relayed"] >= 5 and st["orphan_replies"] == 0, str(st))
        check("旧址共收到 4 个探测（#1/#2/#3/#5），新址仍只有 #4",
              len(echo_old.received) == 4 and len(echo_new.received) == 1,
              f"old={len(echo_old.received)} new={len(echo_new.received)}")

        # ---- 6. 控制 HTTP 与周期任务 -------------------------------------
        # 控制面调用放到线程里：POST /resolve 会把刷新协程调度回本事件循环，
        # 若在循环线程内同步 urllib 会自我死锁（真实调用方是 curl / web 线程池）。
        status, health = await asyncio.to_thread(
            http_json, "GET", f"http://127.0.0.1:{ctrl_port}/health")
        check("GET /health 200 且内嵌 resolution",
              status == 200 and health.get("resolution", {}).get("current")
              == f"{new_addr[0]}:{new_addr[1]}", str(health.get("resolution", {}).get("current")))
        status, res = await asyncio.to_thread(
            http_json, "GET", f"http://127.0.0.1:{ctrl_port}/resolution")
        check("GET /resolution 200", status == 200 and res.get("ok") is True)
        status, cfg = await asyncio.to_thread(
            http_json, "POST", f"http://127.0.0.1:{ctrl_port}/resolution-config",
            {"interval_s": 0.5})
        check("POST /resolution-config interval=0.5 → 200",
              status == 200 and cfg.get("resolution", {}).get("interval_s") == 0.5,
              f"status={status}")
        status, bad = await asyncio.to_thread(
            http_json, "POST", f"http://127.0.0.1:{ctrl_port}/resolution-config",
            {"interval_s": 0})
        check("非法 interval=0 → 400", status == 400 and bad.get("ok") is False, f"status={status}")
        calls_before = resolver.calls
        status, resolved = await asyncio.to_thread(
            http_json, "POST", f"http://127.0.0.1:{ctrl_port}/resolve")
        check("POST /resolve 立即刷新 → 200 且解析计数增加",
              status == 200 and resolved.get("resolution", {}).get("current")
              == f"{new_addr[0]}:{new_addr[1]}" and resolver.calls == calls_before + 1,
              f"status={status} calls {calls_before}->{resolver.calls}")

        watcher.start_periodic()
        calls_before = resolver.calls
        await asyncio.sleep(1.3)  # interval=0.5：应至少有一次周期刷新
        check("周期刷新任务按可配间隔自动重解析", resolver.calls > calls_before,
              f"calls {calls_before}->{resolver.calls}")
        calls_before = resolver.calls
        watcher.kick()  # 从事件循环线程调用线程安全 kick
        deadline = loop.time() + 1.0
        while loop.time() < deadline and resolver.calls == calls_before:
            await asyncio.sleep(0.05)
        check("kick() 可立即触发一轮刷新", resolver.calls > calls_before,
              f"calls {calls_before}->{resolver.calls}")
        await watcher.stop()

    finally:
        client_transport.close()
        relay_transport.close()
        old_transport.close()
        new_transport.close()
        ctrl_server.shutdown()

    print("\n" + "=" * 64)
    passed = sum(1 for _, ok, _ in results if ok)
    failed = sum(1 for _, ok, _ in results if not ok)
    print(f"地址专项验收：{passed} 通过 / {failed} 失败，共 {len(results)} 项")
    if failed:
        print("\n失败项：")
        for name, ok, detail in results:
            if not ok:
                print(f"  - {name} :: {detail}")
        return 1
    print("🎉 地址刷新专项全部通过")
    return 0


def main() -> int:
    try:
        return asyncio.run(main_async())
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        print(f"\n!! 专项脚本异常: {type(exc).__name__}: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
