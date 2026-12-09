#!/usr/bin/env node
// 成片终检：抽帧、黑帧与占位文案、捕获图哈希、媒体规格、封面与仓库产物。
// 画面来自 public/captures 的演示截图，文字来自 copy.json 与 src 下的字符串字面量和 JSX 文本，
// 因此占位文案扫描覆盖这些来源，捕获图由 manifest 的 sha256 固定。
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, readdirSync, rmSync, statSync } from 'node:fs';
import { dirname, isAbsolute, join, relative, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import ts from 'typescript';

const MIN_SAMPLE_FRAMES = 24;
const SAMPLE_INTERVAL_SECONDS = 2;
const MAX_FILM_BYTES = 80 * 1024 * 1024;
const MAX_COVER_BYTES = 500 * 1024;
const DURATION_TOLERANCE_SECONDS = 0.5;
const PLACEHOLDERS = ['占位', '待补', '待定', '待填写', '示例文案', 'todo', 'tbd', 'lorem', 'placeholder', 'xxxx'];

const sha256Of = (path) => createHash('sha256').update(readFileSync(path)).digest('hex');

const walkFiles = (dir) => {
  const files = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) {
      files.push(...walkFiles(path));
    } else {
      files.push(path);
    }
  }
  return files;
};

export const placeholderHits = (copy) => {
  const hits = [];
  const walk = (value, path) => {
    if (typeof value === 'string') {
      const lower = value.toLowerCase();
      for (const marker of PLACEHOLDERS) {
        if (lower.includes(marker)) {
          hits.push({ path, text: value, marker });
        }
      }
    } else if (Array.isArray(value)) {
      value.forEach((item, index) => walk(item, `${path}[${index}]`));
    } else if (value && typeof value === 'object') {
      for (const [key, child] of Object.entries(value)) {
        walk(child, path ? `${path}.${key}` : key);
      }
    }
  };
  walk(copy, '');
  return hits;
};

