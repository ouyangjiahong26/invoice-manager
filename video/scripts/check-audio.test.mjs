import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { cpSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const projectRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const checker = join(projectRoot, 'scripts/check-audio.mjs');

const makeFixture = () => {
  const root = mkdtempSync(join(tmpdir(), 'check-audio-'));
  cpSync(join(projectRoot, 'audio'), join(root, 'audio'), { recursive: true });
  cpSync(join(projectRoot, 'public/audio'), join(root, 'public/audio'), { recursive: true });
  mkdirSync(join(root, 'docs'), { recursive: true });
  cpSync(join(projectRoot, 'docs/storyboard.md'), join(root, 'docs/storyboard.md'));
  return root;
};

const run = (root) => spawnSync(process.execPath, [checker, '--root', root], { encoding: 'utf8' });

const readManifest = (root) => JSON.parse(readFileSync(join(root, 'audio/manifest.json'), 'utf8'));
const writeManifest = (root, manifest) =>
  writeFileSync(join(root, 'audio/manifest.json'), JSON.stringify(manifest, null, 2));

const withFixture = (t, mutate) => {
  const root = makeFixture();
  t.after(() => rmSync(root, { recursive: true, force: true }));
  mutate?.(root);
  return run(root);
};

test('清单完整且文件未被改动时通过', (t) => {
  const result = withFixture(t);
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /音频校验通过：\d+ 个条目（1 首 BGM，\d+ 个音效）/);
});

test('文件内容与 sha256 不一致时失败', (t) => {
  const result = withFixture(t, (root) => {
    const path = join(root, 'public/audio/sfx/fs-185772.mp3');
    const bytes = readFileSync(path);
    bytes[Math.floor(bytes.length / 2)] ^= 0xff;
    writeFileSync(path, bytes);
  });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /sha256 不一致/);
});

test('钉帧超出所属镜头时长时失败', (t) => {
  const result = withFixture(t, (root) => {
    const manifest = readManifest(root);
    const item = manifest.items.find((entry) => entry.id === 'open-mask-riser');
    item.frame = 999;
    writeManifest(root, manifest);
  });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /钉帧 999 超出镜头 open-mask/);
});

test('CC BY 音效缺少作者署名时失败', (t) => {
  const result = withFixture(t, (root) => {
    const path = join(root, 'audio/ATTRIBUTION.md');
    writeFileSync(path, readFileSync(path, 'utf8').replaceAll('pauliperez1999', '匿名'));
  });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /署名文件缺少作者 pauliperez1999/);
});

test('工程里有未列入清单的音频时失败', (t) => {
  const result = withFixture(t, (root) => {
    writeFileSync(join(root, 'public/audio/sfx/stray.mp3'), 'not really audio');
  });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /未列入清单的音频：public\/audio\/sfx\/stray.mp3/);
});

test('单个文件超过 2 MB 时失败', (t) => {
  const result = withFixture(t, (root) => {
    const bytes = Buffer.alloc(2 * 1024 * 1024 + 1);
    writeFileSync(join(root, 'public/audio/sfx/oversize.mp3'), bytes);
    const manifest = readManifest(root);
    manifest.items.push({
      id: 'oversize-test',
      role: 'sfx',
      file: 'public/audio/sfx/oversize.mp3',
      sha256: createHash('sha256').update(bytes).digest('hex'),
      source_url: 'https://example.com/oversize',
      author: 'test',
      license: 'CC0-1.0',
      license_url: 'http://creativecommons.org/publicdomain/zero/1.0/',
      duration_seconds: 1,
      shot_id: 'outro',
      frame: 10,
      volume: 0.3,
      title: 'oversize',
    });
    writeManifest(root, manifest);
  });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /超过 2 MB/);
});

test('BGM 来源地址与署名文件不一致时失败', (t) => {
  const result = withFixture(t, (root) => {
    const path = join(root, 'audio/ATTRIBUTION.md');
    writeFileSync(
      path,
      readFileSync(path, 'utf8').replaceAll(
        'https://assets.mixkit.co/music/371/371.mp3',
        'https://example.com/other.mp3',
      ),
    );
  });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /来源地址没有出现在署名文件/);
});

test('BGM 不是 video-shotcraft 自带曲目时失败', (t) => {
  const result = withFixture(t, (root) => {
    const manifest = readManifest(root);
    manifest.items.find((entry) => entry.role === 'bgm').origin = 'unknown-track.mp3';
    writeManifest(root, manifest);
  });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /origin 不是 video-shotcraft 自带的 5 首 BGM/);
});
