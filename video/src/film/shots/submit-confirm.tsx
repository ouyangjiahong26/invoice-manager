import type { FC } from 'react';
import { AbsoluteFill, interpolate, spring, staticFile, useCurrentFrame, useVideoConfig } from 'remotion';
import { Caption } from '../components/caption';
import { FocusRing } from '../components/focus-ring';
import { PageCamera } from '../components/page-camera';
import { captionOf } from '../copy';
import type { ShotProps } from '../types';

const MODAL = staticFile('captures/batch-submit-confirm/modal.png');

/** 对话框在采集图里的位置，按对应元素的坐标表换算。 */
const CARD = { x: 580, y: 300, w: 440, h: 400 };
const TARGET_ROW = { x: 599, y: 569, w: 249, h: 19 };
const CONFIRM = { x: 820, y: 647, w: 181, h: 34 };

/**
 * 提交确认：勾选目标批次后按下确认，按钮回弹并给出提交结果。
 * 对话框、金额与条数全部来自真实页面截图，只叠加焦点与完成的动效。
 */
export const SubmitConfirm: FC<ShotProps> = ({ durationInFrames }) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();

  const scale = interpolate(frame, [0, durationInFrames], [1.5, 1.54], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const focus = { x: CARD.x + CARD.w / 2, y: CARD.y + CARD.h / 2 };
  const targetRing = interpolate(frame, [14, 22, 44, 52], [0, 1, 1, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const press = interpolate(frame, [46, 50, 56, 60], [0, 1, 1, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const done = spring({ frame: Math.max(0, frame - 60), fps, config: { damping: 14, mass: 0.6 } });
  const badgeX = 960 + scale * (CARD.x + CARD.w - focus.x) - 22;
  const badgeY = 540 + scale * (CARD.y - focus.y) - 22;
  const doneRing = interpolate(frame, [60, 72], [0, 0.55], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  return (
    <AbsoluteFill style={{ backgroundColor: '#ffffff', overflow: 'hidden' }}>
      <PageCamera src={MODAL} focus={focus} scale={scale}>
        <FocusRing box={TARGET_ROW} padding={5} opacity={targetRing} radius={6} />
        <div
          style={{
            position: 'absolute',
            left: CONFIRM.x,
            top: CONFIRM.y,
            width: CONFIRM.w,
            height: CONFIRM.h,
            borderRadius: 6,
            backgroundColor: 'rgba(24, 24, 27, 0.16)',
            opacity: press * 0.9,
          }}
        />
        <div
          style={{
            position: 'absolute',
            left: CARD.x - 2,
            top: CARD.y - 2,
            width: CARD.w + 4,
            height: CARD.h + 4,
            border: '2px solid #047857',
            borderRadius: 12,
            opacity: doneRing,
          }}
        />
      </PageCamera>

      <div
        style={{
          position: 'absolute',
          left: badgeX,
          top: badgeY,
          width: 44,
          height: 44,
          borderRadius: 999,
          backgroundColor: '#047857',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          transform: `scale(${done})`,
          boxShadow: '0 16px 40px rgba(24, 24, 27, 0.16)',
        }}
      >
        <svg width={22} height={22} viewBox="0 0 22 22" fill="none">
          <path d="M4 11.5L9 16.5L18 6.5" stroke="#ffffff" strokeWidth={2.4} strokeLinecap="round" strokeLinejoin="round" />
        </svg>
      </div>

      <Caption text={captionOf('submit-confirm')} />
    </AbsoluteFill>
  );
};
