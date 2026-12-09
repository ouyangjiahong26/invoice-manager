#!/usr/bin/env node
// 采集宣传片素材：登录本地实例，按分镜的页面状态清单截图并写坐标表与清单。
// 批量页的识别响应由固定夹具提供，配对仍走真实服务端规则，只在末尾关闭智能体补配轮次。
import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, readdirSync, statSync, writeFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import puppeteer from 'puppeteer-core';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const repo = resolve(root, '..');

const args = {};
process.argv.slice(2).forEach((value, index, list) => {
  if (value.startsWith('--')) {
    args[value.slice(2)] = list[index + 1] && !list[index + 1].startsWith('--') ? list[index + 1] : true;
  }
});

const baseUrl = String(args['base-url'] || 'http://127.0.0.1:8000').replace(/\/$/, '');
const configPath = resolve(args.config || join(repo, 'media-dev/demo/capture-config.json'));
const outDir = resolve(args.out || join(root, 'public/captures'));
const fixturesDir = join(outDir, 'fixtures');
const config = JSON.parse(readFileSync(configPath, 'utf8'));
const username = String(args.username || config.users.admin.username);
const password = String(args.password || config.users.admin.password);

const findChrome = () => {
  if (args.chrome) return String(args.chrome);
  if (process.env.PUPPETEER_EXECUTABLE_PATH) return process.env.PUPPETEER_EXECUTABLE_PATH;
  const base = join(root, 'node_modules/.remotion/chrome-headless-shell');
  const walk = (dir, depth) => {
    if (depth > 4 || !existsSync(dir)) return null;
    for (const entry of readdirSync(dir)) {
      const full = join(dir, entry);
      if (entry === 'chrome-headless-shell' && statSync(full).isFile()) return full;
      if (statSync(full).isDirectory()) {
        const found = walk(full, depth + 1);
        if (found) return found;
      }
    }
    return null;
  };
  return walk(base, 0);
};

const chrome = findChrome();
if (!chrome) {
  console.error('找不到 chrome-headless-shell，请传 --chrome 或设置 PUPPETEER_EXECUTABLE_PATH');
  process.exit(1);
}

const fixtureFiles = readdirSync(fixturesDir).filter((name) => name.endsWith('.png')).sort();
const recognition = JSON.parse(readFileSync(join(fixturesDir, 'recognitions.json'), 'utf8'));
const fileIdNames = new Map();
if (fixtureFiles.length !== 12) {
  console.error(`夹具图片应为 12 张，实际 ${fixtureFiles.length}`);
  process.exit(1);
}

const layout = {};
const manifest = [];
let detectChain = Promise.resolve();
const fail = (message) => {
  console.error(`采集失败：${message}`);
  process.exit(1);
};

const sha256 = (path) => createHash('sha256').update(readFileSync(path)).digest('hex');

const record = (state, kind, element, path) => {
  manifest.push({
    page: state.page,
    state: state.id,
    kind,
    element: element || null,
    file: path.slice(outDir.length + 1),
    sha256: sha256(path),
    viewport: { width: 1600, height: 1000 },
    deviceScaleFactor: 2,
  });
};

const settle = async (page) => {
  // 分组校验按 400 ms 防抖发出，空闲窗口要大于防抖，截图与坐标才稳定
  await page.waitForNetworkIdle({ idleTime: 700, timeout: 20000 }).catch(() => {});
  await page.evaluate(() => {
    const style = document.createElement('style');
    style.textContent = [
      '*{transition:none !important; animation:none !important; caret-color:transparent !important;}',
      '.app-bar{position:static !important;}',
      '#batch-bar{position:static !important;}',
    ].join('\n');
    document.head.appendChild(style);
  });
};

