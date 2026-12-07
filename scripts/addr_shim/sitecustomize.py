"""本地「回声端换 IPv4」演练用的 DNS 解析脚本桩（测试接缝，非生产代码）。

为什么需要它
------------
本沙箱没有 Docker / root，无法改 /etc/hosts 或在 53 端口跑 DNS。为了在
**真实的转发器进程、真实的 asyncio 重解析循环、真实 UDP 数据面**上复现
「回声端主机名解析到的 IPv4 从 127.0.0.1 换到 127.0.0.2」，本文件以
``sitecustomize`` 方式在 Python 启动时把 ``socket.getaddrinfo`` 包一层：
当查询的主机名等于环境变量 ``ADDR_SHIM_HOST``（默认 ``echo-cutover``）时，
按 ``ADDR_SHIM_FILE`` 指向的指令文件返回脚本化 A 记录；其他主机名一律
委托给系统真实解析器，不影响 web / 控制面。

指令文件每行一条（取第一行）：
    OK <ipv4>              解析成功，返回单条 A 记录 <ipv4>
    FAIL                    解析暂时失败（抛 socket.gaierror）
    SLOW <秒> <ipv4>        先阻塞指定秒数（模拟 DNS 查得慢）再返回 <ipv4>

用法见 scripts/cutover_local.sh 与 scripts/cutover_swap.sh。
生产 Docker Compose 不使用本桩：转发器直接对服务名 ``echo`` 走 Docker
内嵌 DNS（127.0.0.11）的真实周期重解析。
"""

from __future__ import annotations

import os
import socket
import time

_SHIM_FILE = os.environ.get("ADDR_SHIM_FILE")
_SHIM_HOST = os.environ.get("ADDR_SHIM_HOST", "echo-cutover")
_real_getaddrinfo = socket.getaddrinfo


def _read_directive() -> tuple[str, list[str]]:
    if not _SHIM_FILE:
        return ("PASS", [])
    try:
        with open(_SHIM_FILE, "r", encoding="utf-8") as fh:
            line = fh.readline().strip()
    except OSError:
        return ("FAIL", [])
    if not line:
        return ("FAIL", [])
    parts = line.split()
    return parts[0].upper(), parts[1:]


def _shim_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):  # noqa: A002
    if _SHIM_FILE and host == _SHIM_HOST:
        mode, args = _read_directive()
        if mode == "FAIL":
            raise socket.gaierror(-2, f"addr-shim: simulated DNS failure for {host}")
        if mode == "SLOW":
            delay = float(args[0]) if args else 2.0
            ip = args[1] if len(args) > 1 else "127.0.0.1"
            time.sleep(delay)
            return [
                (socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP, "", (ip, int(port)))
            ]
        if mode == "OK" and args:
            ip = args[0]
            return [
                (socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP, "", (ip, int(port)))
            ]
        # 未知指令/空参数：模拟解析失败，促使转发器走 last-good 分支。
        raise socket.gaierror(-2, f"addr-shim: bad directive for {host}: {mode} {args}")
    return _real_getaddrinfo(host, port, family, type, proto, flags)


socket.getaddrinfo = _shim_getaddrinfo
