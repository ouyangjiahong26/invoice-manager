import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  countBlackDetections,
  framesDirErrors,
  placeholderHits,
  probeErrors,
  readmeErrors,
  sourcePlaceholderHits,
  verifyCaptures,
} from './check-film.mjs';

const projectRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const sha256 = (text) => createHash('sha256').update(text).digest('hex');

const plan = {
  fps: 30,
  width: 1920,
  height: 1080,
  shots: [
    { id: 'a', durationInFrames: 900 },
    { id: 'b', durationInFrames: 900 },
  ],
};

const validProbe = () => ({
  format: { duration: '60.000000' },
  streams: [
    {
      codec_type: 'video',
      codec_name: 'h264',
      width: 1920,
      height: 1080,
      r_frame_rate: '30/1',
      nb_frames: '1800',
    },
    { codec_type: 'audio', codec_name: 'aac' },
  ],
});

test('文案表没有占位文案时零命中', () => {
  const copy = JSON.parse(readFileSync(join(projectRoot, 'copy.json'), 'utf8'));
  assert.deepEqual(placeholderHits(copy), []);
});

test('文案表的占位文案逐条命中', () => {
  const hits = placeholderHits({
    brand: { name: '报销管理系统', tagline: '这里是占位文案' },
    shots: [{ id: 'a', caption: 'TODO 补字幕' }, { id: 'b', caption: null }],
  });
  assert.deepEqual(
    hits.map((hit) => hit.marker),
    ['占位', 'todo'],
  );
  assert.equal(hits[1].path, 'shots[0].caption');
});

