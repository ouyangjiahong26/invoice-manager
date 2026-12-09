import type { FC } from 'react';
import { AbsoluteFill, Easing, interpolate, useCurrentFrame } from 'remotion';
import { BRAND } from '../copy';
import { FONT_FAMILY } from '../fonts';
import { useProductFont } from '../hooks';
import type { ShotProps } from '../types';

/**
 * 标语：极淡的表格网格上，标语由模糊滑入并落定。
 */
export const Tagline: FC<ShotProps> = ({ durationInFrames }) => {
  const frame = useCurrentFrame();
  useProductFont();

  const grid = interpolate(frame, [0, 24], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const rise = interpolate(frame, [0, 34], [28, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.out(Easing.cubic),
  });
  const blur = interpolate(frame, [0, 30], [14, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.out(Easing.cubic),
  });
  const opacity = interpolate(frame, [0, 24], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const hold = interpolate(frame, [34, durationInFrames], [1, 1.015], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  return (
    <AbsoluteFill style={{ backgroundColor: '#ffffff', overflow: 'hidden' }}>
      <AbsoluteFill style={{ opacity: grid * 0.55, backgroundColor: '#f4f4f5' }}>
        <AbsoluteFill
          style={{
            backgroundImage:
              'linear-gradient(to right, #e4e4e7 1px, transparent 1px), linear-gradient(to bottom, #e4e4e7 1px, transparent 1px)',
            backgroundSize: '48px 48px',
          }}
        />
      </AbsoluteFill>
      <AbsoluteFill style={{ justifyContent: 'center', alignItems: 'center' }}>
        <div
          style={{
            fontFamily: `${FONT_FAMILY}, sans-serif`,
            fontSize: 88,
            lineHeight: 1.2,
            letterSpacing: -1.76,
            color: '#18181b',
            opacity,
            filter: `blur(${blur}px)`,
            transform: `translateY(${rise}px) scale(${hold})`,
          }}
        >
          {BRAND.tagline}
        </div>
      </AbsoluteFill>
    </AbsoluteFill>
  );
};
