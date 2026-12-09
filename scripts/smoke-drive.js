// 按场景驱动本地冒烟实例，收集可复查的证据。
//
// 用法：
//   node scripts/smoke-drive.js                      # 跑全部场景
//   node scripts/smoke-drive.js --only <场景名>      # 只跑一个场景
//   SMOKE_URL=http://127.0.0.1:8740 node scripts/smoke-drive.js
//
// 依赖 playwright-core 与一个可用的 Chromium。脚本只读页面与提交表单，不改代码、不合并。
// 证据写到 SMOKE_EVIDENCE（默认 /tmp/invoice-smoke/evidence），含截图与 result.json。

const { chromium } = require("playwright-core");
const fs = require("fs");
const path = require("path");
const { execSync } = require("child_process");

const BASE = process.env.SMOKE_URL || "http://127.0.0.1:8740";
const EVIDENCE = process.env.SMOKE_EVIDENCE || "/tmp/invoice-smoke/evidence";
// playwright-core 不下载浏览器。默认取本机缓存里的 Chromium，路径随 revision 变，
// 取不到时用 SMOKE_CHROME 指定任意可用的 Chromium 或 Chrome。
const CHROME =
  process.env.SMOKE_CHROME ||
  `${process.env.HOME}/.cache/ms-playwright/chromium-1255/chrome-linux64/chrome`;
const PASSWORD = "demo-pass-2026";
// 参数严格解析：未知参数与缺值的 --only 都按参数错误处理，不静默跑全部场景
const ONLY = (() => {
  const args = process.argv.slice(2);
  if (!args.length) return "";
  if (args.length === 2 && args[0] === "--only" && args[1]) return args[1];
  console.error("参数错误。用法：node scripts/smoke-drive.js [--only <场景名>]");
  process.exit(2);
})();

// head SHA 默认取当前工作树的 HEAD，验证评论要凭它核对是否与 PR 的 head 一致
function resolveHeadSha() {
  if (process.env.SMOKE_HEAD_SHA) return process.env.SMOKE_HEAD_SHA;
  try {
    return execSync("git rev-parse HEAD", { encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] }).trim();
  } catch (error) {
    return "";
  }
}

// 场景：名称、账号、入口、操作步骤、期望的可观察结果。
// 期望只取验收标准或产品现有行为，不取本次实现的猜测。
const SCENARIOS = [
  {
    name: "board-loads",
    account: "demo_student",
    url: "/",
    expect: async (page) => {
      const rows = await page.locator("table.board-table tbody tr").count();
      const title = await page.title();
      return {
        pass: rows > 0 && title.includes("报销"),
        detail: { title, rows },
      };
    },
  },
  {
    name: "board-narrow",
    account: "demo_student",
    url: "/",
    viewport: { width: 390, height: 844 },
    expect: async (page) => {
      // 窄屏下看板不出现横向滚动条
      const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth > window.innerWidth + 1
      );
      return { pass: !overflow, detail: { horizontalOverflow: overflow } };
    },
  },
  {
    name: "item-panel-opens",
    account: "demo_student",
    url: "/",
    expect: async (page) => {
      // 点明细单元格（.cell-title）而不是整行中心：行中间可能是可编辑单元格，点了不会打开侧边栏
      await page.locator("table.board-table tbody tr td.cell-title").first().click();
      await page.waitForSelector("#panel:not([hidden])", { timeout: 10000 });
      const state = await page.evaluate(() => {
        const panel = document.getElementById("panel");
        return {
          visible: !!panel && !panel.hidden,
          hasContent: !!panel && panel.textContent.trim().length > 0,
        };
      });
      return { pass: state.visible && state.hasContent, detail: state };
    },
  },
  {
    name: "batch-page-no-vision",
    account: "demo_admin",
    url: "/items/batch/",
    expect: async (page) => {
      // 未配置识别服务时页面给出单条提交入口，且没有上传控件
      const state = await page.evaluate(() => ({
        upload: !!document.getElementById("batch-upload"),
        fallback: !!document.getElementById("single-submit-wrap"),
        fallbackVisible:
          !!document.getElementById("single-submit-wrap") &&
          !document.getElementById("single-submit-wrap").hidden,
      }));
      return {
        pass: !state.upload && state.fallbackVisible,
        detail: state,
      };
    },
  },
  {
    name: "batch-page-narrow-no-vision",
    account: "demo_admin",
    url: "/items/batch/",
    viewport: { width: 390, height: 844 },
    expect: async (page) => {
      const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth > window.innerWidth + 1
      );
      return { pass: !overflow, detail: { horizontalOverflow: overflow } };
    },
  },
  {
    name: "export-entry-for-creator",
    account: "demo_admin",
    url: "/",
    expect: async (page) => {
      // 管理员能看到导出入口
      const links = await page.locator('a[href*="/export"]').count();
      return { pass: links > 0, detail: { exportLinks: links } };
    },
  },
];

