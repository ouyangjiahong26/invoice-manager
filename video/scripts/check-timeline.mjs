#!/usr/bin/env node
// 校验时间线：画幅与帧率固定，镜头顺序与帧数必须和分镜镜头表逐镜一致。
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const parseArgs = (argv) => {
  const args = {};
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === '--root') {
      args.root = resolve(argv[i + 1]);
      i += 1;
    } else {
      throw new Error(`未知参数：${argv[i]}`);
    }
  }
  return args;
};

const { root: rootArg } = parseArgs(process.argv.slice(2));
const root = rootArg ?? resolve(dirname(fileURLToPath(import.meta.url)), '..');
const planPath = resolve(root, 'src/film/plan.json');
const storyboardPath = resolve(root, 'docs/storyboard.md');

const fail = (message) => {
  console.error(`时间线校验失败：${message}`);
  process.exit(1);
};

const cellsOf = (line) => line.split('|').slice(1, -1).map((cell) => cell.trim());

const storyboardShots = () => {
  let text;
  try {
    text = readFileSync(storyboardPath, 'utf8');
  } catch (error) {
    fail(`分镜读取失败：${storyboardPath}（${error.message}）`);
  }
  const heading = '## 镜头表';
  const start = text.indexOf(heading);
  if (start === -1) {
    fail('分镜缺少小节：## 镜头表');
  }
  const rest = text.slice(start + heading.length);
  const end = rest.search(/\n## /);
  const section = end === -1 ? rest : rest.slice(0, end);
  const shots = section
    .split('\n')
    .filter((line) => line.trim().startsWith('|'))
    .map(cellsOf)
    .filter((cells) => cells.length === 11 && !/^[-:\s]+$/.test(cells[0]))
    .filter((cells) => cells[0] !== '序号')
    .map((cells) => ({ id: cells[1], durationInFrames: Number(cells[4]) }));
  if (shots.length === 0) {
    fail('分镜镜头表为空');
  }
  return shots;
};

let plan;
try {
  plan = JSON.parse(readFileSync(planPath, 'utf8'));
} catch (error) {
  fail(`${planPath} 不是合法 JSON（${error.message}）`);
}

if (plan.fps !== 30) {
  fail(`fps 必须是 30，当前 ${plan.fps}`);
}
if (plan.width !== 1920 || plan.height !== 1080) {
  fail(`画幅必须是 1920×1080，当前 ${plan.width}×${plan.height}`);
}
if (!Array.isArray(plan.shots) || plan.shots.length === 0) {
  fail('shots 必须是非空数组');
}

const seen = new Set();
for (const [index, shot] of plan.shots.entries()) {
  if (typeof shot.id !== 'string' || !/^[a-z0-9][a-z0-9-]*$/.test(shot.id)) {
    fail(`第 ${index + 1} 个镜头的 id 只能是小写字母、数字与连字符，当前 ${JSON.stringify(shot.id)}`);
  }
  if (seen.has(shot.id)) {
    fail(`镜头 id 重复：${shot.id}`);
  }
  seen.add(shot.id);
  if (!Number.isInteger(shot.durationInFrames) || shot.durationInFrames <= 0) {
    fail(`镜头 ${shot.id} 的 durationInFrames 必须是正整数，当前 ${shot.durationInFrames}`);
  }
}

const story = storyboardShots();
if (plan.shots.length !== story.length) {
  fail(`时间线 ${plan.shots.length} 个镜头，分镜 ${story.length} 个镜头`);
}
for (const [index, shot] of plan.shots.entries()) {
  const expected = story[index];
  if (shot.id !== expected.id) {
    fail(`第 ${index + 1} 个镜头应为 ${expected.id}，时间线是 ${shot.id}`);
  }
  if (shot.durationInFrames !== expected.durationInFrames) {
    fail(`镜头 ${shot.id} 应为 ${expected.durationInFrames} 帧，时间线是 ${shot.durationInFrames} 帧`);
  }
}

const total = plan.shots.reduce((sum, shot) => sum + shot.durationInFrames, 0);
if (total !== 1800) {
  fail(`时间线合计 ${total} 帧，应为 1800 帧`);
}
console.log(
  `时间线校验通过：${plan.shots.length} 个镜头，${total} 帧，${(total / plan.fps).toFixed(2)} 秒，${plan.width}×${plan.height} @ ${plan.fps} fps，与分镜一致`,
);
