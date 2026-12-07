"""回声端地址的周期重解析与「最近一次成功地址」粘滞。

背景（割接演练中的真实缺陷）
----------------------------
两个转发器启动时把 ``echo`` 主机名只解析一次并永久缓存该 IPv4；演练中途
回声端更换 IPv4（旧实例停止、新实例在新地址提供服务）后，转发器仍把探测
发往旧址，且把来自新址的回包误判成探测，导致同一轮探测持续超时。

本模块提供 ``EchoAddressWatcher``：

1. 按可配置间隔（``interval_s``，CLI/环境变量/控制 HTTP 均可调）周期性
   重新解析回声端主机名；
2. 单次解析带超时（``resolve_timeout_s``），DNS 查得慢不会拖垮刷新循环；
3. 解析失败 / 超时 / 结果为空时**保留最近一次成功解析出的地址**继续发包
   （last-good sticky），绝不把目标清空；
4. 每次成功解析到的地址（含旧址）都并入 ``known`` 集合：换址后，旧址上
   在途的回声回包仍能被转发器识别为「回声回包」，并按包内原编号经
   ``RelayProtocol.pending`` 表转回网页；
5. 解析到与当前不同的新地址时只切换**后续**发包目标；不重发任何已转发
   探测（本模块没有任何重传逻辑），已发出的包与在途回包的结算仍由
   引擎按原编号 / 原时限完成。

所有状态变更都在 asyncio 事件循环线程内完成；控制 HTTP 线程只通过
``snapshot()`` 读取一致性快照。
"""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from typing import Any, Awaitable, Callable

Addr = tuple[str, int]
# 与 loop.getaddrinfo 兼容的解析协程：(host, port, *, type=...) -> addrinfo 列表
GetAddrInfo = Callable[..., Awaitable[list[tuple[Any, ...]]]]

MAX_HISTORY = 20
MAX_KNOWN = 64


def pick_echo_addr(infos: list[tuple[Any, ...]], port: int) -> Addr | None:
    """从 getaddrinfo 结果中挑选回声地址。

    割接场景明确是 IPv4 换址，因此优先取 ``AF_INET`` 且保持解析器返回顺序
    （Docker 内嵌 DNS / 普通 DNS 对单 A 记录只返回一项）；没有 IPv4 时
    退回任意地址族（IPv6 去掉 zone 后缀）。
    """
    if not infos:
        return None
    v4 = [info for info in infos if info[0] == socket.AF_INET]
    pool = v4 if v4 else list(infos)
    family, _socktype, _proto, _canon, sockaddr = pool[0]
    ip = sockaddr[0]
    port = int(sockaddr[1]) if len(sockaddr) > 1 and sockaddr[1] else port
    if family == socket.AF_INET6:
        ip = ip.split("%", 1)[0]
    return (ip, port)


def fmt_addr(addr: Addr | None) -> str | None:
    return f"{addr[0]}:{addr[1]}" if addr else None


