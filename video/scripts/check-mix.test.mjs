import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { cpSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const projectRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const checker = join(projectRoot, 'scripts/check-mix.mjs');

const makeFixture = () => {
  const root = mkdtempSync(join(tmpdir(), 'check-mix-'));
  mkdirSync(join(root, 'audio'), { recursive: true });
  mkdirSync(join(root, 'src/film'), { recursive: true });
  mkdirSync(join(root, 'public/audio/bgm'), { recursive: true });
  writeFileSync(join(root, 'public/audio/bgm/cat-walk.mp3'), Buffer.alloc(0));
  cpSync(join(projectRoot, 'audio/mix.json'), join(root, 'audio/mix.json'));
  cpSync(join(projectRoot, 'audio/manifest.json'), join(root, 'audio/manifest.json'));
  cpSync(join(projectRoot, 'src/film/plan.json'), join(root, 'src/film/plan.json'));
  return root;
};

const run = (root) =>
  spawnSync(process.execPath, [checker, '--root', root, '--plan-only'], { encoding: 'utf8' });

const readMix = (root) => JSON.parse(readFileSync(join(root, 'audio/mix.json'), 'utf8'));
const writeMix = (root, mix) =>
  writeFileSync(join(root, 'audio/mix.json'), JSON.stringify(mix, null, 2));

const withFixture = (t, mutate) => {
  const root = makeFixture();
  t.after(() => rmSync(root, { recursive: true, force: true }));
  mutate?.(root);
  return run(root);
};

test('混音计划完整时通过', (t) => {
  const result = withFixture(t);
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /混音计划校验通过：\d+ 个音效，\d+ 段 BGM/);
});

test('BGM 段落音量超出范围时失败', (t) => {
  const result = withFixture(t, (root) => {
    const mix = readMix(root);
    mix.bgm.segments[0].volume = 0;
    writeMix(root, mix);
  });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /BGM 段落 open-mask 的音量必须在 0 与 1 之间/);
});

test('BGM 段落与分镜镜头不一致时失败', (t) => {
  const result = withFixture(t, (root) => {
    const mix = readMix(root);
    mix.bgm.segments[1].shot_id = 'open-mask';
    writeMix(root, mix);
  });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /BGM 第 2 段的镜头应为 board-tour/);
});

test('音效缺少峰值偏移时失败', (t) => {
  const result = withFixture(t, (root) => {
    const mix = readMix(root);
    delete mix.sfx.peak_offsets_frames['open-mask-riser'];
    writeMix(root, mix);
  });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /音效 open-mask-riser 缺少合法的峰值偏移/);
});

test('母带增益超出范围时失败', (t) => {
  const result = withFixture(t, (root) => {
    const mix = readMix(root);
    mix.master_gain_db = 0;
    writeMix(root, mix);
  });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /master_gain_db 必须在 0 到 18 之间/);
});

test('编码延迟不是 0 到 3 的整数时失败', (t) => {
  const result = withFixture(t, (root) => {
    const mix = readMix(root);
    mix.sfx.pipeline_delay_frames = 5;
    writeMix(root, mix);
  });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /pipeline_delay_frames 必须是 0 到 3 的整数/);
});
