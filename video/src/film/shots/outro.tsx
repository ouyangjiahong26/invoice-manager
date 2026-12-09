import { AbsoluteFill, interpolate, useCurrentFrame } from 'remotion';
import { BRAND } from '../copy';
import { FONT_FAMILY } from '../fonts';
import { useProductFont } from '../hooks';
import type { ShotProps } from '../types';

/**
 * 收尾：浅灰底上铺 48 px 网格，字标压定后淡出。
 */
export const Outro: React.FC<ShotProps> = ({ durationInFrames }) => {
  const frame = useCurrentFrame();
  useProductFont();

  const backdropIn = interpolate(frame, [0, 40], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const backdropOut = interpolate(frame, [durationInFrames - 40, durationInFrames], [1, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const markScale = interpolate(frame, [0, 40], [1.06, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const opacity = interpolate(frame, [0, 16, durationInFrames - 24, durationInFrames], [0, 1, 1, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  return (
    <AbsoluteFill style={{ backgroundColor: '#ffffff' }}>
      <AbsoluteFill style={{ opacity: backdropIn * backdropOut, backgroundColor: '#f4f4f5' }}>
        <AbsoluteFill
          style={{
            backgroundImage:
              'linear-gradient(to right, #e4e4e7 1px, transparent 1px), linear-gradient(to bottom, #e4e4e7 1px, transparent 1px)',
            backgroundSize: '48px 48px',
          }}
        />
      </AbsoluteFill>
      <AbsoluteFill
        style={{
          justifyContent: 'center',
          alignItems: 'center',
          fontFamily: `${FONT_FAMILY}, sans-serif`,
          opacity,
          transform: `scale(${markScale})`,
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
