import type { FC } from 'react';
import { Audio, Sequence, staticFile } from 'remotion';
import { BGM_TRACK, SFX_CUES, bgmVolumeAt, sfxVolumeAt } from './audio-plan';

/** 全片音轨：BGM 贯穿全片，音效按清单峰值偏移前移到钉帧。 */
export const FilmAudio: FC<{ muteBgm?: boolean }> = ({ muteBgm = false }) => {
  return (
    <>
      {muteBgm ? null : (
        <Audio src={staticFile(BGM_TRACK.file)} volume={(frame) => bgmVolumeAt(frame)} />
      )}
      {SFX_CUES.map((cue) => (
        <Sequence
          key={cue.id}
          from={cue.startFrame}
          durationInFrames={cue.durationInFrames}
          name={`sfx:${cue.id}`}
        >
          <Audio src={staticFile(cue.file)} volume={(frame) => sfxVolumeAt(cue, frame)} />
        </Sequence>
      ))}
    </>
  );
};
