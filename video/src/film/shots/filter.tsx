import type { FC } from 'react';
import { AbsoluteFill, Easing, interpolate, staticFile, useCurrentFrame } from 'remotion';
import { Caption } from '../components/caption';
import { FocusRing } from '../components/focus-ring';
import { PageCamera } from '../components/page-camera';
import { captionOf } from '../copy';
import type { ShotProps } from '../types';

const DEFAULT = staticFile('captures/board-default/full.png');
const FILTERED = staticFile('captures/board-filtered/full.png');

const SEARCH = { x: 996, y: 270, w: 176, h: 32 };
const TOTAL_CARD = { x: 1123, y: 145, w: 300, h: 90 };

/**
 * 筛选：关键词落到搜索框，表格收缩到筛选结果，相机收在统计卡上。
 * 筛选前后都用真实截图，数字变化来自页面本身，不另画数值。
 */
export const Filter: FC<ShotProps> = ({ durationInFrames }) => {
  const frame = useCurrentFrame();

  const focusX = interpolate(frame, [0, 20, 50, 80, durationInFrames], [1084, 1084, 900, 900, 906], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.inOut(Easing.cubic),
  });
  const focusY = interpolate(frame, [0, 20, 50, 80, durationInFrames], [286, 286, 250, 250, 246], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.inOut(Easing.cubic),
  });
  const scale = interpolate(frame, [0, 20, 50, 80, durationInFrames], [1.9, 1.9, 1.5, 1.5, 1.52], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.inOut(Easing.cubic),
  });

  const unfiltered = interpolate(frame, [18, 24], [1, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const filtered = interpolate(frame, [18, 24], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const searchRing = interpolate(frame, [22, 30, 44, 54], [0, 1, 1, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const totalRing = interpolate(frame, [66, 76, 96, 106], [0, 1, 1, 0.7], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  return (
    <AbsoluteFill style={{ backgroundColor: '#ffffff', overflow: 'hidden' }}>
      <AbsoluteFill style={{ opacity: unfiltered }}>
        <PageCamera src={DEFAULT} focus={{ x: focusX, y: focusY }} scale={scale} />
      </AbsoluteFill>
      <AbsoluteFill style={{ opacity: filtered }}>
        <PageCamera src={FILTERED} focus={{ x: focusX, y: focusY }} scale={scale}>
          <FocusRing box={SEARCH} padding={8} opacity={searchRing} radius={6} />
          <FocusRing box={TOTAL_CARD} padding={6} opacity={totalRing} radius={10} />
        </PageCamera>
      </AbsoluteFill>
      <Caption text={captionOf('filter')} />
    </AbsoluteFill>
  );
};
