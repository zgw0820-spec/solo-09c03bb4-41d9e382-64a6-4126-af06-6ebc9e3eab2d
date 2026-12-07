/* 原网页「回声端换 IPv4」同一轮探测恢复的 DOM 级验证。
 *
 * 前置：先启动本地换址栈（另开终端）：
 *   bash scripts/cutover_local.sh
 * 若上一轮已换址，先复位：
 *   bash scripts/cutover_reset.sh
 * 运行：
 *   node scripts/frontend_cutover_smoke.cjs
 *
 * 它用 jsdom 加载真实 app/static/index.html（fetch 指向真实后端），
 * 在页面表单填入长时序割接参数并点击真实的「开始割接演练」按钮；
 * 当明细表渲染出 #12（t≈5.5s）时，调用 scripts/cutover_swap.sh new
 * 执行换址（停旧回声 → 黑洞窗口 → DNS 桩切到 127.0.0.2 → 通知重解析）；
 * 然后等待同一轮演练完成，断言：
 *   - 状态 pill 变「已完成」、演练号全程不变；
 *   - 明细表中换址窗口先出现超时、随后同轮出现成功（恢复）；
 *   - 新增的「回声端地址自动刷新」面板两路都显示 current=127.0.0.2:9000、
 *     换址标记出现；
 *   - 结论仍按原规则 confirmed（旧末 #8 / 新首 #9）；
 *   - 页面无未捕获脚本错误。
 */
const fs = require("fs");
const path = require("path");
const { execFileSync } = require("child_process");

let JSDOM, VirtualConsole;
try {
  ({ JSDOM, VirtualConsole } = require("jsdom"));
} catch {
  ({ JSDOM, VirtualConsole } = require("/tmp/jsdom-test/node_modules/jsdom"));
}

const WEB = process.env.WEB_BASE || "http://127.0.0.1:8000";
const ROOT = path.resolve(__dirname, "..");
const html = fs.readFileSync(path.join(ROOT, "app", "static", "index.html"), "utf-8");
const vc = new VirtualConsole();
const jsErrors = [];
vc.on("jsdomError", (e) =>
  jsErrors.push("jsdomError: " + (e && e.stack ? e.stack : String(e))));

const dom = new JSDOM(html, {
  url: WEB + "/",
  runScripts: "dangerously",
  virtualConsole: vc,
  beforeParse(window) {
    window.fetch = (input, init) =>
      globalThis.fetch(new URL(String(input), WEB).toString(), init);
    window.addEventListener("error", (e) =>
      jsErrors.push("window.error: " + (e.error && e.error.stack || e.message)));
  },
});
const doc = dom.window.document;
const failures = [];
function check(name, cond, detail) {
  console.log(`  [${cond ? "PASS" : "FAIL"}] ${name}${detail ? " — " + detail : ""}`);
  if (!cond) failures.push(name + (detail ? ` :: ${detail}` : ""));
}
async function waitFor(pred, timeoutMs, label) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    let v;
    try { v = pred(); } catch { v = null; }
    if (v) return true;
    await new Promise((r) => setTimeout(r, 200));
  }
  throw new Error("等待超时: " + label);
}
const text = (id) => (doc.getElementById(id)?.textContent || "").trim();

