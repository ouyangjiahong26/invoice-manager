import type { FC } from 'react';
import { AbsoluteFill, Easing, interpolate, staticFile, useCurrentFrame } from 'remotion';
import { Caption } from '../components/caption';
import { FocusRing } from '../components/focus-ring';
import { PageCamera } from '../components/page-camera';
import { captionOf } from '../copy';
import { FONT_FAMILY } from '../fonts';
import { useProductFont } from '../hooks';
import type { ShotProps } from '../types';

const MODAL = staticFile('captures/board-review/modal.png');

const CARD = { x: 581, y: 388, w: 438, h: 224 };
const COMMENT = { x: 599, y: 463, w: 402, h: 76 };

/**
 * 行内审核：焦点落在批语输入框，确认后已通过徽标弹出。
 * 弹窗、条目上下文与批语都来自真实截图。
 */
export const Review: FC<ShotProps> = ({ durationInFrames }) => {
  const frame = useCurrentFrame();
  useProductFont();

  const scale = interpolate(frame, [0, durationInFrames], [1.5, 1.54], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const focus = { x: CARD.x + CARD.w / 2, y: CARD.y + CARD.h / 2 };
  const commentRing = interpolate(frame, [10, 22, 40, 50], [0, 1, 1, 0.85], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const approved = interpolate(frame, [66, 78], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.out(Easing.cubic),
  });
  const approvedSlide = interpolate(frame, [66, 78], [-16, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.out(Easing.cubic),
  });

  return (
    <AbsoluteFill style={{ backgroundColor: '#ffffff', overflow: 'hidden' }}>
      <PageCamera src={MODAL} focus={focus} scale={scale}>
        <FocusRing box={COMMENT} padding={6} opacity={commentRing} radius={8} />
        <div
          style={{
            position: 'absolute',
            left: CARD.x + CARD.w - 152,
            top: CARD.y + 10,
            display: 'flex',
            alignItems: 'center',
            gap: 6,
            padding: '4px 12px',
            borderRadius: 999,
            border: '1px solid #a7f3d0',
            backgroundColor: '#ecfdf5',
            color: '#047857',
            fontFamily: `${FONT_FAMILY}, sans-serif`,
            fontSize: 18,
            lineHeight: 1.4,
            opacity: approved,
            transform: `translateX(${approvedSlide}px)`,
          }}
        >
          <svg width={14} height={14} viewBox="0 0 14 14" fill="none">
            <path d="M2 7.5L5.5 11L12 3.5" stroke="#047857" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round" />
          </svg>
          已通过
        </div>
      </PageCamera>
      <Caption text={captionOf('review')} />
    </AbsoluteFill>
  );
};
