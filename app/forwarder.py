"""两路 UDP 转发器（旧路 / 新路各一个进程）。

职责：
1. 接收演练网页后端发来的编号探测包；
2. 原样转发给同一个 UDP 回声端；
3. 收到回声端的回包后，按包内编号找到发起方地址并转回。

回声端地址更新（本次修复的核心）
--------------------------------
回声端主机名不再只在启动时解析一次：``EchoAddressWatcher`` 按可配置间隔
（``--echo-resolve-interval`` / 环境变量 ``ECHO_RESOLVE_INTERVAL``，默认 3s）
周期重解析；单次解析超时（``--echo-resolve-timeout`` /
``ECHO_RESOLVE_TIMEOUT``，默认 2s）。DNS 慢或暂时失败时粘滞最近一次成功
地址继续发包；解析到新 IPv4 后，**仅后续探测**改走新址，已转发的探测不
重发。所有曾解析到的地址（含旧址）都在 ``known`` 集合中，因此换址瞬间
旧址在途的回声回包仍按包内原编号经 ``pending`` 表转回网页，由引擎按原
编号与原时限结算。转发器进程与正在进行的演练均无需重启。

故障注入（由网页后端在每次演练前通过控制 HTTP 下发，演练后复位）：
- ``latency_ms`` + ``latency_seqs``：对指定编号的“回包转发”附加延迟，
  用来模拟旧路慢回（延迟超过单包等待时限即被判超时）；
- ``drop_seqs`` / ``drop_first_n``：直接丢弃指定探测包，
  用来模拟新路短时丢包（回声端收不到，发起方按超时判定）。

控制端口仅暴露在 Compose 内网，不发布到宿主机（本机验收脚本经回环直连）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .address_watch import EchoAddressState, EchoAddressWatcher, positive_float
from .protocol import decode_probe


@dataclass
class FaultConfig:
    latency_ms: int = 0
    latency_seqs: list[int] | None = None
    drop_seqs: list[int] | None = None
    drop_first_n: int = 0

    def public(self) -> dict[str, Any]:
        return {
            "latency_ms": self.latency_ms,
            "latency_seqs": list(self.latency_seqs) if self.latency_seqs else None,
            "drop_seqs": list(self.drop_seqs) if self.drop_seqs else None,
            "drop_first_n": self.drop_first_n,
        }


class FaultState:
    """控制线程写、asyncio 线程读；整对象替换 + 锁保证一致快照。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cfg = FaultConfig()
        self.first_n_seen = 0
        self.probes = 0
        self.forwarded = 0
        self.replies_relayed = 0
        self.delayed_relayed = 0
        self.dropped = 0
        self.orphan_replies = 0
        # 收到但来源地址不在“已知回声地址集”的回包数（换址/异常排障用）。
        self.unknown_source_replies = 0

    def snapshot(self) -> FaultConfig:
        with self._lock:
            return self._cfg

    def apply(self, raw: dict[str, Any]) -> FaultConfig:
        cfg = FaultConfig(
            latency_ms=max(0, int(raw.get("latency_ms", 0) or 0)),
            latency_seqs=_seq_list(raw.get("latency_seqs")),
            drop_seqs=_seq_list(raw.get("drop_seqs")),
            drop_first_n=max(0, int(raw.get("drop_first_n", 0) or 0)),
        )
        with self._lock:
            self._cfg = cfg
            self.first_n_seen = 0  # 新故障配置意味着新一轮演练
        return cfg

    def reset(self) -> FaultConfig:
        return self.apply({})

    def bump(self, name: str) -> None:
        with self._lock:
            setattr(self, name, getattr(self, name) + 1)

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "probes": self.probes,
                "forwarded": self.forwarded,
                "replies_relayed": self.replies_relayed,
                "delayed_relayed": self.delayed_relayed,
                "dropped": self.dropped,
                "orphan_replies": self.orphan_replies,
                "unknown_source_replies": self.unknown_source_replies,
                "drop_first_n_seen": self.first_n_seen,
            }


