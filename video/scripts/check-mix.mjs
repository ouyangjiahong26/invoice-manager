#!/usr/bin/env node
// 校验混音计划与渲染成片：音频格式、响度、真峰值、静音空洞、音效峰值对齐与两次渲染一致性。
import { createHash } from 'node:crypto';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const projectRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const FPS = 30;
const SAMPLE_RATE = 48000;
const FRAME_SAMPLES = SAMPLE_RATE / FPS;
const MAX_ALIGNMENT_LAG_FRAMES = 2;
const SEARCH_LAG_FRAMES = 4;
const SILENCE_SECONDS = 1.5;

const parseArgs = (argv) => {
  const args = { root: projectRoot, file: join(projectRoot, 'out/promo.mp4'), planOnly: false };
  for (let i = 0; i < argv.length; i += 1) {
    const key = argv[i];
    if (key === '--root') {
      args.root = resolve(argv[i + 1]);
      i += 1;
    } else if (key === '--file') {
      args.file = resolve(argv[i + 1]);
      i += 1;
    } else if (key === '--reference') {
      args.reference = resolve(argv[i + 1]);
      i += 1;
    } else if (key === '--alignment-file') {
      args.alignmentFile = resolve(argv[i + 1]);
      i += 1;
    } else if (key === '--alignment') {
      args.renderAlignment = true;
    } else if (key === '--plan-only') {
      args.planOnly = true;
    } else {
      throw new Error(`未知参数：${key}`);
    }
  }
  return args;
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

const { root, file, reference, alignmentFile, renderAlignment, planOnly } = parseArgs(process.argv.slice(2));
const mix = readJson(join(root, 'audio/mix.json'), '混音计划');
const manifest = readJson(join(root, 'audio/manifest.json'), '音频清单');
const plan = readJson(join(root, 'src/film/plan.json'), '时间线');

const shots = new Map();
let cursor = 0;
for (const shot of plan?.shots ?? []) {
  shots.set(shot.id, { start: cursor, frames: shot.durationInFrames });
  cursor += shot.durationInFrames;
}
const totalFrames = cursor;

const items = Array.isArray(manifest?.items) ? manifest.items : [];
const sfxItems = items.filter((item) => item.role === 'sfx');
const bgmItem = items.find((item) => item.role === 'bgm');

if (mix && manifest && plan) {
  const bgm = mix.bgm;
  if (!bgm || typeof bgm !== 'object') {
    fail('混音计划缺少 bgm');
  } else {
    if (!bgmItem || bgm.id !== bgmItem.id) {
      fail(`BGM id 与音频清单不一致：${bgm.id}`);
    } else {
      if (bgmItem.duration_seconds * FPS + 0.05 < totalFrames) {
        fail(
          `BGM 时长 ${bgmItem.duration_seconds.toFixed(2)} 秒不足以覆盖 ${(totalFrames / FPS).toFixed(2)} 秒成片`,
        );
      }
      if (!existsSync(join(root, bgmItem.file))) {
        fail(`BGM 文件不存在：${bgmItem.file}`);
      }
    }
    if (bgm.in_frame !== 0 || bgm.out_frame !== totalFrames) {
      fail(`BGM 入点出点应覆盖 0 到 ${totalFrames} 帧，当前 ${bgm.in_frame} 到 ${bgm.out_frame}`);
    }
    for (const field of ['fade_in_frames', 'fade_out_frames', 'ramp_frames']) {
      if (!Number.isInteger(bgm[field]) || bgm[field] < 0) {
        fail(`BGM 的 ${field} 必须是非负整数，当前 ${bgm[field]}`);
      }
    }
    if (!Array.isArray(bgm.segments) || bgm.segments.length !== plan.shots.length) {
      fail(`BGM 段落数应为 ${plan.shots.length}，当前 ${bgm.segments?.length}`);
    } else {
      const shotIds = plan.shots.map((shot) => shot.id);
      for (const [index, segment] of bgm.segments.entries()) {
        const shot = plan.shots[index];
        if (segment.shot_id !== shot.id) {
          fail(`BGM 第 ${index + 1} 段的镜头应为 ${shot.id}，当前 ${segment.shot_id}`);
          continue;
        }
        const expectedStart = shots.get(shot.id).start;
        if (segment.in_frame !== expectedStart || segment.out_frame !== expectedStart + shot.durationInFrames) {
          fail(
            `BGM 段落 ${segment.shot_id} 的入点出点应为 ${expectedStart} 到 ${expectedStart + shot.durationInFrames}，当前 ${segment.in_frame} 到 ${segment.out_frame}`,
          );
        }
        if (typeof segment.volume !== 'number' || !Number.isFinite(segment.volume) || segment.volume <= 0 || segment.volume > 1) {
          fail(`BGM 段落 ${segment.shot_id} 的音量必须在 0 与 1 之间，当前 ${segment.volume}`);
        }
      }
      if (shotIds.length !== new Set(shotIds).size) {
        fail('时间线镜头 id 重复');
      }
    }
  }

  if (!mix.sfx || typeof mix.sfx !== 'object') {
    fail('混音计划缺少 sfx');
  } else {
    const offsets = mix.sfx.peak_offsets_frames;
    if (!offsets || typeof offsets !== 'object') {
      fail('混音计划缺少 sfx.peak_offsets_frames');
    } else {
      for (const item of sfxItems) {
        const offset = offsets[item.id];
        if (!Number.isInteger(offset) || offset < 0) {
          fail(`音效 ${item.id} 缺少合法的峰值偏移`);
          continue;
        }
        const shot = shots.get(item.shot_id);
        if (!shot) {
          fail(`音效 ${item.id} 的镜头不存在：${item.shot_id}`);
          continue;
        }
        const pinFrame = shot.start + item.frame;
        if (pinFrame >= totalFrames) {
          fail(`音效 ${item.id} 的钉帧超出成片：${pinFrame}`);
        }
        if (pinFrame - offset - (mix.sfx.pipeline_delay_frames ?? 0) < 0) {
          fail(`音效 ${item.id} 的起播帧早于片头：${pinFrame - offset - mix.sfx.pipeline_delay_frames}`);
        }
      }
      for (const id of Object.keys(offsets)) {
        if (!sfxItems.some((item) => item.id === id)) {
          fail(`峰值偏移里的音效不在清单：${id}`);
        }
      }
    }
    if (!Number.isInteger(mix.sfx.tail_fade_frames) || mix.sfx.tail_fade_frames < 0) {
      fail(`sfx.tail_fade_frames 必须是非负整数，当前 ${mix.sfx.tail_fade_frames}`);
    }
    if (!Number.isInteger(mix.sfx.pipeline_delay_frames) || mix.sfx.pipeline_delay_frames < 0 || mix.sfx.pipeline_delay_frames > 3) {
      fail(`sfx.pipeline_delay_frames 必须是 0 到 3 的整数，当前 ${mix.sfx.pipeline_delay_frames}`);
    }
  }

  if (typeof mix.master_gain_db !== 'number' || !Number.isFinite(mix.master_gain_db) || mix.master_gain_db <= 0 || mix.master_gain_db > 18) {
    fail(`master_gain_db 必须在 0 到 18 之间，当前 ${mix.master_gain_db}`);
  }
}

const parseJsonBlock = (text) => {
  const start = text.lastIndexOf('{');
  const end = text.lastIndexOf('}');
  if (start === -1 || end === -1 || end <= start) {
    return null;
  }
  try {
    return JSON.parse(text.slice(start, end + 1));
  } catch {
    return null;
  }
};

const run = (command, args, label, { binary = false, cwd = undefined } = {}) => {
  const result = spawnSync(command, args, { cwd, maxBuffer: 512 * 1024 * 1024 });
  if (result.error) {
    fail(`${label}失败：${result.error.message}`);
    return null;
  }
  const stderr = (result.stderr ?? Buffer.alloc(0)).toString('utf8');
  if (result.status !== 0) {
    fail(`${label}失败，退出码 ${result.status}：${stderr.trim().split('\n').slice(-3).join(' ')}`);
    return null;
  }
  return {
    stdout: binary ? result.stdout : result.stdout.toString('utf8'),
    stderr,
  };
};

const measurePeakOffset = (path, label) => {
  const result = run(
    'ffmpeg',
    ['-v', 'error', '-i', path, '-f', 's16le', '-ac', '1', '-ar', String(SAMPLE_RATE), '-'],
    `${label} 解码`,
    { binary: true },
  );
  if (!result) {
    return null;
  }
  const bytes = result.stdout;
  const window = Math.round(SAMPLE_RATE * 0.005);
  let best = 0;
  let bestEnergy = -1;
  for (let offset = 0; offset + window * 2 <= bytes.length; offset += window * 2) {
    let energy = 0;
    for (let i = 0; i < window; i += 1) {
      const value = bytes.readInt16LE(offset + i * 2) / 32768;
      energy += value * value;
    }
    if (energy > bestEnergy) {
      bestEnergy = energy;
      best = offset / 2;
    }
  }
  return (best / SAMPLE_RATE) * FPS;
};

const decodeMono = (path, label, filter = null) => {
  const args = [
    '-v',
    'error',
    '-i',
    path,
    ...(filter ? ['-af', filter] : []),
    '-f',
    's16le',
    '-ac',
    '1',
    '-ar',
    String(SAMPLE_RATE),
    '-',
  ];
  const result = run('ffmpeg', args, `${label} 解码`, { binary: true });
  if (!result) {
    return null;
  }
  const bytes = result.stdout;
  const samples = new Float32Array(Math.floor(bytes.length / 2));
  for (let i = 0; i < samples.length; i += 1) {
    samples[i] = bytes.readInt16LE(i * 2) / 32768;
  }
  return samples;
};

const ENVELOPE_SAMPLES = 160;
const ENVELOPE_PER_FRAME = FRAME_SAMPLES / ENVELOPE_SAMPLES;

const envelopeOf = (samples) => {
  const count = Math.floor(samples.length / ENVELOPE_SAMPLES);
  const output = new Float32Array(count);
  for (let index = 0; index < count; index += 1) {
    let energy = 0;
    const start = index * ENVELOPE_SAMPLES;
    for (let i = 0; i < ENVELOPE_SAMPLES; i += 1) {
      const value = samples[start + i];
      energy += value * value;
    }
    output[index] = Math.sqrt(energy / ENVELOPE_SAMPLES);
  }
  return output;
};

const pearson = (a, aStart, b, bStart, length) => {
  let sumA = 0;
  let sumB = 0;
  let sumAA = 0;
  let sumBB = 0;
  let sumAB = 0;
  for (let i = 0; i < length; i += 1) {
    const av = a[aStart + i];
    const bv = b[bStart + i];
    sumA += av;
    sumB += bv;
    sumAA += av * av;
    sumBB += bv * bv;
    sumAB += av * bv;
  }
  const count = length;
  const numerator = count * sumAB - sumA * sumB;
  const denominator = Math.sqrt((count * sumAA - sumA * sumA) * (count * sumBB - sumB * sumB));
  return denominator === 0 ? 0 : numerator / denominator;
};

const checkAlignment = (alignmentSamples, label) => {
  if (!mix?.sfx?.peak_offsets_frames) {
    return;
  }
  const alignmentEnvelope = envelopeOf(alignmentSamples);
  const delay = mix.sfx.pipeline_delay_frames ?? 0;
  for (const item of sfxItems) {
    const offset = mix.sfx.peak_offsets_frames[item.id];
    if (!Number.isInteger(offset) || offset < 0) {
      continue;
    }
    const path = join(root, item.file);
    if (!existsSync(path)) {
      fail(`音效 ${item.id} 的文件不存在：${item.file}`);
      continue;
    }
    const measured = measurePeakOffset(path, `音效 ${item.id}`);
    if (measured === null) {
      continue;
    }
    if (Math.abs(measured - offset) > 1) {
      fail(`音效 ${item.id} 的峰值偏移与音频文件不符：计划 ${offset} 帧，实测 ${measured.toFixed(2)} 帧`);
      continue;
    }
    const shot = shots.get(item.shot_id);
    if (!shot) {
      continue;
    }
    const pinFrame = shot.start + item.frame;
    const sourceSamples = decodeMono(path, `音效 ${item.id}`);
    if (!sourceSamples) {
      continue;
    }
    const sourceEnvelope = envelopeOf(sourceSamples);
    let peakIndex = 0;
    for (let index = 1; index < sourceEnvelope.length; index += 1) {
      if (sourceEnvelope[index] > sourceEnvelope[peakIndex]) {
        peakIndex = index;
      }
    }
    const windowStart = Math.max(0, peakIndex - Math.round(0.5 * ENVELOPE_PER_FRAME));
    const windowEnd = Math.min(
      sourceEnvelope.length,
      peakIndex + Math.round(2.5 * ENVELOPE_PER_FRAME),
    );
    const windowLength = windowEnd - windowStart;
    if (windowLength < 8) {
      fail(`音效 ${item.id} 的可比对窗口太短`);
      continue;
    }
    const expectedIndex =
      Math.round((pinFrame - offset - delay) * ENVELOPE_PER_FRAME) + windowStart;
    const searchSamples = SEARCH_LAG_FRAMES * ENVELOPE_PER_FRAME;
    if (
      expectedIndex - searchSamples < 0 ||
      expectedIndex + searchSamples + windowLength > alignmentEnvelope.length
    ) {
      fail(`音效 ${item.id} 的比对窗口超出${label}音轨`);
      continue;
    }
    const sourceWindow = sourceEnvelope.subarray(windowStart, windowEnd);
    let bestLag = 0;
    let bestScore = -1;
    for (let lag = -searchSamples; lag <= searchSamples; lag += 1) {
      const score = pearson(sourceWindow, 0, alignmentEnvelope, expectedIndex + lag, windowLength);
      if (score > bestScore) {
        bestScore = score;
        bestLag = lag;
      }
    }
    const lagFrames = bestLag / ENVELOPE_PER_FRAME;
    const deviation = lagFrames - delay;
    if (bestScore < 0.4) {
      fail(`音效 ${item.id} 在${label}里的峰值对齐无法确认：最佳相关系数 ${bestScore.toFixed(3)}`);
    } else if (Math.abs(deviation) > MAX_ALIGNMENT_LAG_FRAMES) {
      fail(
        `音效 ${item.id} 的峰值偏差 ${deviation.toFixed(2)} 帧，超过 ${MAX_ALIGNMENT_LAG_FRAMES} 帧（相关系数 ${bestScore.toFixed(3)}）`,
      );
    }
  }
};

const hashOutput = (path, label) => {
  const video = run('ffmpeg', ['-v', 'error', '-i', path, '-map', '0:v:0', '-f', 'md5', '-'], `${label} 视频哈希`);
  const audio = run(
    'ffmpeg',
    ['-v', 'error', '-i', path, '-map', '0:a:0', '-f', 's16le', '-ar', String(SAMPLE_RATE), '-ac', '2', '-'],
    `${label} 音频哈希`,
    { binary: true },
  );
  if (!video || !audio) {
    return null;
  }
  return {
    frames: video.stdout.trim().split('=').pop(),
    pcm: createHash('sha256').update(audio.stdout).digest('hex'),
  };
};

if (!planOnly) {
  if (!existsSync(file)) {
    fail(`成片不存在：${file}`);
  } else {
    const probe = run(
      'ffprobe',
      ['-v', 'error', '-show_streams', '-show_format', '-of', 'json', file],
      'ffprobe',
    );
    if (probe) {
      let data = null;
      try {
        data = JSON.parse(probe.stdout);
      } catch (error) {
        fail(`ffprobe 输出不是 JSON：${error.message}`);
      }
      if (data) {
        const video = data.streams.find((stream) => stream.codec_type === 'video');
        const audio = data.streams.find((stream) => stream.codec_type === 'audio');
        if (!video) {
          fail('成片缺少视频流');
        } else if (video.codec_name !== 'h264') {
          fail(`视频流编码应为 h264，当前 ${video.codec_name}`);
        }
        if (!audio) {
          fail('成片缺少音频流');
        } else {
          if (audio.codec_name !== 'aac') {
            fail(`音频流编码应为 aac，当前 ${audio.codec_name}`);
          }
          if (audio.sample_rate !== String(SAMPLE_RATE)) {
            fail(`音频采样率应为 ${SAMPLE_RATE}，当前 ${audio.sample_rate}`);
          }
          if (audio.channels !== 2) {
            fail(`音频声道应为双声道，当前 ${audio.channels}`);
          }
        }
        const duration = Number(data.format?.duration);
        if (!Number.isFinite(duration) || Math.abs(duration - totalFrames / FPS) > 0.5) {
          fail(`成片时长应为 ${(totalFrames / FPS).toFixed(2)} 秒，当前 ${data.format?.duration}`);
        }
      }
    }

    const loudness = run(
      'ffmpeg',
      ['-hide_banner', '-nostats', '-i', file, '-af', 'loudnorm=print_format=json', '-f', 'null', '-'],
      '响度测量',
    );
    if (loudness) {
      const data = parseJsonBlock(loudness.stderr);
      if (!data) {
        fail('响度测量没有输出可解析的 JSON');
      } else {
        const integrated = Number(data.input_i);
        const truePeak = Number(data.input_tp);
        if (!Number.isFinite(integrated) || integrated < -16 || integrated > -12) {
          fail(`整片响度应在 -16 到 -12 LUFS，当前 ${data.input_i} LUFS`);
        }
        if (!Number.isFinite(truePeak) || truePeak > -1) {
          fail(`真峰值应不高于 -1 dBTP，当前 ${data.input_tp} dBTP`);
        }
      }
    }

    const silence = run(
      'ffmpeg',
      [
        '-hide_banner',
        '-nostats',
        '-i',
        file,
        '-af',
        `silencedetect=noise=-60dB:d=${SILENCE_SECONDS}`,
        '-f',
        'null',
        '-',
      ],
      '静音检测',
    );
    if (silence) {
      const starts = [...silence.stderr.matchAll(/silence_start: ([\d.]+)/g)].map((match) => Number(match[1]));
      for (const start of starts) {
        fail(`成片存在超过 ${SILENCE_SECONDS} 秒的静音，起点 ${start.toFixed(2)} 秒`);
      }
    }

    let alignmentPath = alignmentFile;
    if (renderAlignment && !alignmentPath) {
      alignmentPath = join(root, 'out/alignment.wav');
      run(
        process.execPath,
        [
          join(root, 'node_modules/@remotion/cli/remotion-cli.js'),
          'render',
          'src/index.ts',
          'Promo',
          alignmentPath,
          '--codec=wav',
          '--audio-codec=pcm-16',
          '--props',
          JSON.stringify({ muteBgm: true }),
          '--concurrency',
          '1',
        ],
        '对齐参考渲染',
        { cwd: root },
      );
    }
    if (alignmentPath) {
      if (!existsSync(alignmentPath)) {
        fail(`对齐参考不存在：${alignmentPath}`);
      } else {
        const alignmentSamples = decodeMono(alignmentPath, '对齐参考音轨');
        if (alignmentSamples) {
          checkAlignment(alignmentSamples, '对齐参考');
        }
      }
    } else {
      console.warn('提醒：未传 --alignment 或 --alignment-file，跳过音效峰值对齐核对');
    }

    if (reference) {
      if (!existsSync(reference)) {
        fail(`对比成片不存在：${reference}`);
      } else {
        const first = hashOutput(file, '本次成片');
        const second = hashOutput(reference, '对比成片');
        if (first && second) {
          if (first.frames !== second.frames) {
            fail(`两次渲染的视频帧哈希不一致：${first.frames} 对 ${second.frames}`);
          }
          if (first.pcm !== second.pcm) {
            fail(`两次渲染的音频 PCM 哈希不一致：${first.pcm} 对 ${second.pcm}`);
          }
        }
      }
    }
  }
}

if (errors.length > 0) {
  console.error(`混音校验失败（${errors.length} 项）：`);
  for (const error of errors) {
    console.error(`- ${error}`);
  }
  process.exit(1);
}

if (planOnly) {
  console.log(
    `混音计划校验通过：${sfxItems.length} 个音效，${mix.bgm.segments.length} 段 BGM，母带增益 ${mix.master_gain_db} dB`,
  );
} else {
  const alignmentNote = alignmentFile || renderAlignment ? '，音效峰值对齐通过' : '，未核对音效峰值对齐';
  console.log(
    `混音校验通过：${sfxItems.length} 个音效，${mix.bgm.segments.length} 段 BGM，${(totalFrames / FPS).toFixed(2)} 秒，AAC 48 kHz 双声道${alignmentNote}${reference ? '，两次渲染哈希一致' : ''}`,
  );
}
