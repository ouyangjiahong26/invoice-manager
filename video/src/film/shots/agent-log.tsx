import type { FC } from 'react';
import { AbsoluteFill, Img, interpolate, staticFile, useCurrentFrame } from 'remotion';
import { Caption } from '../components/caption';
import { captionOf } from '../copy';
import { FONT_FAMILY } from '../fonts';
import { useProductFont } from '../hooks';
import type { ShotProps } from '../types';

const LOG = staticFile('captures/batch-paired/ai-log.png');

const CARD_W = 300;
const CARD_H = 450;
const BASE_SCALE = 1.5;

/** 流程栏文字行与卡片底边的纵向位置，按条显影不切断字形。 */
const BANDS = [0, 76, 103, 131, 158, 186, 213, 241, 268, 296, 323, 351, 378, 406, 450];

/**
 * 配对智能体流程：流程栏逐条显影，像日志正在写出。
 * 显影完成后框住规则配对结论，强调成组与单边发票的计数。
 */
export const AgentLog: FC<ShotProps> = ({ durationInFrames }) => {
  const frame = useCurrentFrame();
  useProductFont();

  const progress = interpolate(frame, [4, 74], [0, BANDS.length - 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const scale = interpolate(frame, [0, durationInFrames], [BASE_SCALE, BASE_SCALE * 1.06], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const focus = interpolate(frame, [80, 88], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const revealedBottom = BANDS[Math.min(Math.floor(progress) + 1, BANDS.length - 1)];
  const caret = frame < 80 ? 0.4 + 0.6 * Math.abs(Math.sin(frame / 3)) : 0;

  return (
    <AbsoluteFill style={{ backgroundColor: '#ffffff', overflow: 'hidden' }}>
      <div
        style={{
          position: 'absolute',
          left: 1920 / 2,
          top: 540,
          transform: `translate(-50%, -50%) scale(${scale})`,
        }}
      >
        <div
          style={{
            position: 'relative',
            width: CARD_W,
            height: CARD_H,
          }}
        >
          <div
            style={{
              position: 'absolute',
              inset: 0,
              borderRadius: 12,
              backgroundColor: '#ffffff',
              boxShadow: '0 16px 40px rgba(24, 24, 27, 0.16)',
            }}
          />
          <div
            style={{
              position: 'absolute',
              inset: 0,
              clipPath: `inset(0 0 ${CARD_H - revealedBottom}px 0)`,
            }}
          >
            <Img
              src={LOG}
              style={{
                position: 'absolute',
                left: 0,
                top: 0,
                width: CARD_W,
                height: CARD_H,
                maxWidth: 'none',
                display: 'block',
              }}
            />
          </div>
        </div>
        <div
          style={{
            position: 'absolute',
            left: 0,
            top: revealedBottom,
            width: CARD_W,
            height: 3,
            backgroundColor: '#1d4ed8',
            opacity: caret,
          }}
        />
        <div
          style={{
            position: 'absolute',
            left: 8,
            top: 50,
            right: 8,
            height: 24,
            border: '2px solid #1d4ed8',
            borderRadius: 4,
            opacity: focus,
          }}
        />
        <div
          style={{
            position: 'absolute',
            left: 8,
            top: -34,
            padding: '3px 8px',
            borderRadius: 4,
            backgroundColor: '#1d4ed8',
            color: '#ffffff',
            fontFamily: `${FONT_FAMILY}, sans-serif`,
            fontSize: 18,
            lineHeight: 1.3,
            opacity: focus,
          }}
        >
          规则配对
        </div>
      </div>
      <Caption text={captionOf('agent-log')} />
    </AbsoluteFill>
  );
};
