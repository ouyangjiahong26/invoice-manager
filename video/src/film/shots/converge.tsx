import type { FC } from 'react';
import { AbsoluteFill, Easing, Img, interpolate, staticFile, useCurrentFrame } from 'remotion';
import { Caption } from '../components/caption';
import { captionOf } from '../copy';
import { FONT_FAMILY } from '../fonts';
import { useProductFont } from '../hooks';
import type { ShotProps } from '../types';

const LIST = staticFile('captures/batch-paired/group-list.png');

const CARD_LEFT = 880;
const CARD_TOP = 280;
const CARD_W = 898;
const CARD_H = 391;

type Source = {
  label: string;
  color: string;
  start: { x: number; y: number };
  end: { x: number; y: number };
};

const SOURCES: Source[] = [
  { label: '发票', color: '#047857', start: { x: 320, y: 350 }, end: { x: CARD_LEFT, y: 350 } },
  { label: '支付记录', color: '#1d4ed8', start: { x: 320, y: 490 }, end: { x: CARD_LEFT, y: 395 } },
  { label: '退款记录', color: '#b45309', start: { x: 320, y: 630 }, end: { x: CARD_LEFT, y: 440 } },
];

/**
 * 配对汇聚：发票、支付、退款三条来源沿贝塞尔曲线汇入同一张真实的配对组卡。
 * 卡是组列表里的第 2 组，恰好含三类附件。
 */
export const Converge: FC<ShotProps> = () => {
  const frame = useCurrentFrame();
  useProductFont();

  const cardOpacity = interpolate(frame, [0, 12], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const flash = interpolate(frame, [64, 72, 86], [0, 1, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  return (
    <AbsoluteFill style={{ backgroundColor: '#ffffff', overflow: 'hidden' }}>
      <div
        style={{
          position: 'absolute',
          left: CARD_LEFT,
          top: CARD_TOP,
          width: CARD_W,
          height: CARD_H,
          opacity: cardOpacity,
          filter: 'drop-shadow(0 16px 40px rgba(24, 24, 27, 0.16))',
          overflow: 'hidden',
          borderRadius: 10,
        }}
      >
        <Img
          src={LIST}
          style={{
            position: 'absolute',
            left: 0,
            top: -347,
            width: 898,
            height: 1890,
            maxWidth: 'none',
            display: 'block',
          }}
        />
        <div
          style={{
            position: 'absolute',
            inset: 0,
            border: '2px solid #047857',
            borderRadius: 10,
            opacity: flash,
          }}
        />
      </div>

      <svg width={1920} height={1080} style={{ position: 'absolute', inset: 0 }}>
        {SOURCES.map((source, index) => {
          const draw = interpolate(frame, [2 + index * 5, 26 + index * 5], [0, 1], {
            extrapolateLeft: 'clamp',
            extrapolateRight: 'clamp',
            easing: Easing.out(Easing.quad),
          });
          const path = `M ${source.start.x} ${source.start.y} C 560 ${source.start.y} 700 ${source.end.y} ${source.end.x} ${source.end.y}`;
          return (
            <path
              key={source.label}
              d={path}
              fill="none"
              stroke={source.color}
              strokeWidth={1.5}
              strokeDasharray="1"
              strokeDashoffset={1 - draw}
              pathLength={1}
              opacity={0.7}
            />
          );
        })}
      </svg>

      {SOURCES.map((source, index) => {
        const travel = interpolate(frame, [24 + index * 5, 62 + index * 5], [0, 1], {
          extrapolateLeft: 'clamp',
          extrapolateRight: 'clamp',
          easing: Easing.inOut(Easing.cubic),
        });
        const appear = interpolate(frame, [4 + index * 5, 12 + index * 5], [0, 1], {
          extrapolateLeft: 'clamp',
          extrapolateRight: 'clamp',
        });
        const shrink = 1 - travel * 0.62;
        const fade = 1 - interpolate(travel, [0.86, 1], [0, 1], {
          extrapolateLeft: 'clamp',
          extrapolateRight: 'clamp',
        });
        const remain = 1 - travel;
        const x =
          remain ** 3 * source.start.x +
          3 * remain ** 2 * travel * 560 +
          3 * remain * travel ** 2 * 700 +
          travel ** 3 * source.end.x;
        const y =
          remain ** 3 * source.start.y +
          3 * remain ** 2 * travel * source.start.y +
          3 * remain * travel ** 2 * source.end.y +
          travel ** 3 * source.end.y;
        return (
          <div
            key={source.label}
            style={{
              position: 'absolute',
              left: x - 82,
              top: y - 28,
              width: 164,
              height: 56,
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              gap: 8,
              borderRadius: 10,
              border: '1px solid #e4e4e7',
              backgroundColor: '#ffffff',
              boxShadow: '0 16px 40px rgba(24, 24, 27, 0.16)',
              fontFamily: `${FONT_FAMILY}, sans-serif`,
              fontSize: 22,
              letterSpacing: 0.44,
              color: '#18181b',
              opacity: appear * fade,
              transform: `scale(${shrink})`,
            }}
          >
            <span style={{ width: 8, height: 8, borderRadius: 999, backgroundColor: source.color }} />
            {source.label}
          </div>
        );
      })}

      <Caption text={captionOf('converge')} />
    </AbsoluteFill>
  );
};