test('源码字符串与 JSX 文本的占位文案逐条命中', (t) => {
  const root = mkdtempSync(join(tmpdir(), 'check-film-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  mkdirSync(join(root, 'shots'), { recursive: true });
  writeFileSync(
    join(root, 'shots/a.tsx'),
    "// TODO 注释不参与\nconst label = 'TBD';\nexport const A = () => <div>占位文案</div>;\n",
  );
  const hits = sourcePlaceholderHits(root, root);
  assert.deepEqual(
    hits.map((hit) => [hit.path, hit.marker]).sort(),
    [
      ['shots/a.tsx:2', 'tbd'],
      ['shots/a.tsx:3', '占位'],
    ].sort(),
  );
});

test('工程源码没有占位文案', () => {
  assert.deepEqual(sourcePlaceholderHits(join(projectRoot, 'src'), projectRoot), []);
});

test('抽帧目录必须在 out 之下且不能是成片', (t) => {
  const root = mkdtempSync(join(tmpdir(), 'check-film-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  mkdirSync(join(root, 'out'));
  writeFileSync(join(root, 'out/promo.mp4'), 'film');
  writeFileSync(join(root, 'out/frames.txt'), 'frames');
  const film = join(root, 'out/promo.mp4');
  assert.deepEqual(framesDirErrors(root, 'out/film-check', film), []);
  assert.match(framesDirErrors(root, 'out/promo.mp4', film)[0], /不能是成片文件/);
  assert.match(framesDirErrors(root, 'out/frames.txt', film)[0], /必须是目录/);
  assert.match(framesDirErrors(root, 'out/promo.mp4/sub', film)[0], /路径包含文件/);
  for (const frames of ['.', '..', 'src', 'out', 'out/..', '/tmp/frames']) {
    assert.equal(framesDirErrors(root, frames, film).length, 1, frames);
  }
});

test('README 封面链接到 Release 附件时通过', () => {
  const readme =
    '[![封面](docs/images/promo-cover.jpg)](https://example.com/-/releases/promo-60s-2026-11/downloads/promo.mp4)';
  assert.deepEqual(readmeErrors(readme), []);
  const actual = readFileSync(resolve(projectRoot, '../README.md'), 'utf8');
  assert.deepEqual(readmeErrors(actual), []);
});

test('README 封面只链接 Release 页面时报错', () => {
  const readme =
    '[![封面](docs/images/promo-cover.jpg)](https://example.com/-/releases/promo-60s-2026-11)';
  assert.deepEqual(readmeErrors(readme), ['README 的封面没有链接到 promo- 开头的 Release 附件']);
});

test('README 缺封面图时报错', () => {
  assert.deepEqual(readmeErrors('没有封面'), [
    'README 没有引用封面图 docs/images/promo-cover.jpg',
    'README 的封面没有链接到 promo- 开头的 Release 附件',
  ]);
});

test('捕获图哈希一致时通过', (t) => {
  const root = mkdtempSync(join(tmpdir(), 'check-film-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  mkdirSync(join(root, 'board-default'), { recursive: true });
  mkdirSync(join(root, 'fixtures'), { recursive: true });
  writeFileSync(join(root, 'board-default/full.png'), 'image-a');
  writeFileSync(join(root, 'board-default/row.png'), 'image-b');
  writeFileSync(join(root, 'fixtures/input.png'), 'input');
  writeFileSync(join(root, 'layout.json'), '{}');
  const manifest = [
    { file: 'board-default/full.png', sha256: sha256('image-a') },
    { file: 'board-default/row.png', sha256: sha256('image-b') },
  ];
  const result = verifyCaptures(root, manifest);
  assert.deepEqual(result.errors, []);
  assert.equal(result.count, 2);
});

test('捕获图缺失、哈希不符与未登记逐条报错', (t) => {
  const root = mkdtempSync(join(tmpdir(), 'check-film-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  mkdirSync(join(root, 'board-default'), { recursive: true });
  writeFileSync(join(root, 'board-default/row.png'), 'actual');
  writeFileSync(join(root, 'board-default/extra.png'), 'extra');
  const manifest = [
    { file: 'board-default/full.png', sha256: sha256('missing') },
    { file: 'board-default/row.png', sha256: sha256('stale') },
  ];
  const { errors } = verifyCaptures(root, manifest);
  assert.equal(errors.length, 3);
  assert.match(errors[0], /捕获图缺失：board-default\/full\.png/);
  assert.match(errors[1], /捕获图哈希不一致：board-default\/row\.png/);
  assert.match(errors[2], /捕获图未登记在清单：board-default\/extra\.png/);
});

test('合规成片没有规格错误', () => {
  assert.deepEqual(probeErrors({ probe: validProbe(), byteSize: 16 * 1024 * 1024, plan }), []);
});

test('时长、帧率、编码、音轨与体积超限逐条报错', () => {
  const probe = validProbe();
  probe.format.duration = '59.4';
  probe.streams[0].r_frame_rate = '25/1';
  probe.streams[0].codec_name = 'hevc';
  probe.streams[1].codec_name = 'mp3';
  const errors = probeErrors({ probe, byteSize: 90 * 1024 * 1024, plan });
  assert.equal(errors.length, 5);
  assert.match(errors[0], /成片时长 59\.40 秒/);
  assert.match(errors[1], /视频编码是 hevc/);
  assert.match(errors[2], /帧率是 25\/1/);
  assert.match(errors[3], /音轨编码是 mp3/);
  assert.match(errors[4], /超过 80 MB/);
});

test('缺少音轨时报错', () => {
  const probe = validProbe();
  probe.streams = probe.streams.filter((stream) => stream.codec_type !== 'audio');
  const errors = probeErrors({ probe, byteSize: 1024, plan });
  assert.deepEqual(errors, ['成片没有音轨']);
});

test('帧数与时间线不一致时报错', () => {
  const probe = validProbe();
  probe.streams[0].nb_frames = '1799';
  assert.deepEqual(probeErrors({ probe, byteSize: 1024, plan }), ['帧数 1799，应为 1800']);
});

test('缺少视频流时报错', () => {
  const probe = validProbe();
  probe.streams = probe.streams.filter((stream) => stream.codec_type !== 'video');
  assert.deepEqual(probeErrors({ probe, byteSize: 1024, plan }), ['成片没有视频流']);
});

test('时长不可读时报错', () => {
  const probe = validProbe();
  probe.format.duration = 'N/A';
  assert.deepEqual(probeErrors({ probe, byteSize: 1024, plan }), ['成片没有可读的时长']);
});

test('黑帧与黑场从 ffmpeg 日志解析', () => {
  const stderr = [
    '[blackdetect @ 0x1] black_start:12.5 black_end:13.2 black_duration:0.7',
    '[Parsed_blackframe_0 @ 0x2] frame:512 pblack:100 pts:17066 t:0.884 type:B last_keyframe:0',
  ].join('\n');
  const result = countBlackDetections(stderr);
  assert.equal(result.frameHits, 1);
  assert.deepEqual(result.intervals, [{ start: 12.5, end: 13.2 }]);
  assert.deepEqual(countBlackDetections('nothing here'), { frameHits: 0, intervals: [] });
});
