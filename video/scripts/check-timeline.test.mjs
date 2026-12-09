import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { cpSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

const projectRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const checker = join(projectRoot, 'scripts/check-timeline.mjs');

const makeFixture = () => {
  const root = mkdtempSync(join(tmpdir(), 'check-timeline-'));
  mkdirSync(join(root, 'src/film'), { recursive: true });
  mkdirSync(join(root, 'docs'), { recursive: true });
  cpSync(join(projectRoot, 'src/film/plan.json'), join(root, 'src/film/plan.json'));
  cpSync(join(projectRoot, 'docs/storyboard.md'), join(root, 'docs/storyboard.md'));
  return root;
};

const run = (root) => spawnSync(process.execPath, [checker, '--root', root], { encoding: 'utf8' });

const withFixture = (t, mutate) => {
  const root = makeFixture();
  t.after(() => rmSync(root, { recursive: true, force: true }));
  mutate?.(root);
  return run(root);
};

const readPlan = (root) => JSON.parse(readFileSync(join(root, 'src/film/plan.json'), 'utf8'));
const writePlan = (root, plan) =>
  writeFileSync(join(root, 'src/film/plan.json'), JSON.stringify(plan, null, 2));
const readStoryboard = (root) => readFileSync(join(root, 'docs/storyboard.md'), 'utf8');
const writeStoryboard = (root, text) => writeFileSync(join(root, 'docs/storyboard.md'), text);

test('时间线与分镜一致、合计 1800 帧时通过', (t) => {
  const result = withFixture(t);
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /15 个镜头，1800 帧，60\.00 秒/);
  assert.match(result.stdout, /与分镜一致/);
});

test('镜头帧数与分镜不符时失败', (t) => {
  const result = withFixture(t, (root) => {
    const plan = readPlan(root);
    plan.shots[3].durationInFrames = 121;
    writePlan(root, plan);
  });
  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /镜头 recognize 应为 120 帧，时间线是 121 帧/);
});

test('镜头顺序与分镜不符时失败', (t) => {
  const result = withFixture(t, (root) => {
    const plan = readPlan(root);
    const first = plan.shots[0].id;
    plan.shots[0].id = plan.shots[1].id;
    plan.shots[1].id = first;
    writePlan(root, plan);
  });
  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /第 1 个镜头应为 open-mask，时间线是 board-tour/);
});

test('分镜缺少镜头表小节时失败', (t) => {
  const result = withFixture(t, (root) => {
    writeStoryboard(root, readStoryboard(root).replace('## 镜头表', '## 分镜表'));
  });
  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /分镜缺少小节/);
});

test('时间线与分镜都少一帧时按合计拒绝', (t) => {
  const result = withFixture(t, (root) => {
    const plan = readPlan(root);
    plan.shots[plan.shots.length - 1].durationInFrames = 129;
    writePlan(root, plan);
    writeStoryboard(
      root,
      readStoryboard(root).replace(/^\| 15 \| outro \| 1670 \| 1799 \| 130 \|/m, '| 15 | outro | 1670 | 1798 | 129 |'),
    );
  });
  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /时间线合计 1799 帧，应为 1800 帧/);
});
