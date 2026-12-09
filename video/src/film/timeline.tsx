import type { FC } from 'react';
import { AbsoluteFill, Series } from 'remotion';
import { FilmAudio } from './audio';
import plan from './plan.json';
import { AgentLog } from './shots/agent-log';
import { BoardTour } from './shots/board-tour';
import { Converge } from './shots/converge';
import { Export } from './shots/export';
import { Filter } from './shots/filter';
import { GroupsEmbed } from './shots/groups-embed';
import { OpenMask } from './shots/open-mask';
import { Outro } from './shots/outro';
import { Recognize } from './shots/recognize';
import { Review } from './shots/review';
import { Settle } from './shots/settle';
import { Stamp } from './shots/stamp';
import { SubmitConfirm } from './shots/submit-confirm';
import { Tagline } from './shots/tagline';
import { UploadDeal } from './shots/upload-deal';
import type { FilmProps, ShotProps } from './types';

/** 镜头id到组件。plan.json 里的每个 id 必须在这里有实现，缺一个渲染即失败。 */
const COMPONENTS: Record<string, FC<ShotProps>> = {
  'open-mask': OpenMask,
  'board-tour': BoardTour,
  'upload-deal': UploadDeal,
  recognize: Recognize,
  converge: Converge,
  'groups-embed': GroupsEmbed,
  'agent-log': AgentLog,
  'submit-confirm': SubmitConfirm,
  filter: Filter,
  review: Review,
  settle: Settle,
  export: Export,
  stamp: Stamp,
  tagline: Tagline,
  outro: Outro,
};

export const FILM_FPS = plan.fps;
export const FILM_WIDTH = plan.width;
export const FILM_HEIGHT = plan.height;

export const TOTAL_FRAMES = plan.shots.reduce((sum, shot) => sum + shot.durationInFrames, 0);

export const Film: FC<FilmProps> = ({ muteBgm = false }) => {
  return (
    <AbsoluteFill>
      <Series>
        {plan.shots.map((shot) => {
          const Component = COMPONENTS[shot.id];
          if (!Component) {
            throw new Error(`镜头缺少组件：${shot.id}`);
          }
          return (
            <Series.Sequence key={shot.id} durationInFrames={shot.durationInFrames}>
              <Component durationInFrames={shot.durationInFrames} />
            </Series.Sequence>
          );
        })}
      </Series>
      <FilmAudio muteBgm={muteBgm} />
    </AbsoluteFill>
  );
};