class EchoAddressState:
    """解析状态与计数；事件循环线程写、HTTP 线程读，锁保护快照。"""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self._lock = threading.Lock()
        self.current: Addr | None = None
        # 所有曾成功解析到的回声地址（旧址必须保留，用于识别在途回包来源）。
        self.known: dict[Addr, float] = {}
        # 实际转发计数按目标地址分桶，用于核验「新址只接后续包、无重发」。
        self.forwarded_by_addr: dict[str, int] = {}
        self.resolve_attempts = 0
        self.resolve_success = 0
        self.resolve_failures = 0
        self.change_count = 0
        self.last_attempt_mono: float | None = None
        self.last_success_mono: float | None = None
        self.last_error: str | None = None
        self.last_change: dict[str, Any] | None = None
        self.history: list[dict[str, Any]] = []

    def add_known(self, addr: Addr) -> None:
        with self._lock:
            self.known[addr] = time.monotonic()
            if len(self.known) > MAX_KNOWN:
                for old in sorted(self.known, key=self.known.get)[: len(self.known) - MAX_KNOWN]:
                    self.known.pop(old, None)

    def is_known(self, addr: tuple[str, int]) -> bool:
        with self._lock:
            return addr in self.known

    def note_forward(self, addr: Addr) -> None:
        key = fmt_addr(addr) or "?"
        with self._lock:
            self.forwarded_by_addr[key] = self.forwarded_by_addr.get(key, 0) + 1

    def record_attempt(self) -> None:
        with self._lock:
            self.resolve_attempts += 1
            self.last_attempt_mono = time.monotonic()

    def record_success(self, addr: Addr) -> None:
        with self._lock:
            self.resolve_success += 1
            self.last_success_mono = time.monotonic()
            self.last_error = None

    def record_failure(self, error: str) -> None:
        with self._lock:
            self.resolve_failures += 1
            self.last_error = error

    def record_change(self, old: Addr | None, new: Addr) -> None:
        now_wall = time.strftime("%Y-%m-%d %H:%M:%S")
        entry = {
            "at_wall": now_wall,
            "from": fmt_addr(old),
            "to": fmt_addr(new),
            "change_no": self.change_count + 1,
        }
        with self._lock:
            self.change_count += 1
            self.last_change = entry
            self.history.append(entry)
            if len(self.history) > MAX_HISTORY:
                self.history = self.history[-MAX_HISTORY:]

    def snapshot(self, *, interval_s: float, resolve_timeout_s: float) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            return {
                "host": self.host,
                "port": self.port,
                "interval_s": interval_s,
                "resolve_timeout_s": resolve_timeout_s,
                "current": fmt_addr(self.current),
                "current_addr": list(self.current) if self.current else None,
                "known_addrs": [fmt_addr(a) for a in sorted(self.known)],
                "resolve_attempts": self.resolve_attempts,
                "resolve_success": self.resolve_success,
                "resolve_failures": self.resolve_failures,
                "change_count": self.change_count,
                "last_attempt_ago_ms": int((now - self.last_attempt_mono) * 1000)
                if self.last_attempt_mono is not None
                else None,
                "last_success_ago_ms": int((now - self.last_success_mono) * 1000)
                if self.last_success_mono is not None
                else None,
                "last_error": self.last_error,
                "last_change": dict(self.last_change) if self.last_change else None,
                "history": list(self.history),
                "forwarded_by_addr": dict(self.forwarded_by_addr),
            }


