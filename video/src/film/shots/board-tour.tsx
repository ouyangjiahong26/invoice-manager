import { AbsoluteFill, Img, interpolate, staticFile, useCurrentFrame } from 'remotion';
import { Caption } from '../components/caption';
import { captionOf } from '../copy';
import type { ShotProps } from '../types';

const BOARD = staticFile('captures/board-default/full.png');

/**
 * 看板主镜头：2.5D 相机从统计卡滑到表格首行，真实整页截图按页面坐标摆放。
 */
export const BoardTour: React.FC<ShotProps> = ({ durationInFrames }) => {
  const frame = useCurrentFrame();
  const zoomIn = interpolate(frame, [0, 90], [1.34, 1.24], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const panDown = interpolate(frame, [0, durationInFrames], [-10, -430], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const zoomOut = interpolate(frame, [durationInFrames - 80, durationInFrames], [1.24, 1.1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  return (
    <AbsoluteFill style={{ backgroundColor: '#ffffff', overflow: 'hidden' }}>
      <Img
        src={BOARD}
        style={{
          position: 'absolute',
          top: 0,
          left: 0,
          width: 1920 * zoomIn,
          transformOrigin: 'top center',
          transform: `translateY(${panDown}px) scale(${zoomOut / zoomIn})`,
        }}
      />
      <AbsoluteFill
        style={{
          background: 'linear-gradient(180deg, rgba(255,255,255,0) 55%, rgba(255,255,255,0.92) 100%)',
        }}
      />
      <Caption text={captionOf('board-tour')} />
    </AbsoluteFill>
  );
};