async function login(page, username) {
  await page.goto(`${BASE}/accounts/login/`, { waitUntil: "domcontentloaded" });
  await page.fill('input[name="username"]', username);
  await page.fill('input[name="password"]', PASSWORD);
  await page.locator('form button[type="submit"]').click();
  await page.waitForLoadState("domcontentloaded");
  if (page.url().includes("/accounts/login/")) {
    throw new Error(`登录失败：${username}`);
  }
}

async function runScenario(browser, scenario) {
  const context = await browser.newContext({
    viewport: scenario.viewport || { width: 1280, height: 1000 },
    hasTouch: !!scenario.viewport && scenario.viewport.width < 720,
    isMobile: !!scenario.viewport && scenario.viewport.width < 720,
  });
  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  page.on("console", (m) => {
    if (m.type() === "error" && !/404|favicon/.test(m.text())) errors.push(m.text());
  });
  const result = { name: scenario.name, account: scenario.account, url: scenario.url };
  try {
    await login(page, scenario.account);
    await page.goto(`${BASE}${scenario.url}`, { waitUntil: "domcontentloaded" });
    const outcome = await scenario.expect(page);
    result.pass = outcome.pass && errors.length === 0;
    result.detail = outcome.detail;
    result.pageErrors = errors;
    result.finalUrl = page.url();
  } catch (error) {
    result.pass = false;
    result.error = String(error && error.message ? error.message : error);
    result.pageErrors = errors;
  } finally {
    // 失败时也要留截图：登录失败与断言超时正是最需要看现场的情况
    try {
      await page.screenshot({
        path: path.join(EVIDENCE, `${scenario.name}.png`),
        fullPage: false,
      });
      result.screenshot = `${scenario.name}.png`;
    } catch (shotError) {
      result.screenshot = "";
      result.screenshotError = String(
        shotError && shotError.message ? shotError.message : shotError
      );
    }
    await context.close();
  }
  return result;
}

(async () => {
  fs.mkdirSync(EVIDENCE, { recursive: true });
  if (!fs.existsSync(CHROME)) {
    console.error(`找不到浏览器：${CHROME}`);
    console.error("playwright-core 不下载浏览器。用 SMOKE_CHROME 指向任意可用的 Chromium 或 Chrome：");
    console.error("  npx playwright install chromium   # 装到本机缓存后重跑");
    console.error("  SMOKE_CHROME=/usr/bin/chromium node scripts/smoke-drive.js");
    process.exit(2);
  }
  let browser;
  try {
    browser = await chromium.launch({
      executablePath: CHROME,
      args: ["--no-sandbox"],
    });
  } catch (error) {
    // 文件存在但起不来（缺动态库、版本不匹配）也是浏览器问题，按参数错误退出
    console.error(`浏览器启动失败：${CHROME}`);
    console.error(String(error && error.message ? error.message : error));
    console.error("用 SMOKE_CHROME 指向一个可用的 Chromium 或 Chrome。");
    process.exit(2);
  }
  const version = browser.version();
  const list = ONLY ? SCENARIOS.filter((s) => s.name === ONLY) : SCENARIOS;
  if (!list.length) {
    console.error(`没有名为 ${ONLY} 的场景`);
    process.exit(2);
  }
  const results = [];
  for (const scenario of list) {
    const result = await runScenario(browser, scenario);
    results.push(result);
    console.log(`${result.pass ? "通过" : "失败"}  ${result.name}`);
    if (!result.pass) console.log("      ", JSON.stringify(result.detail || result.error));
  }
  await browser.close();
  const summary = {
    base: BASE,
    browser: version,
    headSha: resolveHeadSha(),
    scenarios: results.length,
    passed: results.filter((r) => r.pass).length,
    failed: results.filter((r) => !r.pass).map((r) => r.name),
    results,
  };
  fs.writeFileSync(path.join(EVIDENCE, "result.json"), JSON.stringify(summary, null, 2));
  console.log(`\n${summary.passed}/${summary.scenarios} 通过，证据在 ${EVIDENCE}`);
  process.exit(summary.failed.length ? 1 : 0);
})();
