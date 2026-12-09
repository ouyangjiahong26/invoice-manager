import { AbsoluteFill, Img, interpolate, staticFile, useCurrentFrame } from 'remotion';
import { BRAND } from '../copy';
import { FONT_FAMILY } from '../fonts';
import { useProductFont } from '../hooks';
import type { ShotProps } from '../types';

const BOARD = staticFile('captures/board-default/full.png');

/**
 * 品牌开场：字标浮现，随后让位给看板整页。
 */
export const OpenMask: React.FC<ShotProps> = ({ durationInFrames }) => {
  const frame = useCurrentFrame();
  useProductFont();

  const markIn = interpolate(frame, [0, 18], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const markOut = interpolate(frame, [durationInFrames - 70, durationInFrames - 30], [1, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const rise = interpolate(frame, [0, 26], [18, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const boardOpacity = interpolate(frame, [durationInFrames - 70, durationInFrames - 20], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const boardScale = interpolate(frame, [durationInFrames - 70, durationInFrames], [1.04, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  return (
    <AbsoluteFill style={{ backgroundColor: '#ffffff' }}>
      <AbsoluteFill style={{ opacity: boardOpacity, transform: `scale(${boardScale})` }}>
        <Img
          src={BOARD}
          style={{ width: '100%', height: '100%', objectFit: 'cover', objectPosition: 'top center' }}
        />
      </AbsoluteFill>
      <AbsoluteFill
        style={{
          justifyContent: 'center',
          alignItems: 'center',
          fontFamily: `${FONT_FAMILY}, sans-serif`,
          opacity: markIn * markOut,
          transform: `translateY(${rise}px)`,
        }}
      >
        <div style={{ color: '#18181b', fontSize: 132, lineHeight: 1.1, letterSpacing: -2.64 }}>
          {BRAND.name}
        </div>
        <div style={{ color: '#71717a', fontSize: 24, lineHeight: 1.5, letterSpacing: 0.96, marginTop: 10 }}>
          {BRAND.sub}
        </div>
      </AbsoluteFill>
    </AbsoluteFill>
  );
};