const assertNoLeak = async (page) => {
  const payload = await page.evaluate(() => ({
    text: document.body.innerText,
    payers: Array.from(document.querySelectorAll('.cell-payer')).map((el) => el.textContent.trim()),
  }));
  const allowedNames = new Set(config.allowlist.names);
  for (const payer of payload.payers) {
    if (payer && !allowedNames.has(payer)) fail(`付款人不在白名单：${payer}`);
  }
  for (const match of payload.text.matchAll(/[\w.+-]+@[\w-]+\.[\w.]+/g)) {
    fail(`页面出现邮箱：${match[0]}`);
  }
  for (const match of payload.text.matchAll(/\b[a-z]{2,}[0-9]{3,}\b/g)) {
    if (!config.allowlist.accounts.includes(match[0])) fail(`页面出现白名单之外的账号：${match[0]}`);
  }
};

const capture = async (page, state) => {
  await page.mouse.move(2, 2);
  await assertNoLeak(page);
  const dir = join(outDir, state.id);
  mkdirSync(dir, { recursive: true });
  const full = join(dir, 'full.png');
  await page.screenshot({ path: full, fullPage: true });
  record(state, 'full', null, full);
  const boxes = await page.evaluate((selectors) => {
    const result = {};
    for (const [name, selector] of Object.entries(selectors)) {
      const el = document.querySelector(selector);
      if (!el) continue;
      const rect = el.getBoundingClientRect();
      result[name] = {
        x: Math.round(rect.left + window.scrollX),
        y: Math.round(rect.top + window.scrollY),
        w: Math.round(rect.width),
        h: Math.round(rect.height),
      };
    }
    return result;
  }, state.elements);
  const pageHeight = await page.evaluate(() => document.documentElement.scrollHeight);
  layout[state.id] = { page: state.page, pageH: pageHeight, elements: boxes };
  for (const [name, box] of Object.entries(boxes)) {
    if (box.w < 2 || box.h < 2) continue;
    const file = join(dir, `${name}.png`);
    await page.screenshot({
      path: file,
      clip: { x: box.x, y: box.y, width: box.w, height: box.h },
      captureBeyondViewport: true,
      omitBackground: true,
    });
    record(state, 'element', name, file);
  }
  for (const name of Object.keys(state.elements)) {
    if (!boxes[name]) fail(`${state.id} 缺少元素 ${name}（${state.elements[name]}）`);
  }
};

const browser = await puppeteer.launch({
  executablePath: chrome,
  headless: true,
  args: ['--no-sandbox', '--disable-dev-shm-usage', '--disable-lcd-text', '--force-color-profile=srgb', '--hide-scrollbars'],
});