class EchoAddressWatcher:
    """周期解析回声主机名并维护当前目标地址的后台任务。

    用法（转发器进程内）::

        watcher = EchoAddressWatcher(host="echo", port=9000, interval_s=2.0,
                                    resolve_timeout_s=2.0, loop=loop)
        await watcher.refresh()          # 启动前先解析一次，拿到初始地址
        protocol = RelayProtocol(..., watcher.state)
        watcher.start_periodic()         # 后台按间隔刷新
        # 控制 HTTP 线程需要立即刷新时：
        loop.call_soon_threadsafe(watcher.kick_event.set)
        # 或直接跨线程调度 await watcher.refresh()
    """

    def __init__(
        self,
        *,
        host: str,
        port: int,
        interval_s: float = 3.0,
        resolve_timeout_s: float = 2.0,
        loop: asyncio.AbstractEventLoop | None = None,
        getaddrinfo: GetAddrInfo | None = None,
        on_change: Callable[[Addr | None, Addr], None] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.interval_s = float(interval_s)
        self.resolve_timeout_s = float(resolve_timeout_s)
        self._loop = loop or asyncio.get_running_loop()
        self._getaddrinfo: GetAddrInfo = getaddrinfo or self._loop.getaddrinfo
        self._on_change = on_change
        self.state = EchoAddressState(host, port)
        self._lock = asyncio.Lock()
        self._kick: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None
        self._stopping = False

    # ---- 配置 -------------------------------------------------------------
    def set_interval(self, seconds: float) -> float:
        """运行时调整刷新间隔（控制 HTTP 调用）；限制在 0.1–3600s。"""
        self.interval_s = min(3600.0, max(0.1, float(seconds)))
        return self.interval_s

    def kick(self) -> None:
        """从任意线程请求刷新循环立即跑一轮（不等下一个间隔）。"""
        if self._kick is not None and not self._stopping:
            self._loop.call_soon_threadsafe(self._kick.set)

    def start_periodic(self) -> None:
        if self._task is None:
            self._kick = asyncio.Event()
            self._task = self._loop.create_task(self._periodic(), name="echo-addr-watch")

    async def stop(self) -> None:
        self._stopping = True
        if self._kick is not None:
            self._kick.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None

    # ---- 解析 -------------------------------------------------------------
    async def refresh(self) -> dict[str, Any]:
        """执行一轮解析并更新状态；任何解析异常都被吸收并粘滞旧地址。

        用 ``asyncio.Lock`` 串行化周期任务与控制面 ``POST /resolve`` 的并发
        刷新，避免两轮解析交错更新状态。
        """
        async with self._lock:
            return await self._refresh_locked()

    async def _refresh_locked(self) -> dict[str, Any]:
        st = self.state
        st.record_attempt()
        try:
            infos = await asyncio.wait_for(
                self._getaddrinfo(self.host, self.port, type=socket.SOCK_DGRAM),
                timeout=self.resolve_timeout_s,
            )
        except asyncio.TimeoutError:
            st.record_failure(
                f"DNS 解析超过 {self.resolve_timeout_s:g}s 未返回；"
                f"按最近一次成功地址 {fmt_addr(st.current)} 继续发包"
            )
            return st.snapshot(interval_s=self.interval_s,
                              resolve_timeout_s=self.resolve_timeout_s)
        except Exception as exc:  # noqa: BLE001 - DNS 暂时失败不能影响转发
            st.record_failure(
                f"DNS 解析失败 {type(exc).__name__}: {exc}；"
                f"按最近一次成功地址 {fmt_addr(st.current)} 继续发包"
            )
            return st.snapshot(interval_s=self.interval_s,
                              resolve_timeout_s=self.resolve_timeout_s)

        candidate = pick_echo_addr(list(infos), self.port)
        if candidate is None:
            st.record_failure(
                f"DNS 对 {self.host} 的解析结果为空；"
                f"按最近一次成功地址 {fmt_addr(st.current)} 继续发包"
            )
            return st.snapshot(interval_s=self.interval_s,
                              resolve_timeout_s=self.resolve_timeout_s)

        st.record_success(candidate)
        st.add_known(candidate)
        old = st.current
        if old is None:
            # 启动后首次成功解析。
            st.current = candidate
        elif candidate != old:
            st.current = candidate
            st.record_change(old, candidate)
            if self._on_change is not None:
                try:
                    self._on_change(old, candidate)
                except Exception:  # noqa: BLE001 - 回调仅用于日志，不能影响刷新
                    pass
        return st.snapshot(interval_s=self.interval_s,
                          resolve_timeout_s=self.resolve_timeout_s)

    async def _periodic(self) -> None:
        assert self._kick is not None
        try:
            while not self._stopping:
                try:
                    await asyncio.wait_for(self._kick.wait(), timeout=self.interval_s)
                except asyncio.TimeoutError:
                    pass
                self._kick.clear()
                if self._stopping:
                    break
                await self.refresh()
        except asyncio.CancelledError:
            raise

    def snapshot(self) -> dict[str, Any]:
        return self.state.snapshot(
            interval_s=self.interval_s, resolve_timeout_s=self.resolve_timeout_s
        )


def positive_float(value: Any, *, minimum: float = 0.1, maximum: float = 3600.0,
                   default: float | None = None) -> float:
    """命令行/环境变量用的浮点解析；非法时返回 default 或抛 ValueError。"""
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        if default is not None:
            return default
        raise ValueError(f"非法浮点参数: {value!r}") from exc
    if not (minimum <= out <= maximum):
        if default is not None:
            return default
        raise ValueError(f"数值 {out} 超出允许范围 [{minimum}, {maximum}]")
    return out
