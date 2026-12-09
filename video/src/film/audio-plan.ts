import manifest from '../../audio/manifest.json';
import mix from '../../audio/mix.json';
import plan from './plan.json';

export const FILM_FPS = plan.fps;
export const FILM_FRAMES = plan.shots.reduce((sum, shot) => sum + shot.durationInFrames, 0);

type ManifestItem = {
  id: string;
  role: 'bgm' | 'sfx';
  file: string;
  duration_seconds: number;
  shot_id: string;
  frame: number;
  volume: number;
};

type BgmSegment = {
  shot_id: string;
  in_frame: number;
  out_frame: number;
  volume: number;
};

const items = manifest.items as ManifestItem[];
const shotStarts = new Map<string, number>();
let cursor = 0;
for (const shot of plan.shots) {
  shotStarts.set(shot.id, cursor);
  cursor += shot.durationInFrames;
}

const publicFile = (file: string): string => file.replace(/^public\//, '');
const clamp01 = (value: number): number => Math.min(1, Math.max(0, value));

const bgmItem = items.find((item) => item.role === 'bgm' && item.id === mix.bgm.id);
if (!bgmItem) {
  throw new Error(`音频清单缺少 BGM：${mix.bgm.id}`);
}

export const BGM_TRACK = {
  id: bgmItem.id,
  file: publicFile(bgmItem.file),
};

export const BGM_SEGMENTS: BgmSegment[] = mix.bgm.segments;

export const BGM_IN_FRAME = mix.bgm.in_frame;
export const BGM_OUT_FRAME = mix.bgm.out_frame;
export const BGM_FADE_IN_FRAMES = mix.bgm.fade_in_frames;
export const BGM_FADE_OUT_FRAMES = mix.bgm.fade_out_frames;
export const BGM_RAMP_FRAMES = mix.bgm.ramp_frames;

const peakOffsets: Record<string, number> = mix.sfx.peak_offsets_frames ?? {};
const pipelineDelay: number = mix.sfx.pipeline_delay_frames ?? 0;
const tailFadeFrames: number = mix.sfx.tail_fade_frames;
if (!Number.isInteger(tailFadeFrames) || tailFadeFrames < 0) {
  throw new Error(`混音计划缺少合法的 tail_fade_frames：${String(tailFadeFrames)}`);
}

export type SfxCue = {
  id: string;
  file: string;
  /** 音效文件起播的绝对帧。 */
  startFrame: number;
  /** 音源能量峰落在的绝对帧，即清单钉帧。 */
  pinFrame: number;
  /** 实际写入成片的帧数，超出片尾时截断。 */
  durationInFrames: number;
  volume: number;
  /** 片尾截断时最后淡出的帧数。 */
  fadeOutFrames: number;
};

export const SFX_CUES: SfxCue[] = items
  .filter((item) => item.role === 'sfx')
  .map((item) => {
    const shotStart = shotStarts.get(item.shot_id);
    if (shotStart === undefined) {
      throw new Error(`音效 ${item.id} 的镜头不在时间线里：${item.shot_id}`);
    }
    const offset = peakOffsets[item.id];
    if (!Number.isInteger(offset) || offset < 0) {
      throw new Error(`音效 ${item.id} 缺少合法的峰值偏移：${String(offset)}`);
    }
    const pinFrame = shotStart + item.frame;
    const startFrame = pinFrame - offset - pipelineDelay;
    if (startFrame < 0) {
      throw new Error(`音效 ${item.id} 的起播帧早于片头：${startFrame}`);
    }
    const sourceFrames = Math.ceil(item.duration_seconds * FILM_FPS);
    const durationInFrames = Math.min(sourceFrames, FILM_FRAMES - startFrame);
    const fadeOutFrames =
      durationInFrames < sourceFrames ? Math.min(tailFadeFrames, durationInFrames) : 0;
    return {
      id: item.id,
      file: publicFile(item.file),
      startFrame,
      pinFrame,
      durationInFrames,
      volume: item.volume,
      fadeOutFrames,
    };
  });

const segmentIndexAt = (frame: number): number => {
  for (let index = BGM_SEGMENTS.length - 1; index >= 0; index -= 1) {
    if (frame >= BGM_SEGMENTS[index].in_frame) {
      return index;
    }
  }
  return 0;
};

/** BGM 音量包络：按镜头段落取值，段首平滑过渡，片头片尾淡入淡出。 */
export const bgmVolumeAt = (frame: number): number => {
  if (frame < BGM_IN_FRAME || frame >= BGM_OUT_FRAME) {
    return 0;
  }
  const index = segmentIndexAt(frame);
  const segment = BGM_SEGMENTS[index];
  const previous = index > 0 ? BGM_SEGMENTS[index - 1] : segment;
  const ramp = BGM_RAMP_FRAMES > 0 ? clamp01((frame - segment.in_frame) / BGM_RAMP_FRAMES) : 1;
  const target = previous.volume + (segment.volume - previous.volume) * ramp;
  const fadeIn = BGM_FADE_IN_FRAMES > 0 ? clamp01((frame - BGM_IN_FRAME) / BGM_FADE_IN_FRAMES) : 1;
  const fadeOut =
    BGM_FADE_OUT_FRAMES > 0 ? clamp01((BGM_OUT_FRAME - frame) / BGM_FADE_OUT_FRAMES) : 1;
  return clamp01(target * fadeIn * fadeOut);
};

/** 音效音量：正常播放，片尾被截断时在最后若干帧内淡出，避免硬切。 */
export const sfxVolumeAt = (cue: SfxCue, localFrame: number): number => {
  if (cue.fadeOutFrames === 0) {
    return cue.volume;
  }
  const remaining = cue.durationInFrames - localFrame;
  return cue.volume * clamp01(remaining / cue.fadeOutFrames);
};
