#!/usr/bin/env node
import { createHash } from 'node:crypto';
import { existsSync, readFileSync, readdirSync, statSync } from 'node:fs';
import { dirname, extname, join, relative, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

const projectRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const AUDIO_EXTENSIONS = new Set(['.mp3', '.wav', '.ogg', '.m4a', '.aac', '.flac']);
const BGM_ORIGINS = new Set([
  'cat-walk.mp3',
  'g-eazy-nba-type.mp3',
  'house-vibez.mp3',
  'tonight-hiphop.mp3',
  'bgm-tech-house.mp3',
]);
const MAX_TOTAL_BYTES = 15 * 1024 * 1024;
const MAX_FILE_BYTES = 2 * 1024 * 1024;
const SFX_MIN_COUNT = 15;
const SFX_MAX_COUNT = 25;

const parseArgs = (argv) => {
  let root = projectRoot;
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === '--root') {
      root = resolve(argv[i + 1]);
      i += 1;
    } else {
      throw new Error(`未知参数：${argv[i]}`);
    }
  }
  return { root };
};

const errors = [];

const fail = (message) => {
  errors.push(message);
};

const readJson = (path, label) => {
  try {
    return JSON.parse(readFileSync(path, 'utf8'));
  } catch (error) {
    fail(`${label} 读取失败：${path}（${error.message}）`);
    return null;
  }
};

const cellsOf = (line) => line.split('|').slice(1, -1).map((cell) => cell.trim());