def _seq_list(value: Any) -> list[int] | None:
    if not value:
        return None
    out: list[int] = []
    for item in value:
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            continue
    return out or None


class RelayProtocol(asyncio.DatagramProtocol):
    def __init__(
        self,
        name: str,
        addr_state: EchoAddressState,
        state: FaultState,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self.name = name
        self.addr_state = addr_state
        self.state = state
        self.loop = loop
        self.transport: asyncio.DatagramTransport | None = None
        # seq -> (发起方地址, 登记单调时间)
        self.pending: dict[int, tuple[tuple[str, int], float]] = {}

    def connection_made(self, transport: asyncio.BaseTransport) -> None:  # type: ignore[override]
        self.transport = transport  # type: ignore[assignment]
        print(
            f"[fwd-{self.name}] relay socket up, echo={self.addr_state.host}:"
            f"{self.addr_state.port} current={self.addr_state.current} "
            f"known={sorted(self.addr_state.known)}",
            flush=True,
        )

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:  # type: ignore[override]
        # 来源属于“任意一次成功解析到的回声地址”（含已更换的旧址）即按回包处理；
        # 这样换址后旧址在途回包不会被误判成新探测。
        if self.addr_state.is_known(addr):
            self._on_echo_reply(data, addr)
        else:
            self._on_probe(data, addr)

    # ---- 探测包：网页后端 -> 转发器 -> 回声端 ---------------------------
    def _on_probe(self, data: bytes, client_addr: tuple[str, int]) -> None:
        probe = decode_probe(data)
        seq = probe["seq"] if probe else None
        self.state.bump("probes")
        cfg = self.state.snapshot()

        if self._is_dropped(cfg, seq):
            self.state.bump("dropped")
            print(f"[fwd-{self.name}] DROP seq={seq} from={client_addr}", flush=True)
            return

        if seq is not None:
            self.pending[seq] = (client_addr, time.monotonic())
            self._schedule_pending_cleanup(seq)

        if self.transport is None:
            return
        # 每一笔探测只在到达时按“当前最新成功地址”发送一次；
        # 地址切换不触发任何重发，已转发的探测保持原去向。
        target = self.addr_state.current
        if target is None:
            # 启动后首轮解析尚未成功（DNS 暂时不可用）：不丢弃登记，
            # 下一笔探测会使用粘滞/新解析地址；本笔无法发送，由引擎超时判定。
            print(
                f"[fwd-{self.name}] seq={seq} 暂无可用回声地址（等待首次解析），"
                f"本笔不发送",
                flush=True,
            )
            return
        self.transport.sendto(data, target)
        self.addr_state.note_forward(target)
        self.state.bump("forwarded")
        target_tag = f"-> echo {target[0]}:{target[1]}"
        if cfg.latency_ms:
            match = cfg.latency_seqs is None or (seq is not None and seq in cfg.latency_seqs)
            if match:
                print(
                    f"[fwd-{self.name}] forward seq={seq} {target_tag} "
                    f"(reply delay {cfg.latency_ms}ms)",
                    flush=True,
                )
            else:
                print(f"[fwd-{self.name}] forward seq={seq} {target_tag}", flush=True)
        else:
            print(f"[fwd-{self.name}] forward seq={seq} {target_tag}", flush=True)

    def _is_dropped(self, cfg: FaultConfig, seq: int | None) -> bool:
        if seq is not None and cfg.drop_seqs and seq in cfg.drop_seqs:
            return True
        if cfg.drop_first_n > 0:
            with self.state._lock:
                self.state.first_n_seen += 1
                seen = self.state.first_n_seen
            if seen <= cfg.drop_first_n:
                return True
        return False

    # ---- 回包：回声端 -> 转发器 -> 网页后端 -----------------------------
    def _on_echo_reply(self, data: bytes, echo_addr: tuple[str, int]) -> None:
        probe = decode_probe(data)
        seq = probe["seq"] if probe else None
        if seq is None or seq not in self.pending:
            self.state.bump("orphan_replies")
            print(f"[fwd-{self.name}] orphan reply seq={seq} from={echo_addr}", flush=True)
            return

        client_addr, _born = self.pending.pop(seq)
        cfg = self.state.snapshot()
        delay_ms = 0
        if cfg.latency_ms > 0:
            if cfg.latency_seqs is None or seq in cfg.latency_seqs:
                delay_ms = cfg.latency_ms

        if delay_ms > 0:
            self.loop.create_task(self._delayed_relay(data, client_addr, seq, delay_ms))
        else:
            self._relay(data, client_addr, seq, delayed=False)

    def _relay(
        self, data: bytes, client_addr: tuple[str, int], seq: int | None, *, delayed: bool
    ) -> None:
        if self.transport is None:
            return
        self.transport.sendto(data, client_addr)
        self.state.bump("delayed_relayed" if delayed else "replies_relayed")
        tag = " delayed" if delayed else ""
        print(f"[fwd-{self.name}] relay reply seq={seq}{tag} -> {client_addr}", flush=True)

    async def _delayed_relay(
        self, data: bytes, client_addr: tuple[str, int], seq: int | None, delay_ms: int
    ) -> None:
        await asyncio.sleep(delay_ms / 1000.0)
        self._relay(data, client_addr, seq, delayed=True)

    def _schedule_pending_cleanup(self, seq: int) -> None:
        # 每条登记都安排一次惰性清理；TTL 30s，避免异常编号长期占表。
        self.loop.call_later(30.0, self._cleanup_pending, seq)

    def _cleanup_pending(self, seq: int) -> None:
        item = self.pending.get(seq)
        if item is not None and time.monotonic() - item[1] >= 29.5:
            self.pending.pop(seq, None)


def start_control_http(
    name: str,
    port: int,
    state: FaultState,
    watcher: EchoAddressWatcher | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def _json(self, code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw_body = self.rfile.read(length) if length else b"{}"
            try:
                payload = json.loads(raw_body.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                return {"__invalid_json__": True}
            return payload if isinstance(payload, dict) else {}

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0].rstrip("/")
            resolution = watcher.snapshot() if watcher is not None else None
            if path in ("/health", ""):
                self._json(
                    200,
                    {"ok": True, "service": "forwarder", "name": name,
                     "fault": state.snapshot().public(), "stats": state.stats(),
                     "resolution": resolution},
                )
            elif path == "/stats":
                self._json(200, {"ok": True, "name": name, "stats": state.stats(),
                                 "resolution": resolution})
            elif path == "/resolution":
                if watcher is None:
                    self._json(404, {"ok": False, "error": "resolution watcher disabled"})
                else:
                    self._json(200, {"ok": True, "name": name, "resolution": resolution})
            else:
                self._json(404, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0].rstrip("/")
            payload = self._read_json()
            if payload.get("__invalid_json__"):
                self._json(400, {"ok": False, "error": "invalid JSON"})
                return
            if path == "/fault":
                cfg = state.apply(payload)
                print(f"[fwd-{name}] fault config -> {cfg.public()}", flush=True)
                self._json(200, {"ok": True, "name": name, "fault": cfg.public()})
            elif path == "/reset":
                cfg = state.reset()
                print(f"[fwd-{name}] fault reset", flush=True)
                self._json(200, {"ok": True, "name": name, "fault": cfg.public()})
            elif path == "/resolve":
                if watcher is None or loop is None:
                    self._json(404, {"ok": False, "error": "resolution watcher disabled"})
                    return
                # 在事件循环线程内同步执行一轮刷新并等待结果，便于换址脚本
                # 调用后立刻拿到新地址；周期任务自身的锁会串行化并发刷新。
                try:
                    fut = asyncio.run_coroutine_threadsafe(watcher.refresh(), loop)
                    snap = fut.result(timeout=watcher.resolve_timeout_s + 3.0)
                except Exception as exc:  # noqa: BLE001
                    self._json(504, {"ok": False, "error": f"refresh failed: {exc}"})
                    return
                print(f"[fwd-{name}] manual resolve -> current={snap['current']} "
                      f"changes={snap['change_count']}", flush=True)
                self._json(200, {"ok": True, "name": name, "resolution": snap})
            elif path == "/resolution-config":
                if watcher is None:
                    self._json(404, {"ok": False, "error": "resolution watcher disabled"})
                    return
                if "interval_s" not in payload:
                    self._json(400, {"ok": False, "error": "缺少 interval_s"})
                    return
                try:
                    new_interval = positive_float(
                        payload.get("interval_s"), minimum=0.1, maximum=3600.0
                    )
                except ValueError as exc:
                    self._json(400, {"ok": False, "error": str(exc)})
                    return
                actual = watcher.set_interval(new_interval)
                print(f"[fwd-{name}] resolve interval -> {actual:g}s", flush=True)
                self._json(200, {"ok": True, "name": name,
                                 "resolution": watcher.snapshot()})
            else:
                self._json(404, {"ok": False, "error": "not found"})

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    thread = threading.Thread(target=server.serve_forever, name=f"fwd-{name}-ctrl", daemon=True)
    thread.start()
    return server


async def run_async(args: argparse.Namespace) -> None:
    state = FaultState()
    loop = asyncio.get_running_loop()

    def _on_change(old: tuple[str, int] | None, new: tuple[str, int]) -> None:
        print(
            f"[fwd-{args.name}] *** echo address changed: {old[0] if old else None}:"
            f"{old[1] if old else '?'} -> {new[0]}:{new[1]}；"
            f"后续探测改走新址，已转发探测不重发，旧址在途回包按原编号结算 ***",
            flush=True,
        )

    watcher = EchoAddressWatcher(
        host=args.echo_host,
        port=args.echo_port,
        interval_s=args.echo_resolve_interval,
        resolve_timeout_s=args.echo_resolve_timeout,
        loop=loop,
        on_change=_on_change,
    )
    control = start_control_http(args.name, args.control_port, state, watcher, loop)

    # 启动前先解析一次，拿到初始地址再挂数据面 socket；失败也不退出，
    # 由后台周期刷新按间隔重试（期间到达的探测按无可用地址处理，引擎超时）。
    await watcher.refresh()
    watcher.start_periodic()

    await loop.create_datagram_endpoint(
        lambda: RelayProtocol(args.name, watcher.state, state, loop),
        local_addr=("0.0.0.0", args.listen_port),
    )
    print(
        f"[fwd-{args.name}] listening UDP 0.0.0.0:{args.listen_port} -> "
        f"echo {args.echo_host}:{args.echo_port} "
        f"(resolve interval={args.echo_resolve_interval:g}s, "
        f"timeout={args.echo_resolve_timeout:g}s, current={watcher.state.current}) ; "
        f"control HTTP :{args.control_port}",
        flush=True,
    )
    try:
        await asyncio.Event().wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await watcher.stop()
        control.shutdown()


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return positive_float(raw, minimum=0.1, maximum=3600.0, default=default)
    except ValueError:
        return default


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="UDP probe forwarder with fault injection")
    p.add_argument("--name", required=True, choices=["old", "new"])
    p.add_argument("--listen-port", type=int, default=9101)
    p.add_argument("--echo-host", default=os.environ.get("ECHO_HOST", "echo"))
    p.add_argument("--echo-port", type=int,
                   default=int(os.environ.get("ECHO_PORT", "9000") or 9000))
    p.add_argument("--control-port", type=int, default=8081)
    p.add_argument(
        "--echo-resolve-interval",
        type=float,
        default=_env_float("ECHO_RESOLVE_INTERVAL", 3.0),
        help="回声端地址重新解析间隔（秒），默认 3；也可用环境变量 "
             "ECHO_RESOLVE_INTERVAL 配置，运行中可经 POST /resolution-config 调整",
    )
    p.add_argument(
        "--echo-resolve-timeout",
        type=float,
        default=_env_float("ECHO_RESOLVE_TIMEOUT", 2.0),
        help="单次 DNS 解析超时（秒），默认 2；也可用 ECHO_RESOLVE_TIMEOUT 配置",
    )
    return p


def main() -> None:
    args = build_parser().parse_args()
    try:
        asyncio.run(run_async(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