export const sourcePlaceholderHits = (sourceDir, root = sourceDir) => {
  const hits = [];
  for (const path of walkFiles(sourceDir)) {
    if (!/\.(ts|tsx)$/.test(path)) {
      continue;
    }
    const source = ts.createSourceFile(
      path,
      readFileSync(path, 'utf8'),
      ts.ScriptTarget.Latest,
      true,
      path.endsWith('.tsx') ? ts.ScriptKind.TSX : ts.ScriptKind.TS,
    );
    const visit = (node) => {
      if (ts.isStringLiteralLike(node) || ts.isJsxText(node)) {
        const text = node.text.trim();
        const lower = text.toLowerCase();
        for (const marker of PLACEHOLDERS) {
          if (lower.includes(marker)) {
            const { line } = source.getLineAndCharacterOfPosition(node.getStart(source));
            hits.push({
              path: `${relative(root, path).split('\\').join('/')}:${line + 1}`,
              text,
              marker,
            });
          }
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(source);
  }
  return hits;
};

export const framesDirErrors = (root, frames, film = null) => {
  const outDir = resolve(root, 'out');
  const target = resolve(root, frames);
  const rel = relative(outDir, target);
  if (rel.length === 0 || rel.startsWith('..') || isAbsolute(rel)) {
    return [`--frames 必须位于 ${outDir} 之下：${target}`];
  }
  if (film && target === resolve(film)) {
    return [`--frames 不能是成片文件：${target}`];
  }
  if (existsSync(target) && !statSync(target).isDirectory()) {
    return [`--frames 必须是目录：${target}`];
  }
  let cursor = dirname(target);
  while (true) {
    if (existsSync(cursor) && !statSync(cursor).isDirectory()) {
      return [`--frames 路径包含文件：${cursor}`];
    }
    if (cursor === outDir) {
      break;
    }
    const parent = dirname(cursor);
    if (parent === cursor) {
      break;
    }
    cursor = parent;
  }
  return [];
};

export const readmeErrors = (readme) => {
  const errors = [];
  if (!readme.includes('docs/images/promo-cover.jpg')) {
    errors.push('README 没有引用封面图 docs/images/promo-cover.jpg');
  }
  const coverLinks = [
    ...readme.matchAll(/\[!\[[^\]]*\]\(([^)\s]+)\)\]\(([^)\s]+)[^)]*\)/g),
  ].filter((match) => match[1] === 'docs/images/promo-cover.jpg');
  if (!coverLinks.some((match) => /\/-\/releases\/promo-[^/]+\/downloads\/[^/?#]+/.test(match[2]))) {
    errors.push('README 的封面没有链接到 promo- 开头的 Release 附件');
  }
  return errors;
};

export const verifyCaptures = (capturesDir, manifest) => {
  const errors = [];
  if (!Array.isArray(manifest) || manifest.length === 0) {
    return { errors: ['捕获清单为空或不是数组'], count: 0 };
  }
  const listed = new Set();
  for (const entry of manifest) {
    if (typeof entry?.file !== 'string' || typeof entry?.sha256 !== 'string') {
      errors.push(`捕获清单条目缺少 file 或 sha256：${JSON.stringify(entry)}`);
      continue;
    }
    if (listed.has(entry.file)) {
      errors.push(`捕获清单重复登记：${entry.file}`);
      continue;
    }
    listed.add(entry.file);
    const path = join(capturesDir, entry.file);
    if (!existsSync(path)) {
      errors.push(`捕获图缺失：${entry.file}`);
      continue;
    }
    const actual = sha256Of(path);
    if (actual !== entry.sha256) {
      errors.push(`捕获图哈希不一致：${entry.file}（清单 ${entry.sha256}，实际 ${actual}）`);
    }
  }
  for (const path of walkFiles(capturesDir)) {
    const file = relative(capturesDir, path).split('\\').join('/');
    if (file === 'manifest.json' || file === 'layout.json' || file.startsWith('fixtures/')) {
      continue;
    }
    if (!listed.has(file)) {
      errors.push(`捕获图未登记在清单：${file}`);
    }
  }
  return { errors, count: listed.size };
};

const rationalValue = (value) => {
  const [numerator, denominator = '1'] = String(value ?? '').split('/');
  const result = Number(numerator) / Number(denominator);
  return Number.isFinite(result) ? result : null;
};

export const probeErrors = ({ probe, byteSize, plan }) => {
  const errors = [];
  const streams = Array.isArray(probe?.streams) ? probe.streams : [];
  const video = streams.find((stream) => stream.codec_type === 'video');
  const audio = streams.find((stream) => stream.codec_type === 'audio');
  const expectedFrames = plan.shots.reduce((sum, shot) => sum + shot.durationInFrames, 0);
  const expectedDuration = expectedFrames / plan.fps;
  const duration = Number(probe?.format?.duration);
  if (!Number.isFinite(duration)) {
    errors.push('成片没有可读的时长');
  } else if (Math.abs(duration - expectedDuration) > DURATION_TOLERANCE_SECONDS) {
    errors.push(
      `成片时长 ${duration.toFixed(2)} 秒，应为 ${expectedDuration}±${DURATION_TOLERANCE_SECONDS} 秒`,
    );
  }
  if (!video) {
    errors.push('成片没有视频流');
  } else {
    if (video.codec_name !== 'h264') {
      errors.push(`视频编码是 ${video.codec_name}，应为 h264`);
    }
    if (video.width !== plan.width || video.height !== plan.height) {
      errors.push(`画面 ${video.width}×${video.height}，应为 ${plan.width}×${plan.height}`);
    }
    const fps = rationalValue(video.r_frame_rate ?? video.avg_frame_rate);
    if (fps === null || Math.abs(fps - plan.fps) > 1e-6) {
      errors.push(`帧率是 ${video.r_frame_rate ?? video.avg_frame_rate}，应为 ${plan.fps} fps`);
    }
    if (video.nb_frames !== undefined && Number(video.nb_frames) !== expectedFrames) {
      errors.push(`帧数 ${video.nb_frames}，应为 ${expectedFrames}`);
    }
  }
  if (!audio) {
    errors.push('成片没有音轨');
  } else if (audio.codec_name !== 'aac') {
    errors.push(`音轨编码是 ${audio.codec_name}，应为 aac`);
  }
  if (!Number.isFinite(byteSize) || byteSize > MAX_FILM_BYTES) {
    errors.push(`成片 ${(byteSize / 1024 / 1024).toFixed(1)} MB，超过 80 MB`);
  }
  return errors;
};

export const countBlackDetections = (stderr) => {
  const text = String(stderr ?? '');
  const frameHits = (text.match(/pblack:\d+/g) ?? []).length;
  const intervals = [...text.matchAll(/black_start:([\d.]+) black_end:([\d.]+)/g)].map((match) => ({
    start: Number(match[1]),
    end: Number(match[2]),
  }));
  return { frameHits, intervals };
};

const run = (command, args) =>
  spawnSync(command, args, { encoding: 'utf8', maxBuffer: 64 * 1024 * 1024 });

const probeJson = (path, extra = []) => {
  const result = run('ffprobe', [
    '-v',
    'error',
    '-print_format',
    'json',
    '-show_format',
    '-show_streams',
    ...extra,
    path,
  ]);
  if (result.error || result.status !== 0) {
    return { error: result.error?.message ?? result.stderr.trim() };
  }
  return { probe: JSON.parse(result.stdout) };
};

const main = () => {
  const args = process.argv.slice(2);
  const options = { root: null, file: 'out/promo.mp4', frames: 'out/film-check' };
  for (let index = 0; index < args.length; index += 1) {
    const key = args[index];
    if (key === '--root') {
      options.root = args[index + 1];
      index += 1;
    } else if (key === '--file') {
      options.file = args[index + 1];
      index += 1;
    } else if (key === '--frames') {
      options.frames = args[index + 1];
      index += 1;
    } else {
      console.error(`未知参数：${key}`);
      process.exit(2);
    }
  }

  const projectRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..');
  const root = resolve(options.root ?? projectRoot);
  const repoRoot = resolve(root, '..');
  const film = resolve(root, options.file);
  const framesDir = resolve(root, options.frames);
  const framesErrors = framesDirErrors(root, options.frames, film);
  if (framesErrors.length > 0) {
    for (const message of framesErrors) {
      console.error(`失败：${message}`);
    }
    process.exit(2);
  }
  const cover = resolve(repoRoot, 'docs/images/promo-cover.jpg');
  const errors = [];
  const fail = (message) => errors.push(message);

  const readJson = (path, label) => {
    try {
      return JSON.parse(readFileSync(path, 'utf8'));
    } catch (error) {
      fail(`${label}读取失败：${path}（${error.message}）`);
      return null;
    }
  };

  const plan = readJson(resolve(root, 'src/film/plan.json'), '时间线');
  const copy = readJson(resolve(root, 'copy.json'), '文案表');
  const manifest = readJson(resolve(root, 'public/captures/manifest.json'), '捕获清单');

  const placeholderChecks = [
    ...(copy ? placeholderHits(copy) : []),
    ...sourcePlaceholderHits(resolve(root, 'src'), root),
  ];
  if (placeholderChecks.length > 0) {
    for (const hit of placeholderChecks) {
      fail(`占位文案：${hit.path} 含「${hit.marker}」（${hit.text}）`);
    }
  } else {
    console.log('通过：占位文案 0 处');
  }

  if (manifest) {
    const { errors: captureErrors, count } = verifyCaptures(
      resolve(root, 'public/captures'),
      manifest,
    );
    errors.push(...captureErrors);
    if (captureErrors.length === 0) {
      console.log(`通过：捕获图 ${count} 张 sha256 全部一致`);
    }
  }

  if (!plan) {
    console.error('缺少时间线，无法继续终检');
    for (const message of errors) {
      console.error(`失败：${message}`);
    }
    process.exit(1);
  }

  if (!existsSync(film)) {
    console.error(`成片不存在：${film}，先运行 npm run render`);
    process.exit(1);
  }

  const byteSize = statSync(film).size;
  const { probe, error } = probeJson(film);
  if (!probe) {
    fail(`ffprobe 读取成片失败：${error}`);
  } else {
    const filmErrors = probeErrors({ probe, byteSize, plan });
    errors.push(...filmErrors);
    if (filmErrors.length === 0) {
      const video = probe.streams.find((stream) => stream.codec_type === 'video');
      const duration = Number(probe.format.duration);
      console.log(
        `通过：规格 ${duration.toFixed(3)} 秒、${video.width}×${video.height}、` +
          `${video.r_frame_rate}、h264、aac、${(byteSize / 1024 / 1024).toFixed(1)} MB`,
      );
    }
  }

  const black = run('ffmpeg', [
    '-hide_banner',
    '-nostats',
    '-i',
    film,
    '-vf',
    'blackframe=amount=98:threshold=24,blackdetect=d=0.04:pix_th=0.10',
    '-an',
    '-f',
    'null',
    '-',
  ]);
  if (black.error || black.status !== 0) {
    fail(`黑帧检测失败：${black.error?.message ?? black.stderr.trim()}`);
  } else {
    const { frameHits, intervals } = countBlackDetections(black.stderr);
    if (frameHits > 0 || intervals.length > 0) {
      fail(`黑帧 ${frameHits} 帧、黑场 ${intervals.length} 段`);
    } else {
      console.log('通过：黑帧 0 帧、黑场 0 段');
    }
  }

  mkdirSync(framesDir, { recursive: true });
  for (const file of readdirSync(framesDir)) {
    if (/^frame-\d{3}\.png$/.test(file)) {
      rmSync(join(framesDir, file), { force: true });
    }
  }
  const extract = run('ffmpeg', [
    '-hide_banner',
    '-nostats',
    '-y',
    '-i',
    film,
    '-vf',
    `fps=1/${SAMPLE_INTERVAL_SECONDS}`,
    '-an',
    '-fps_mode',
    'passthrough',
    join(framesDir, 'frame-%03d.png'),
  ]);
  if (extract.error || extract.status !== 0) {
    fail(`抽帧失败：${extract.error?.message ?? extract.stderr.trim()}`);
  } else {
    const frames = readdirSync(framesDir).filter((file) => /^frame-\d{3}\.png$/.test(file));
    if (frames.length < MIN_SAMPLE_FRAMES) {
      fail(`只抽取了 ${frames.length} 帧，应不少于 ${MIN_SAMPLE_FRAMES} 帧`);
    } else {
      console.log(`通过：抽帧 ${frames.length} 帧（不少于 ${MIN_SAMPLE_FRAMES} 帧）`);
    }
  }

  const coverErrors = [];
  if (!existsSync(cover)) {
    coverErrors.push(`封面不存在：${cover}`);
  } else {
    const coverBytes = statSync(cover).size;
    const image = probeJson(cover, ['-select_streams', 'v:0', '-show_entries', 'stream=width,height']);
    const stream = image.probe?.streams?.[0];
    if (coverBytes > MAX_COVER_BYTES) {
      coverErrors.push(`封面 ${(coverBytes / 1024).toFixed(1)} KB，超过 500 KB`);
    }
    if (!stream || stream.width !== plan.width || stream.height !== plan.height) {
      coverErrors.push(
        `封面尺寸 ${stream?.width ?? '未知'}×${stream?.height ?? '未知'}，应为 ${plan.width}×${plan.height}`,
      );
    }
    const appCover = resolve(repoRoot, 'core/static/core/promo-cover.jpg');
    if (!existsSync(appCover)) {
      coverErrors.push(`应用静态封面不存在：${appCover}`);
    } else if (sha256Of(appCover) !== sha256Of(cover)) {
      coverErrors.push('应用静态封面与 docs/images/promo-cover.jpg 不一致');
    }
  }
  errors.push(...coverErrors);
  if (coverErrors.length === 0) {
    console.log(`通过：封面 1920×1080、${(statSync(cover).size / 1024).toFixed(1)} KB`);
  }

  const readmeIssues = [];
  let readme = '';
  try {
    readme = readFileSync(resolve(repoRoot, 'README.md'), 'utf8');
  } catch (readmeError) {
    readmeIssues.push(`README 读取失败：${readmeError.message}`);
  }
  if (readme) {
    readmeIssues.push(...readmeErrors(readme));
  }
  errors.push(...readmeIssues);
  if (readmeIssues.length === 0) {
    console.log('通过：README 封面入口');
  }

  const tracked = run('git', ['-C', repoRoot, 'ls-files', '*.mp4']);
  if (tracked.error) {
    console.warn('提醒：无法执行 git，跳过仓库 MP4 检查');
  } else if (tracked.stdout.trim().length > 0) {
    for (const file of tracked.stdout.trim().split('\n')) {
      fail(`仓库提交了 MP4：${file}`);
    }
  } else {
    console.log('通过：仓库未提交 MP4');
  }

  if (errors.length > 0) {
    for (const message of errors) {
      console.error(`失败：${message}`);
    }
    process.exit(1);
  }
  console.log('终检通过');
};

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  main();
}
