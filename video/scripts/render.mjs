#!/usr/bin/env node
// 按镜头分段渲染 PNG 序列，再与 WAV 音轨编码成片。
// 分段是为了让每个镜头从干净的浏览器上下文开始，避免连续渲染时合成层状态漂移导致帧哈希不稳定。
import { spawnSync } from 'node:child_process';
import { existsSync, mkdirSync, readFileSync, readdirSync, renameSync, rmSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const projectRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const remotionBin = join(projectRoot, 'node_modules/@remotion/cli/remotion-cli.js');
const mix = JSON.parse(readFileSync(join(projectRoot, 'audio/mix.json'), 'utf8'));
const plan = JSON.parse(readFileSync(join(projectRoot, 'src/film/plan.json'), 'utf8'));
const chunksDir = join(projectRoot, 'out/chunks');
const framesDir = join(projectRoot, 'out/frames');
const audioPath = join(projectRoot, 'out/promo.wav');
const final = join(projectRoot, 'out/promo.mp4');

const run = (command, args, label) => {
  const result = spawnSync(command, args, { cwd: projectRoot, stdio: 'inherit' });
  if (result.error) {
    console.error(`${label}失败：${result.error.message}`);
    process.exit(1);
  }
  if (result.status !== 0) {
    console.error(`${label}失败，退出码 ${result.status}`);
    process.exit(result.status ?? 1);
  }
};

const gain = Number(mix.master_gain_db);
if (!Number.isFinite(gain) || gain <= 0 || gain > 18) {
  console.error(`master_gain_db 必须是 0 到 18 之间的数值，当前 ${mix.master_gain_db}`);
  process.exit(1);
}

rmSync(chunksDir, { recursive: true, force: true });
rmSync(framesDir, { recursive: true, force: true });
mkdirSync(framesDir, { recursive: true });

let startFrame = 0;
for (const shot of plan.shots) {
  const endFrame = startFrame + shot.durationInFrames - 1;
  const shotDir = join(chunksDir, shot.id);
  mkdirSync(shotDir, { recursive: true });
  run(
    process.execPath,
    [
      remotionBin,
      'render',
      'src/index.ts',
      'Promo',
      shotDir,
      '--sequence',
      '--image-format=png',
      '--frames',
      `${startFrame}-${endFrame}`,
      '--concurrency',
      '1',
    ],
    `渲染 ${shot.id}`,
  );
  for (const file of readdirSync(shotDir)) {
    const match = file.match(/^element-(\d+)\.png$/);
    if (!match) {
      console.error(`渲染 ${shot.id} 产出无法识别的文件：${file}`);
      process.exit(1);
    }
    const frame = String(Number(match[1])).padStart(4, '0');
    const target = join(framesDir, `element-${frame}.png`);
    if (existsSync(target)) {
      console.error(`渲染 ${shot.id} 产出重复帧：${frame}`);
      process.exit(1);
    }
    renameSync(join(shotDir, file), target);
  }
  startFrame = endFrame + 1;
}

const expectedFrames = plan.shots.reduce((sum, shot) => sum + shot.durationInFrames, 0);
const presentFrames = readdirSync(framesDir).filter((file) => /^element-\d{4}\.png$/.test(file));
if (presentFrames.length !== expectedFrames) {
  console.error(`帧数不完整：应为 ${expectedFrames}，实际 ${presentFrames.length}`);
  process.exit(1);
}
for (let index = 0; index < expectedFrames; index += 1) {
  const file = `element-${String(index).padStart(4, '0')}.png`;
  if (!existsSync(join(framesDir, file))) {
    console.error(`缺少帧：${file}`);
    process.exit(1);
  }
}

run(
  process.execPath,
  [
    remotionBin,
    'render',
    'src/index.ts',
    'Promo',
    audioPath,
    '--codec=wav',
    '--audio-codec=pcm-16',
    '--concurrency',
    '1',
  ],
  '渲染音轨',
);

// AAC 编码会在限制器后产生约 1 dB 过冲，上限留到 -3 dB 保证成片真峰值不高于 -1 dBTP。
run(
  'ffmpeg',
  [
    '-y',
    '-framerate',
    '30',
    '-start_number',
    '0',
    '-i',
    join(framesDir, 'element-%04d.png'),
    '-i',
    audioPath,
    '-c:v',
    'libx264',
    '-preset',
    'medium',
    '-crf',
    '18',
    '-pix_fmt',
    'yuv420p',
    '-threads',
    '1',
    '-af',
    `volume=${gain}dB,alimiter=limit=-3dB:level=false`,
    '-ar',
    '48000',
    '-ac',
    '2',
    '-c:a',
    'aac',
    '-b:a',
    '192k',
    '-movflags',
    '+faststart',
    '-shortest',
    final,
  ],
  '编码',
);

rmSync(chunksDir, { recursive: true, force: true });
rmSync(framesDir, { recursive: true, force: true });
rmSync(audioPath, { force: true });
console.log(`成片：${final}`);
