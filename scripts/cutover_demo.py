#!/usr/bin/env python3
"""换址演练端到端核验（驱动真实 web API + 真实转发器/回声进程）。

前置：先用 ``bash scripts/cutover_local.sh`` 启动本地换址栈
（旧回声 127.0.0.1、新回声 127.0.0.2、两个带地址刷新桩的转发器、web:8000）。

本脚本：
1. 以与网页完全相同的 ``POST /api/runs`` 发起一轮长时序演练（切换 4s、
   总时长 20s、间隔 500ms、等待 1000ms、旧 12 笔 / 新 24 笔，无故障注入）；
2. 轮询到 #12（t≈5.5s，切换后第 4 笔新路探测）已发出时，执行换址动作
   （默认 ``bash scripts/cutover_swap.sh new``：停旧回声 → 1.2s 旧址黑洞
   → DNS 桩切到 127.0.0.2 → 通知两路转发器立即重解析）；
3. 等同一轮 run 结束，核对：
   - 同一 run id 全程未变、state=done；
   - 换址窗口出现若干超时，且**之后**同轮出现成功探测（恢复）；
   - 两路转发器 resolution 快照 current=新址、change_count≥1、known 含旧址；
   - 转发分桶显示新址承接了后续探测、旧址计数停在换址前（无重发）；
   - 判定规则不变：verdict=confirmed，旧末 #8 / 新首 #9（原定 4s 切换排期）。
4. 输出恢复时间线与 JSON 报告，退出码反映断言结果。

用法：python3 scripts/cutover_demo.py [--web http://127.0.0.1:8000]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    return bool(ok)


def http_json(method: str, url: str, body: dict | None = None, timeout: float = 10):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"_raw": raw}


def wait_health(url: str, timeout_s: float = 30.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            status, _ = http_json("GET", url, timeout=3)
            if status == 200:
                return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--web", default=os.environ.get("WEB_BASE", "http://127.0.0.1:8000"))
    ap.add_argument("--swap-cmd", default="bash scripts/cutover_swap.sh new")
    ap.add_argument("--trigger-seq", type=int, default=12)
    ap.add_argument("--report", default="/tmp/cutover-demo/report.json")
    ap.add_argument("--no-swap", action="store_true", help="只跑演练不触发换址（基线对照）")
    args = ap.parse_args()

    print(f"== 换址演练端到端核验（web={args.web}） ==")
    if not wait_health(f"{args.web}/api/health"):
        print("!! web 不可达；请先运行 bash scripts/cutover_local.sh")
        return 2

    # 转发器计数是进程生命周期累计值，记录本轮基线，最后按增量核对。
    baseline_fwd: dict[str, int] = {}
    for path, port in (("old", 8081), ("new", 8082)):
        try:
            _, st = http_json("GET", f"http://127.0.0.1:{port}/stats", timeout=5)
            baseline_fwd[path] = (st.get("stats") or {}).get("forwarded", 0)
        except Exception:  # noqa: BLE001
            baseline_fwd[path] = 0
    print(f"[demo] 转发器 forwarded 基线: {baseline_fwd}")

    payload = {
        "switch_after_s": 4.0,
        "total_s": 20.0,
        "old_cap": 12,
        "new_cap": 24,
        "wait_ms": 1000,
        "interval_ms": 500,
        "old_slow": {"enabled": False, "slow_delay_ms": 950, "slow_tail_count": 3},
        "new_loss": {"enabled": False, "loss_burst_count": 3},
    }
    status, data = http_json("POST", f"{args.web}/api/runs", payload)
    if status != 201:
        print(f"!! 启动演练失败 HTTP {status}: {data}")
        return 2
    run_id = data["id"]
    print(f"[demo] 演练已启动 run={run_id}；等待 #{args.trigger_seq} 发出后执行换址")

    swap_done = False
    swap_wall = None
    trigger_rel_ms = None
    deadline = time.time() + 30
    run: dict = {}
    while time.time() < deadline:
        _, run = http_json("GET", f"{args.web}/api/runs/{run_id}")
        recs = {r["seq"]: r for r in run.get("records", [])}
        if args.trigger_seq in recs and not swap_done:
            trigger_rel_ms = recs[args.trigger_seq]["send_rel_ms"]
            print(f"[demo] #{args.trigger_seq} 已于 t={trigger_rel_ms}ms 发出，执行换址动作…")
            if args.no_swap:
                swap_done = True
            else:
                t0 = time.time()
                proc = subprocess.run(
                    args.swap_cmd, shell=True, cwd=ROOT,
                    capture_output=True, text=True, timeout=60,
                )
                swap_wall = time.strftime("%H:%M:%S")
                print(f"[demo] 换址命令结束 rc={proc.returncode}，耗时 {time.time()-t0:.1f}s")
                if proc.returncode != 0:
                    print(proc.stdout[-2000:])
                    print(proc.stderr[-2000:])
                swap_done = True
                # 保存换址脚本输出备查
                os.makedirs(os.path.dirname(args.report), exist_ok=True)
                with open(os.path.join(os.path.dirname(args.report), "swap-output.txt"),
                          "w", encoding="utf-8") as fh:
                    fh.write(proc.stdout)
                    fh.write("\n[stderr]\n" + proc.stderr)
        if run.get("state") in ("done", "canceled", "error"):
            break
        time.sleep(0.1)

    # 等终态（换址后演练还有十几秒槽位 + 收敛）
    deadline = time.time() + 45
    while time.time() < deadline and run.get("state") not in ("done", "canceled", "error"):
        _, run = http_json("GET", f"{args.web}/api/runs/{run_id}")
        time.sleep(0.25)

    print(f"\n[demo] 终态 state={run.get('state')} elapsed={run.get('elapsed_ms')}ms")
    if run.get("error"):
        print("[demo] run error:", run["error"], run.get("error_traceback", "")[-1500:])

    records = run.get("records", [])
    a = run.get("analysis", {})

    print("\n[demo] 恢复时间线（#9 起为新路；★=换址窗口附近）")
    for r in records:
        if r["seq"] < 8:
            continue
        mark = "★" if 12 <= r["seq"] <= 18 else " "
        extra = f"RTT={r['rtt_ms']}ms" if r["status"] == "ok" else (
            f"late={r.get('late_rtt_ms')}ms" if r.get("late_rtt_ms") else r.get("fail_reason"))
        print(f"  {mark} #{r['seq']:>2} {r['path']:<3} t={r['send_rel_ms']:>6}ms "
              f"{r['status']:<8} {extra}")

    # ---- 断言：同一轮恢复 -------------------------------------------------
    print("\n[demo] 断言")
    check("演练正常完成 state=done", run.get("state") == "done", str(run.get("state")))
    check("run id 全程唯一（页面轮询的同一轮）", run.get("id") == run_id)
    check("排期参数未被改动（切换 4s/总时长 20s/间隔 500ms）",
          run.get("params", {}).get("switch_after_s") == 4.0
          and run["params"].get("total_s") == 20.0
          and run["params"].get("interval_ms") == 500)

    outage_timeouts = [r for r in records
                       if r["status"] == "timeout" and 13 <= r["seq"] <= 18]
    check("换址黑洞窗口出现超时探测（#13–#18 内至少 1 笔）",
          len(outage_timeouts) >= 1,
          "timeout seqs=" + ",".join(str(r["seq"]) for r in outage_timeouts))

    later_ok = [r for r in records if r["status"] == "ok"
                and outage_timeouts and r["seq"] > max(x["seq"] for x in outage_timeouts)]
    check("同轮在超时之后仍有成功探测（恢复，且不重发旧包）",
          len(later_ok) >= 3,
          "later ok seqs=" + ",".join(str(r["seq"]) for r in later_ok))

    new_stats = a.get("stats", {}).get("new", {})
    check("新路统计：24 笔发送且 ≥20 笔时限内成功",
          new_stats.get("sent") == 24 and new_stats.get("ok", 0) >= 20,
          str(new_stats))

    check("断流判定规则照旧：verdict=confirmed 且旧末 #8 / 新首 #9",
          a.get("verdict") == "confirmed"
          and (a.get("old_last_ok") or {}).get("seq") == 8
          and (a.get("new_first_ok") or {}).get("seq") == 9
          and a.get("gap_ms") == 500,
          f"verdict={a.get('verdict')} old={a.get('old_last_ok')} new={a.get('new_first_ok')} gap={a.get('gap_ms')}")

    # ---- 转发器解析状态（经 web 代理，顺带验证页面面板数据源） -------------
    status, fs = http_json("GET", f"{args.web}/api/forwarder_status")
    check("GET /api/forwarder_status 200", status == 200)
    res_states = {}
    for key in ("old", "new"):
        payload = fs.get(key, {})
        res = payload.get("resolution") or {}
        res_states[key] = res
        check(f"{key} 转发器控制面可达", payload.get("ok") is True, payload.get("error", ""))
        check(f"{key} 当前地址已切到新址 127.0.0.2:9000",
              res.get("current") == "127.0.0.2:9000", str(res.get("current")))
        check(f"{key} change_count≥1 且 known 含旧址 127.0.0.1:9000",
              (res.get("change_count") or 0) >= 1
              and "127.0.0.1:9000" in (res.get("known_addrs") or []),
              f"changes={res.get('change_count')} known={res.get('known_addrs')}")

    # 换址窗口落在哪条路径，哪路转发器的分桶就应同时有旧址/新址；
    # 另一条路径的槽位可能全部在换址前结束（本排期旧路 #1–#8 止于 3.5s）。
    swap_path = outage_timeouts[0]["path"] if outage_timeouts else "new"
    swap_port = 8081 if swap_path == "old" else 8082
    swap_key = swap_path
    buckets = (res_states.get(swap_key) or {}).get("forwarded_by_addr") or {}
    check(f"换址所在的{('旧路' if swap_path == 'old' else '新路')}转发器"
          f"({swap_port}) 分桶同时记录旧址/新址去向",
          any(k.startswith("127.0.0.1:") for k in buckets)
          and any(k.startswith("127.0.0.2:") for k in buckets),
          str(buckets))

    # 每笔探测由引擎只发给对应路径的转发器一次；无故障注入时转发器
    # forwarded 增量必须与引擎该路发送数完全相等（证明无重发/无漏发）。
    for path, port in (("old", 8081), ("new", 8082)):
        status, st = http_json("GET", f"http://127.0.0.1:{port}/stats", timeout=5)
        fwd_total = (st.get("stats") or {}).get("forwarded")
        fwd_delta = (fwd_total or 0) - baseline_fwd.get(path, 0)
        engine_sent = a.get("stats", {}).get(path, {}).get("sent")
        check(f"fwd-{path} 本轮 forwarded 增量={fwd_delta} 与引擎{path}路发送数 "
              f"{engine_sent} 一致（每笔恰好转发一次）",
              status == 200 and fwd_delta == engine_sent,
              f"http={status} total={fwd_total} baseline={baseline_fwd.get(path)}")

    # 直接连控制端口再核一次解析状态（与网页面板同源数据）
    for port, name in ((8081, "old"), (8082, "new")):
        try:
            status, direct = http_json("GET", f"http://127.0.0.1:{port}/resolution", timeout=5)
            check(f"直连 fwd-{name} :{port}/resolution 200", status == 200
                  and direct.get("resolution", {}).get("current") == "127.0.0.2:9000")
        except Exception as exc:  # noqa: BLE001
            check(f"直连 fwd-{name} :{port}/resolution", False, repr(exc))

    report = {
        "web": args.web,
        "run_id": run_id,
        "swap_wall": swap_wall,
        "trigger_seq": args.trigger_seq,
        "trigger_send_rel_ms": trigger_rel_ms,
        "state": run.get("state"),
        "verdict": a.get("verdict"),
        "old_last_ok": a.get("old_last_ok"),
        "new_first_ok": a.get("new_first_ok"),
        "gap_ms": a.get("gap_ms"),
        "outage_timeout_seqs": [r["seq"] for r in outage_timeouts],
        "recovery_ok_seqs": [r["seq"] for r in later_ok],
        "records": records,
        "resolution": res_states,
        "checks": [{"name": n, "ok": ok, "detail": d} for n, ok, d in RESULTS],
    }
    os.makedirs(os.path.dirname(args.report), exist_ok=True)
    with open(args.report, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    print(f"\n[demo] 报告已写入 {args.report}")

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    failed = sum(1 for _, ok, _ in RESULTS if not ok)
    print("=" * 64)
    print(f"换址核验结果：{passed} 通过 / {failed} 失败，共 {len(RESULTS)} 项")
    if failed:
        for n, ok, d in RESULTS:
            if not ok:
                print(f"  - {n} :: {d}")
        return 1
    print("🎉 同一轮探测在换址后恢复，地址更新修复端到端核验通过")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        print(f"!! cutover_demo 异常: {type(exc).__name__}: {exc}")
        sys.exit(2)