try {
  const page = await browser.newPage();
  await page.setViewport({ width: 1600, height: 1000, deviceScaleFactor: 2 });
  await page.emulateMediaFeatures([
    { name: 'prefers-color-scheme', value: 'light' },
    { name: 'prefers-reduced-motion', value: 'reduce' },
  ]);

  await page.setRequestInterception(true);
  page.on('request', async (request) => {
    const url = request.url();
    try {
      if (url.includes('/items/batch/detect/')) {
        // 识别请求并发发出，响应顺序决定页面日志顺序；按到达顺序串行应答保证截图稳定
        const body = JSON.parse(request.postData() || '{}');
        const started = Date.now();
        while (!fileIdNames.has(body.file_id) && Date.now() - started < 8000) {
          await new Promise((resolveWait) => setTimeout(resolveWait, 25));
        }
        const name = fileIdNames.get(body.file_id);
        const result = recognition[name];
        detectChain = detectChain.then(async () => {
          await new Promise((resolveWait) => setTimeout(resolveWait, 20));
          if (result) {
            await request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify(result) });
          } else {
            await request.respond({
              status: 200,
              contentType: 'application/json',
              body: JSON.stringify({ error: `缺少识别夹具：${name || body.file_id}` }),
            });
          }
        });
        await detectChain;
        return;
      }
      if (url.includes('/items/batch/pair/')) {
        // 配对走真实服务端规则，只关掉智能体补配轮次，避免采集依赖模型轮次
        const response = await fetch(url, {
          method: request.method(),
          headers: request.headers(),
          body: request.postData(),
        });
        const data = await response.json();
        data.agent_more = false;
        await request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify(data) });
        return;
      }
      await request.continue();
    } catch (error) {
      console.error(`拦截失败 ${url}：${error.message}`);
      await request.continue().catch(() => {});
    }
  });

  page.on('response', async (response) => {
    if (!response.url().includes('/items/batch/stage/')) return;
    try {
      const data = await response.json();
      for (const file of data.files || []) fileIdNames.set(file.id, file.name);
    } catch {
      /* 非 JSON 响应交给页面自己报错 */
    }
  });

  await page.goto(`${baseUrl}/accounts/login/`, { waitUntil: 'networkidle0' });
  await page.type('input[name="username"]', username);
  await page.type('input[name="password"]', password);
  await Promise.all([
    page.waitForNavigation({ waitUntil: 'networkidle0' }),
    page.click('button[type="submit"], input[type="submit"]'),
  ]);
  const loggedIn = await page.evaluate(() => !document.querySelector('input[name="password"]'));
  if (!loggedIn) fail('登录失败，检查本地登录开关与演示账号');

  // 上次采集的暂存会话会让文件卡与看板数字漂移，先确认这次是干净的
  await page.goto(`${baseUrl}/items/batch/`, { waitUntil: 'networkidle0' });
  const stale = await page.$$eval('#file-cards .attach-card', (nodes) => nodes.length);
  if (stale > 0) {
    fail(`批量页有 ${stale} 个上次采集的暂存文件，请先运行 seed_demo_data --reset`);
  }

  const board = (query = '') => `${baseUrl}/${query}`;
  const unreported = config.batches.unreported.id;
  const archived = config.batches.archived.id;

  const boardStates = [
    {
      id: 'board-default',
      page: 'board',
      url: board(`?batch=${unreported}`),
      elements: {
        'stat-grid': '.stat-grid',
        'stat-strip': '.stat-strip',
        toolbar: '.board-toolbar',
        'table-head': '.board-table thead',
        'row-first': '#board-tbody tr:first-child',
        'batch-bar': '.board-card',
      },
    },
    {
      id: 'board-filtered',
      page: 'board',
      url: board(
        `?batch=${unreported}&q=${encodeURIComponent(config.filters.q)}&category=${encodeURIComponent(config.filters.category)}`,
      ),
      elements: {
        'stat-grid': '.stat-grid',
        toolbar: '.board-toolbar',
        'row-first': '#board-tbody tr:first-child',
        'search-input': '#search-form input',
      },
    },
  ];

  for (const state of boardStates) {
    await page.goto(state.url, { waitUntil: 'networkidle0' });
    await page.waitForSelector('#board-tbody tr[data-pk]');
    await settle(page);
    await capture(page, state);
  }

  // 侧边栏：点行标题打开，等面板内容加载完
  await page.goto(board(`?batch=${unreported}`), { waitUntil: 'networkidle0' });
  await page.click(`#board-tbody tr[data-pk="${config.items.panel}"] .attach-count`);
  await page.waitForFunction(
    () => {
      const panel = document.querySelector('#panel');
      return panel && !panel.hidden && panel.querySelector('.panel-head b');
    },
    { timeout: 15000 },
  );
  await settle(page);
  await capture(page, {
    id: 'panel-item',
    page: 'panel',
    elements: { panel: '#panel', 'panel-head': '#panel .panel-head', 'panel-body': '#panel .panel-section' },
  });

  // 审核弹窗：点状态徽标，填入批语但不提交
  await page.goto(board(`?batch=${unreported}`), { waitUntil: 'networkidle0' });
  await page.click(`#board-tbody tr[data-pk="${config.items.review}"] .cell-status`);
  await page.waitForSelector(`#board-tbody tr[data-pk="${config.items.review}"] select[data-field="status"]`);
  await page.select(`#board-tbody tr[data-pk="${config.items.review}"] select[data-field="status"]`, 'approved');
  await page.waitForFunction(() => {
    const modal = document.querySelector('#review-modal');
    return modal && !modal.hidden;
  });
  await page.type('#review-comment', '发票与实付一致，通过。');
  await settle(page);
  await capture(page, {
    id: 'board-review',
    page: 'board',
    elements: { modal: '#review-modal', 'review-context': '#review-context', 'review-comment': '#review-comment' },
  });
  await page.click('#review-cancel');

  // 已归档批次：结算与归档徽标
  await page.goto(board(`?batch=${archived}`), { waitUntil: 'networkidle0' });
  await page.waitForSelector('#board-tbody tr[data-pk]');
  await settle(page);
  await capture(page, {
    id: 'board-settlement',
    page: 'board',
    elements: {
      'stat-grid': '.stat-grid',
      'row-first': '#board-tbody tr:first-child',
      'settlement-cell': '#board-tbody tr:first-child .cell-settlement',
    },
  });

  // 批量页：真实上传 12 个夹具，识别由夹具响应驱动，配对走服务端规则
  await page.goto(`${baseUrl}/items/batch/`, { waitUntil: 'networkidle0' });
  // 管理员可访问多个组，页面不会自动选批次，显式选到演示组与未上报批次
  await page.select('#batch-group', String(config.groups[0].id));
  await page.waitForFunction(
    (batchId) => {
      const select = document.querySelector('#batch-target');
      return select && Array.from(select.options).some((option) => option.value === String(batchId));
    },
    {},
    config.batches.unreported.id,
  );
  await page.select('#batch-target', String(config.batches.unreported.id));
  const input = await page.$('#batch-upload');
  if (!input) fail('批量页没有上传入口');
  await input.uploadFile(...fixtureFiles.map((name) => join(fixturesDir, name)));
  await page.waitForFunction(
    (count) => {
      const cards = document.querySelectorAll('#file-cards .attach-card');
      if (cards.length !== count) return false;
      const kinds = Array.from(
        document.querySelectorAll('#file-cards .attach-card [data-role="kind"]'),
      ).map((node) => node.value);
      return kinds.length === count && !kinds.includes('unknown');
    },
    { timeout: 120000 },
    12,
  );
  await page.waitForFunction(
    () => {
      const entry = document.querySelector('#pair-entry');
      const button = document.querySelector('#pair-button');
      return entry && !entry.hidden && button && !button.disabled;
    },
    { timeout: 60000 },
  );
  const kinds = await page.$$eval('#file-cards .attach-card [data-role="kind"]', (nodes) =>
    nodes.map((node) => node.value),
  );
  if (kinds.length !== 12 || kinds.includes('unknown')) {
    fail(`文件卡片识别不完整：${kinds.join(',')}`);
  }
  await settle(page);
  await capture(page, {
    id: 'batch-staging',
    page: 'batch',
    elements: {
      'file-grid': '#file-cards',
      'file-card-first': '#file-cards .attach-card',
      steps: '#batch-steps',
      summary: '#batch-summary',
      'ai-log': '.ai-log-card',
    },
  });

  await page.click('#pair-button');
  await page.waitForFunction(
    () => {
      const result = document.querySelector('#pair-result');
      return result && !result.hidden && document.querySelectorAll('#group-list .group-card').length > 0;
    },
    { timeout: 60000 },
  );
  // 规则配对只给标题建议，类别由用户选择；采集时统一选到演示类别，补齐提交前置条件
  await page.evaluate((categoryName) => {
    document.querySelectorAll('#group-list .group-card').forEach((card) => {
      const selects = Array.from(card.querySelectorAll('select'));
      const select = selects.find((item) =>
        Array.from(item.options).some((option) => option.textContent.trim() === '请选择类别'),
      );
      if (!select) return;
      const option =
        Array.from(select.options).find((item) => item.textContent.trim() === categoryName) ||
        Array.from(select.options).find((item) => item.value);
      if (!option) return;
      select.value = option.value;
      select.dispatchEvent(new Event('change', { bubbles: true }));
    });
  }, config.filters.category);
  await settle(page);
  await capture(page, {
    id: 'batch-paired',
    page: 'batch',
    elements: {
      'group-list': '#group-list',
      'group-first': '#group-list .group-card',
      'ai-log': '.ai-log-card',
      steps: '#batch-steps',
    },
  });
  // 分组卡在列表里的纵向区间，镜头按它切组卡
  layout['batch-paired'].groups = await page.evaluate(() => {
    const list = document.querySelector('#group-list');
    const base = list.getBoundingClientRect();
    return Array.from(list.querySelectorAll('.group-card')).map((card) => {
      const rect = card.getBoundingClientRect();
      return {
        top: Math.round(rect.top - base.top),
        height: Math.round(rect.height),
      };
    });
  });

  // 缺支付侧的组不能提交（ADR-0048），提交确认镜头只保留可提交的组
  await page.evaluate(async () => {
    for (;;) {
      const card = Array.from(document.querySelectorAll('#group-list .group-card')).find((item) =>
        (item.querySelector('.group-head b')?.textContent || '').includes('缺支付侧'),
      );
      if (!card) break;
      const button = Array.from(card.querySelectorAll('button')).find(
        (item) => item.textContent.trim() === '移出',
      );
      if (!button) break;
      button.click();
      await new Promise((resolve) => setTimeout(resolve, 60));
    }
  });
  await page.waitForFunction(
    () => {
      const confirm = document.querySelector('#report-confirm');
      return confirm && !confirm.disabled;
    },
    { timeout: 60000 },
  );
  await page.evaluate(() => {
    const confirm = document.querySelector('#report-confirm');
    if (confirm && !confirm.checked) confirm.click();
  });
  await page.waitForFunction(
    () => {
      const button = document.querySelector('#submit-button');
      return button && !button.disabled;
    },
    { timeout: 60000 },
  );
  await page.evaluate(() => document.querySelector('#submit-button').click());
  await page.waitForFunction(() => {
    const modal = document.querySelector('#submit-modal');
    return modal && !modal.hidden;
  });
  await page.evaluate(() => document.querySelector('#submit-target-confirm').click());
  await page.evaluate(() => {
    const row = document.querySelector('#submit-unviewed-row');
    if (row && !row.hidden) document.querySelector('#submit-unviewed-confirm').click();
  });
  // 等 5 秒倒计时走完，截可点击的确认按钮，避免秒数随采集时机变化
  await page.waitForFunction(
    () => {
      const button = document.querySelector('#submit-confirm');
      return button && !button.disabled && !button.textContent.includes('秒');
    },
    { timeout: 15000 },
  );
  await settle(page);
  await capture(page, {
    id: 'batch-submit-confirm',
    page: 'batch',
    elements: {
      modal: '#submit-modal',
      dialog: '#submit-confirm-form',
      'confirm-list': '#submit-context',
      'target-row': '#submit-target-row',
      confirm: '#submit-confirm',
    },
  });

  writeFileSync(join(outDir, 'layout.json'), `${JSON.stringify(layout, null, 2)}\n`, 'utf8');
  const ordered = manifest.sort((a, b) => (a.state + a.element).localeCompare(b.state + b.element));
  writeFileSync(join(outDir, 'manifest.json'), `${JSON.stringify(ordered, null, 2)}\n`, 'utf8');
  console.log(`采集完成：${Object.keys(layout).length} 个状态，${ordered.length} 个文件，输出 ${outDir}`);
} finally {
  await browser.close();
}
