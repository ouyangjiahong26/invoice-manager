import type { FC } from 'react';
import { Composition } from 'remotion';
import { Film, FILM_FPS, FILM_HEIGHT, FILM_WIDTH, TOTAL_FRAMES } from './film/timeline';

export const Root: FC = () => {
  return (
    <Composition
      id="Promo"
      component={Film}
      defaultProps={{ muteBgm: false }}
      durationInFrames={TOTAL_FRAMES}
      fps={FILM_FPS}
      width={FILM_WIDTH}
      height={FILM_HEIGHT}
    />
  );
};