const shotFrames = (storyboardPath) => {
  let text;
  try {
    text = readFileSync(storyboardPath, 'utf8');
  } catch (error) {
    fail(`分镜读取失败：${storyboardPath}（${error.message}）`);
    return new Map();
  }
  const heading = '## 镜头表';
  const start = text.indexOf(heading);
  if (start === -1) {
    fail('分镜缺少小节：## 镜头表');
    return new Map();
  }
  const rest = text.slice(start + heading.length);
  const end = rest.search(/\n## /);
  const section = end === -1 ? rest : rest.slice(0, end);
  const shots = new Map();
  for (const line of section.split('\n')) {
    if (!line.trim().startsWith('|')) continue;
    const cells = cellsOf(line);
    if (cells.length !== 11 || cells[0] === '序号' || /^[-:\s]+$/.test(cells[0])) continue;
    const id = cells[1];
    const frames = Number(cells[4]);
    if (!Number.isInteger(frames) || frames <= 0) {
      fail(`分镜镜头 ${id} 的帧数不合法：${cells[4]}`);
      continue;
    }
    shots.set(id, frames);
  }
  if (shots.size === 0) {
    fail('分镜镜头表为空');
  }
  return shots;
};

const walkAudio = (directory) => {
  const files = [];
  for (const entry of readdirSync(directory, { withFileTypes: true })) {
    const path = join(directory, entry.name);
    if (entry.isDirectory()) {
      files.push(...walkAudio(path));
    } else if (entry.isFile() && AUDIO_EXTENSIONS.has(extname(entry.name).toLowerCase())) {
      files.push(path);
    }
  }
  return files;
};

const inside = (root, path) => {
  const rel = relative(root, path);
  return rel.length > 0 && !rel.startsWith('..' + sep) && rel !== '..' && !rel.startsWith(sep);
};

const isUrl = (value) => {
  try {
    const url = new URL(value);
    return url.protocol === 'http:' || url.protocol === 'https:';
  } catch {
    return false;
  }
};

const requireString = (item, field, label) => {
  if (typeof item[field] !== 'string' || item[field].trim().length === 0) {
    fail(`${label} 缺少字段 ${field}`);
    return false;
  }
  return true;
};

const { root } = parseArgs(process.argv.slice(2));
const manifestPath = join(root, 'audio/manifest.json');
const attributionPath = join(root, 'audio/ATTRIBUTION.md');
const storyboardPath = join(root, 'docs/storyboard.md');

const manifest = readJson(manifestPath, '音频清单');
const shots = shotFrames(storyboardPath);

let attribution = '';
try {
  attribution = readFileSync(attributionPath, 'utf8');
} catch (error) {
  fail(`署名文件读取失败：${attributionPath}（${error.message}）`);
}

const items = Array.isArray(manifest?.items) ? manifest.items : null;
if (items === null) {
  fail('音频清单缺少 items 数组');
}

const ids = new Set();
const listedFiles = new Map();
let sfxCount = 0;
let bgmCount = 0;
let totalBytes = 0;
let largest = { bytes: 0, file: '' };

for (const [index, item] of (items ?? []).entries()) {
  const label = typeof item?.id === 'string' && item.id ? item.id : `第 ${index + 1} 项`;
  if (typeof item !== 'object' || item === null) {
    fail(`第 ${index + 1} 项不是对象`);
    continue;
  }
  const hasId = requireString(item, 'id', label);
  if (hasId) {
    if (!/^[a-z0-9][a-z0-9-]*$/.test(item.id)) {
      fail(`${label} 的 id 只能是小写字母、数字与连字符`);
    }
    if (ids.has(item.id)) {
      fail(`id 重复：${item.id}`);
    }
    ids.add(item.id);
  }
  const hasFile = requireString(item, 'file', label);
  const hasHash = requireString(item, 'sha256', label);
  const hasSource = requireString(item, 'source_url', label);
  requireString(item, 'author', label);
  requireString(item, 'license', label);
  const hasShot = requireString(item, 'shot_id', label);

  if (hasHash && !/^[0-9a-f]{64}$/.test(item.sha256)) {
    fail(`${label} 的 sha256 不是 64 位小写十六进制`);
  }
  if (hasSource && !isUrl(item.source_url)) {
    fail(`${label} 的 source_url 不是 http(s) 地址：${item.source_url}`);
  }
  if (typeof item.duration_seconds !== 'number' || !Number.isFinite(item.duration_seconds) || item.duration_seconds <= 0) {
    fail(`${label} 的 duration_seconds 必须是正数`);
  }
  if (typeof item.volume !== 'number' || !Number.isFinite(item.volume) || item.volume <= 0 || item.volume > 1) {
    fail(`${label} 的 volume 必须在 0 与 1 之间`);
  }
  if (!Number.isInteger(item.frame) || item.frame < 0) {
    fail(`${label} 的 frame 必须是非负整数，当前 ${item.frame}`);
  } else if (hasShot) {
    const frames = shots.get(item.shot_id);
    if (frames === undefined) {
      fail(`${label} 的 shot_id 不在分镜镜头表里：${item.shot_id}`);
    } else if (item.frame >= frames) {
      fail(`${label} 的钉帧 ${item.frame} 超出镜头 ${item.shot_id} 的 ${frames} 帧`);
    }
  }

  if (item.role === 'bgm') {
    bgmCount += 1;
    if (item.origin === undefined) {
      fail(`${label} 是 BGM，缺少 origin`);
    } else if (!BGM_ORIGINS.has(item.origin)) {
      fail(`${label} 的 origin 不是 video-shotcraft 自带的 5 首 BGM：${item.origin}`);
    }
    if (typeof item.license !== 'string' || !item.license.startsWith('Mixkit Stock Music Free License')) {
      fail(`${label} 的 BGM 许可应记录为 Mixkit Stock Music Free License，当前 ${item.license}`);
    }
    if (hasSource && !attribution.includes(item.source_url)) {
      fail(`${label} 的来源地址没有出现在署名文件：${item.source_url}`);
    }
  } else if (item.role === 'sfx') {
    sfxCount += 1;
    if (item.license !== 'CC0-1.0' && !/^CC-BY-[0-9]+\.[0-9]+$/.test(item.license ?? '')) {
      fail(`${label} 的许可必须是 CC0-1.0 或 CC BY，当前 ${item.license}`);
    }
    if (item.license?.startsWith('CC-BY-')) {
      if (!attribution.includes(item.author)) {
        fail(`${label} 是 CC BY，署名文件缺少作者 ${item.author}`);
      }
      if (!attribution.includes(item.source_url)) {
        fail(`${label} 是 CC BY，署名文件缺少素材页 ${item.source_url}`);
      }
    }
  } else {
    fail(`${label} 的 role 必须是 bgm 或 sfx，当前 ${item.role}`);
  }

  if (!hasFile) continue;
  const path = resolve(root, item.file);
  if (!inside(root, path) || !item.file.startsWith('public/audio/')) {
    fail(`${label} 的文件必须在 public/audio/ 下：${item.file}`);
    continue;
  }
  if (!existsSync(path)) {
    fail(`${label} 的文件不存在：${item.file}`);
    continue;
  }
  if (listedFiles.has(item.file)) {
    fail(`文件被多个条目共用：${item.file}`);
  }
  listedFiles.set(item.file, label);

  const bytes = statSync(path).size;
  totalBytes += bytes;
  if (bytes > largest.bytes) {
    largest = { bytes, file: item.file };
  }
  if (bytes > MAX_FILE_BYTES) {
    fail(`${label} 的文件超过 2 MB：${item.file}（${(bytes / 1024 / 1024).toFixed(2)} MB）`);
  }
  if (hasHash) {
    const actual = createHash('sha256').update(readFileSync(path)).digest('hex');
    if (actual !== item.sha256) {
      fail(`${label} 的 sha256 不一致：清单 ${item.sha256}，文件 ${actual}`);
    }
  }
}

if (bgmCount !== 1) {
  fail(`BGM 必须恰好 1 首，当前 ${bgmCount}`);
}
if (sfxCount < SFX_MIN_COUNT || sfxCount > SFX_MAX_COUNT) {
  fail(`音效数量应为 ${SFX_MIN_COUNT} 到 ${SFX_MAX_COUNT} 个，当前 ${sfxCount}`);
}
if (totalBytes > MAX_TOTAL_BYTES) {
  fail(`音频总量超过 15 MB，当前 ${(totalBytes / 1024 / 1024).toFixed(2)} MB`);
}

const audioRoot = join(root, 'public/audio');
if (existsSync(audioRoot)) {
  for (const path of walkAudio(audioRoot)) {
    const file = relative(root, path).split(sep).join('/');
    if (!listedFiles.has(file)) {
      fail(`工程里有未列入清单的音频：${file}`);
    }
  }
} else {
  fail(`音频目录不存在：public/audio`);
}

if (errors.length > 0) {
  console.error(`音频校验失败（${errors.length} 项）：`);
  for (const error of errors) {
    console.error(`- ${error}`);
  }
  process.exit(1);
}

console.log(
  `音频校验通过：${items.length} 个条目（1 首 BGM，${sfxCount} 个音效），总大小 ${(totalBytes / 1024 / 1024).toFixed(2)} MB，最大文件 ${largest.file}（${(largest.bytes / 1024 / 1024).toFixed(2)} MB）`,
);
