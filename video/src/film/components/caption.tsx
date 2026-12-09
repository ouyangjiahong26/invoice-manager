import type { FC } from 'react';
import { AbsoluteFill, interpolate, useCurrentFrame } from 'remotion';
import { FONT_FAMILY } from '../fonts';
import { useProductFont } from '../hooks';

/** 底部通栏字幕：86% 不透明的片底色铺满画面宽度，文字居中，底边距 96 px。 */
export const Caption: FC<{ text?: string | null }> = ({ text }) => {
  const frame = useCurrentFrame();
  useProductFont();
  if (!text) {
    return null;
  }
  const opacity = interpolate(frame, [2, 10], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  return (
    <AbsoluteFill style={{ justifyContent: 'flex-end' }}>
      <div
        style={{
          position: 'absolute',
          left: 0,
          right: 0,
          bottom: 96,
          padding: '20px 0',
          textAlign: 'center',
          backgroundColor: 'rgba(255, 255, 255, 0.86)',
          color: '#18181b',
          fontFamily: `${FONT_FAMILY}, sans-serif`,
          fontSize: 32,
          lineHeight: 1.5,
          letterSpacing: 0.64,
          opacity,
        }}
      >
        {text}
      </div>
    </AbsoluteFill>
  );
};