function tableRows() {
  return Array.from(doc.querySelectorAll("#probeBody tr")).map((tr) => {
    const seqTxt = tr.querySelector("b")?.textContent || "";
    const seq = parseInt((seqTxt.match(/#(\d+)/) || [])[1], 10);
    const status = tr.querySelector(".status-tag")?.textContent.trim() || "";
    return { seq, status, row: tr };
  }).filter((r) => Number.isFinite(r.seq));
}

(async () => {
  try {
    await waitFor(() => text("healthText").includes("正常"), 8000, "health");
    check("页面健康徽标正常", text("healthText").includes("正常"), text("healthText"));
    // 地址面板首次渲染（栈已带 /resolution）
    await waitFor(() => text("resOldAddr").includes("127.0.0.1") || text("resNewAddr").includes("127.0.0.1"),
      8000, "resolution panel initial");
    check("换址前面板显示旧址 127.0.0.1",
      text("resOldAddr").includes("127.0.0.1") && text("resNewAddr").includes("127.0.0.1"),
      `${text("resOldAddr")} | ${text("resNewAddr")}`);

    // 填入换址演练参数（与 scripts/cutover_demo.py 一致）
    doc.getElementById("inSwitch").value = "4";
    doc.getElementById("inTotal").value = "20";
    doc.getElementById("inInterval").value = "500";
    doc.getElementById("inWait").value = "1000";
    doc.getElementById("inOldCap").value = "12";
    doc.getElementById("inNewCap").value = "24";
    doc.getElementById("inOldSlow").checked = false;
    doc.getElementById("inNewLoss").checked = false;

    console.log("\n[页面] 点击「▶ 开始割接演练」（同一轮 run 将贯穿换址）");
    doc.getElementById("btnStart").click();
    await waitFor(() => text("runId").startsWith("run-"), 8000, "run id");
    const runIdAtStart = text("runId");
    console.log(`[页面] 演练号 ${runIdAtStart}`);

    await waitFor(() => tableRows().some((r) => r.seq === 12), 20000, "#12 出现在明细表");
    console.log("[页面] #12 已发包并渲染，执行 scripts/cutover_swap.sh new …");
    const swapOut = execFileSync("bash", ["scripts/cutover_swap.sh", "new"], {
      cwd: ROOT, encoding: "utf8", timeout: 60000,
    });
    console.log(swapOut.split("\n").filter((l) => l.startsWith("[cutover-swap]")).join("\n"));

    console.log("\n[页面] 等待同一轮演练完成…");
    await waitFor(() => text("statePill").includes("已完成"), 55000, "run done after swap");
    await new Promise((r) => setTimeout(r, 800)); // 等最后一次渲染/面板轮询

    check("状态 pill=已完成", text("statePill").includes("已完成"), text("statePill"));
    check("演练号与开跑时一致（同一轮探测）", text("runId") === runIdAtStart,
      `${runIdAtStart} -> ${text("runId")}`);
    check("结论仍按原规则 confirmed（旧末 #8 / 新首 #9）",
      text("verdictBox").includes("已圈定割接断流窗口")
      && text("mOldSeq") === "#8" && text("mNewSeq") === "#9",
      `${text("verdictBox").slice(0, 60)} | ${text("mOldSeq")}/${text("mNewSeq")}`);

    const rows = tableRows();
    const timeouts = rows.filter((r) => r.status.includes("未成功"));
    const timeoutSeqs = timeouts.map((r) => r.seq);
    console.log(`[页面] 超时/未成功编号: ${JSON.stringify(timeoutSeqs)}`);
    check("换址窗口出现超时探测（#13–#18 内）",
      timeoutSeqs.some((s) => s >= 13 && s <= 18), JSON.stringify(timeoutSeqs));
    const maxFail = Math.max(...timeoutSeqs, 0);
    const recoverOk = rows.filter((r) => r.status === "成功" && r.seq > maxFail);
    check("超时之后同轮出现成功探测（页面可见恢复）", recoverOk.length >= 3,
      `maxFail=#${maxFail}, laterOk=${recoverOk.map((r) => "#" + r.seq).join(",")}`);
    check("明细表共 32 行（旧 8 + 新 24）", rows.length === 32, String(rows.length));
    check("统计新路 24 发送", text("stNew").startsWith("24 /"), text("stNew"));

    // 地址面板应已反映新址
    await waitFor(() => text("resOldAddr").includes("127.0.0.2")
      && text("resNewAddr").includes("127.0.0.2"), 8000, "panel shows new addr");
    check("地址面板·旧路转发器 current=127.0.0.2:9000",
      text("resOldAddr").includes("127.0.0.2:9000"), text("resOldAddr"));
    check("地址面板·新路转发器 current=127.0.0.2:9000",
      text("resNewAddr").includes("127.0.0.2:9000"), text("resNewAddr"));
    check("面板出现「已换址」标记",
      text("resOldFlag").includes("已换址") && text("resNewFlag").includes("已换址"),
      `${text("resOldFlag")} / ${text("resNewFlag")}`);
    check("面板元信息含刷新间隔 1s",
      text("resOldMeta").includes("1s") && text("resNewMeta").includes("1s"),
      `${text("resOldMeta")} || ${text("resNewMeta")}`);

    const svg = doc.querySelector("svg.timeline");
    check("SVG 时间线已渲染且含恢复后的成功圆点",
      !!svg && svg.querySelectorAll("circle").length >= 20,
      svg ? `circles=${svg.querySelectorAll("circle").length}` : "no svg");
    check("事件日志含 switch 与 send/timeout",
      doc.getElementById("eventLog").textContent.includes("到达切换时刻"));

    await new Promise((r) => setTimeout(r, 500));
    if (jsErrors.length) {
      console.log("\n页面 JS 错误：");
      jsErrors.forEach((e) => console.log("  " + e.split("\n").slice(0, 4).join("\n  ")));
    }
    check("无未捕获页面脚本错误", jsErrors.length === 0, `${jsErrors.length} 条`);

    // 留存页面关键文本作为实测证据
    const evidence = {
      runId: text("runId"),
      pill: text("statePill"),
      verdict: text("verdictBox").replace(/\s+/g, " ").trim(),
      markers: { old: text("mOldSeq"), new: text("mNewSeq"), gap: text("mGap") },
      timeoutSeqs,
      recoveryOkSeqs: recoverOk.map((r) => r.seq),
      resOld: text("resOldAddr") + " | " + text("resOldMeta").replace(/\s+/g, " ").trim(),
      resNew: text("resNewAddr") + " | " + text("resNewMeta").replace(/\s+/g, " ").trim(),
      jsErrors,
    };
    fs.writeFileSync("/tmp/cutover-demo/page-evidence.json",
      JSON.stringify(evidence, null, 2), "utf-8");
    console.log("\n[页面] 证据摘要:\n" + JSON.stringify(evidence, null, 2));
  } catch (e) {
    failures.push("harness 异常: " + (e.stack || e));
    console.error("HARNESS ERROR:", e);
  }

  console.log("\n" + "=".repeat(60));
  if (failures.length) {
    console.log(`页面换址冒烟失败 ${failures.length} 项：`);
    failures.forEach((f) => console.log("  - " + f));
    process.exit(1);
  }
  console.log("🎉 原网页同一轮探测换址恢复验证通过");
  process.exit(0);
})();
