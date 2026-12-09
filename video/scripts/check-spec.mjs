#!/usr/bin/env node
import { existsSync, readFileSync, readdirSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const projectRoot = resolve(root, '..');

const parseArgs = (argv) => {
  const args = {};
  for (let i = 0; i < argv.length; i += 1) {
    const key = argv[i];
    if (key === '--style') {
      args.style = argv[i + 1];
      i += 1;
    } else if (key === '--shotcraft') {
      args.shotcraft = argv[i + 1];
      i += 1;
    } else {
      throw new Error(`未知参数：${key}`);
    }
  }
  return args;
};

const errors = [];
const warnings = [];

const hanCount = (text) => [...text].filter((char) => /\p{Script=Han}/u.test(char)).length;

const read = (path, label) => {
  try {
    const content = readFileSync(path, 'utf8');
    if (content.trim().length === 0) {
      errors.push(`${label} 为空：${path}`);
      return null;
    }
    return content;
  } catch (error) {
    errors.push(`${label} 读取失败：${path}（${error.message}）`);
    return null;
  }
};

const cellsOf = (line) => line.split('|').slice(1, -1).map((cell) => cell.trim());

const tableRows = (markdown, heading) => {
  const start = markdown.indexOf(heading);
  if (start === -1) {
    errors.push(`分镜缺少小节：${heading}`);
    return [];
  }
  const rest = markdown.slice(start + heading.length);
  const end = rest.search(/\n## /);
  const section = end === -1 ? rest : rest.slice(0, end);
  return section
    .split('\n')
    .filter((line) => line.trim().startsWith('|'))
    .map(cellsOf)
    .filter((cells) => cells.length > 1 && !/^[-:\s]+$/.test(cells[0]))
    .filter((cells) => cells[0] !== '序号' && cells[0] !== 'id');
};

const { style, shotcraft } = parseArgs(process.argv.slice(2));

const stylePath = style ? resolve(style) : resolve(projectRoot, 'core/templates/core/_design.css');
const shotcraftRoot = shotcraft ? resolve(shotcraft) : process.env.VIDEO_SHOTCRAFT_ROOT || '';

const tokensText = read(resolve(root, 'docs/design-tokens.json'), '设计令牌');
const storyboardText = read(resolve(root, 'docs/storyboard.md'), '分镜');
const copyText = read(resolve(root, 'copy.json'), '文案表');
const specText = read(resolve(root, 'docs/design-spec.md'), '设计规范');
const styleText = read(stylePath, '产品样式表');

let tokens = null;
if (tokensText) {
  try {
    tokens = JSON.parse(tokensText);
  } catch (error) {
    errors.push(`design-tokens.json 不是合法 JSON：${error.message}`);
  }
}

if (tokens && styleText) {
  const rootBlock = styleText.match(/:root\s*\{([\s\S]*?)\n\}/);
  if (!rootBlock) {
    errors.push(`产品样式表里没有找到 :root 令牌块：${stylePath}`);
  } else {
    const declared = new Map();
    for (const match of rootBlock[1].matchAll(/(--[\w-]+)\s*:\s*(#[0-9a-fA-F]{3,8})\s*;/g)) {
      declared.set(match[1], match[2].toLowerCase());
    }
    for (const entry of tokens.colors ?? []) {
      const actual = declared.get(entry.token);
      if (!actual) {
        errors.push(`样式表没有令牌 ${entry.token}`);
      } else if (actual !== String(entry.value).toLowerCase()) {
        errors.push(`令牌 ${entry.token} 值不一致：规范 ${entry.value}，样式表 ${actual}`);
      }
    }
  }
}

let shotRows = [];
if (specText && tokens) {
  const specLines = specText.split('\n').map((text) => text.split('|').map((cell) => cell.trim()));
  for (const entry of tokens.colors ?? []) {
    const row = specLines.find((cells) => cells[1] === '`' + entry.token + '`' && /^`#[0-9a-fA-F]{3,8}`$/.test(cells[2] ?? ''));
    if (!row) {
      errors.push(`设计规范的颜色表缺少令牌 ${entry.token}`);
    } else if (row[2] !== '`' + entry.value + '`') {
      errors.push(`设计规范的令牌 ${entry.token} 值不是 ${entry.value}`);
    }
  }
  for (const transition of tokens.transitions ?? []) {
    if (!specText.includes(transition.name)) {
      errors.push(`设计规范没有声明转场「${transition.name}」`);
    }
    if (transition.maxFrames > 0 && !specText.includes(`${transition.name}（${transition.maxFrames} 帧以内）`)) {
      errors.push(`设计规范没有写明转场「${transition.name}」的 ${transition.maxFrames} 帧上限`);
    }
  }
}

if (storyboardText) {
  shotRows = tableRows(storyboardText, '## 镜头表');
  if (shotRows.length === 0) {
    errors.push('镜头表为空');
  }
  const stateRows = tableRows(storyboardText, '## 页面状态清单');
  const states = new Set(stateRows.map((cells) => cells[0]));
  if (states.size === 0) {
    errors.push('页面状态清单为空');
  }
  states.add('自绘');
  states.add('纯字卡');

  const transitionLimits = new Map((tokens?.transitions ?? []).map((item) => [item.name, item.maxFrames]));

  let expectedStart = 0;
  const seen = new Set();
  for (const cells of shotRows) {
    if (cells.length !== 11) {
      errors.push(`镜头表列数应为 11，实际 ${cells.length}：${cells[0]}`);
      continue;
    }
    const [index, id, start, end, frames, card, state, material, , caption] = cells;
    const startFrame = Number(start);
    const endFrame = Number(end);
    const frameCount = Number(frames);
    if (!/^\d+$/.test(index) || Number(index) !== shotRows.indexOf(cells) + 1) {
      errors.push(`镜头序号不连续：${index}`);
    }
    if (!/^[a-z0-9][a-z0-9-]*$/.test(id)) {
      errors.push(`镜头 id 只能是小写字母、数字与连字符：${id}`);
    }
    if (seen.has(id)) {
      errors.push(`镜头 id 重复：${id}`);
    }
    seen.add(id);
    if (!Number.isInteger(startFrame) || startFrame !== expectedStart) {
      errors.push(`镜头 ${id} 起始帧应为 ${expectedStart}，实际 ${start}`);
    }
    if (!Number.isInteger(endFrame) || endFrame !== startFrame + frameCount - 1) {
      errors.push(`镜头 ${id} 结束帧与帧数不符：${start}-${end}，${frames} 帧`);
    }
    expectedStart = endFrame + 1;
    if (!material) {
      errors.push(`镜头 ${id} 缺少素材角色`);
    }
    if (!states.has(state)) {
      errors.push(`镜头 ${id} 的页面状态不在清单里：${state}`);
    }
    if (caption !== '无' && (caption.length === 0 || hanCount(caption) > 24)) {
      errors.push(`镜头 ${id} 的字幕应为「无」或不超过 24 个汉字：${caption}`);
    }
    if (!/^[a-z0-9][a-z0-9-]*$/.test(card)) {
      errors.push(`镜头 ${id} 的镜头卡名不合法：${card}`);
    }
    const transition = cells[10];
    const transitionMatch = transition.match(/^([\u4e00-\u9fa5]+)(?:\((\d+)\))?$/);
    if (!transitionMatch) {
      errors.push(`镜头 ${id} 的转场格式不合法：${transition}`);
    } else {
      const [, name, transitionFrames] = transitionMatch;
      if (name === '无') {
        if (transitionFrames !== undefined) {
          errors.push(`镜头 ${id} 的「无」不应带帧数：${transition}`);
        }
      } else {
        const limit = transitionLimits.get(name);
        if (limit === undefined) {
          errors.push(`镜头 ${id} 的转场不在允许列表：${name}`);
        } else {
          const usedFrames = transitionFrames === undefined ? 0 : Number(transitionFrames);
          if (usedFrames > limit) {
            errors.push(`镜头 ${id} 的转场 ${name} 超过 ${limit} 帧：${transition}`);
          }
        }
      }
    }
  }
  const total = expectedStart;
  if (total !== 1800) {
    errors.push(`镜头表合计 ${total} 帧，应为 1800 帧`);
  }

  if (shotcraftRoot) {
    const shotsDir = join(shotcraftRoot, 'references/shots');
    if (!existsSync(shotsDir)) {
      errors.push(`video-shotcraft 镜头卡目录不存在：${shotsDir}`);
    } else {
      const cards = new Set();
      for (const category of readdirSync(shotsDir, { withFileTypes: true })) {
        if (!category.isDirectory()) {
          continue;
        }
        for (const file of readdirSync(join(shotsDir, category.name))) {
          if (file.endsWith('.md')) {
            cards.add(file.slice(0, -3));
          }
        }
      }
      for (const cells of shotRows) {
        if (cells.length === 11 && !cards.has(cells[5])) {
          errors.push(`镜头 ${cells[1]} 的镜头卡不存在：${cells[5]}`);
        }
      }
    }
  } else {
    warnings.push('未设置 --shotcraft 或 VIDEO_SHOTCRAFT_ROOT，跳过镜头卡存在性校验');
  }
}

if (copyText && shotRows.length > 0) {
  let copy;
  try {
    copy = JSON.parse(copyText);
  } catch (error) {
    errors.push(`copy.json 不是合法 JSON：${error.message}`);
  }
  if (copy) {
    const banned = ['最强', '革命性', '颠覆', '顶级', '领先', '秒杀', '一键搞定', '遥遥领先'];
    for (const key of ['name', 'sub', 'tagline']) {
      if (!copy.brand?.[key]) {
        errors.push(`copy.json 缺少 brand.${key}`);
      }
    }
    if (copy.brand?.tagline && hanCount(copy.brand.tagline) > 24) {
      errors.push(`片尾标语超过 24 个汉字：${copy.brand.tagline}`);
    }
    const copyIds = (copy.shots ?? []).map((shot) => shot.id);
    const storyIds = shotRows.map((cells) => cells[1]);
    if (copyIds.join(',') !== storyIds.join(',')) {
      errors.push(`文案表的镜头 id 与分镜不一致：${copyIds.join('、')} 对 ${storyIds.join('、')}`);
    }
    for (const shot of copy.shots ?? []) {
      const row = shotRows.find((cells) => cells[1] === shot.id);
      if (!row) {
        continue;
      }
      const caption = shot.caption;
      if (caption === null || caption === undefined) {
        if (row[9] !== '无') {
          errors.push(`镜头 ${shot.id} 分镜写了字幕但文案表为空`);
        }
        continue;
      }
      if (hanCount(caption) > 24) {
        errors.push(`镜头 ${shot.id} 的字幕超过 24 个汉字：${caption}`);
      }
      if (row[9] !== caption) {
        errors.push(`镜头 ${shot.id} 的字幕与分镜不一致：${caption} 对 ${row[9]}`);
      }
      for (const word of banned) {
        if (caption.includes(word)) {
          errors.push(`镜头 ${shot.id} 的字幕含禁用词「${word}」`);
        }
      }
    }
    // tagline 镜头的主标语直接用 brand.tagline，必须与分镜、文案表的字幕三处一致
    const taglineRow = shotRows.find((cells) => cells[1] === 'tagline');
    const taglineShot = (copy.shots ?? []).find((shot) => shot.id === 'tagline');
    if (taglineRow && taglineShot && copy.brand?.tagline) {
      if (taglineRow[9] !== copy.brand.tagline) {
        errors.push(`tagline 镜头分镜字幕与 brand.tagline 不一致：${taglineRow[9]} 对 ${copy.brand.tagline}`);
      }
      if (taglineShot.caption !== copy.brand.tagline) {
        errors.push(`tagline 镜头文案与 brand.tagline 不一致：${taglineShot.caption} 对 ${copy.brand.tagline}`);
      }
    }
  }
}

if (warnings.length > 0) {
  for (const warning of warnings) {
    console.warn(`提醒：${warning}`);
  }
}

if (errors.length > 0) {
  for (const error of errors) {
    console.error(`校验失败：${error}`);
  }
  process.exit(1);
}

console.log(
  `校验通过：${shotRows.length} 个镜头，${shotRows.reduce((sum, cells) => sum + Number(cells[4]), 0)} 帧，${(shotRows.reduce((sum, cells) => sum + Number(cells[4]), 0) / 30).toFixed(1)} 秒，${shotRows.length} 条文案`,
);
