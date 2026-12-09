import type { FC } from 'react';
import { AbsoluteFill, Easing, interpolate, staticFile, useCurrentFrame } from 'remotion';
import { Caption } from '../components/caption';
import { FocusRing } from '../components/focus-ring';
import { PageCamera } from '../components/page-camera';
import { captionOf } from '../copy';
import type { ShotProps } from '../types';

const BOARD = staticFile('captures/board-settlement/full.png');

const SETTLE_CARD = { x: 1123, y: 145, w: 300, h: 90 };
const BATCH_STATUS = { x: 399, y: 372, w: 194, h: 36 };

/**
 * 结算与归档：先看到账记录，再收在结清计数与已归档的批次状态上。
 * 进度条只是把 2/2 的结清状态补一个落定动作，计数与日期都来自截图。
 */
export const Settle: FC<ShotProps> = ({ durationInFrames }) => {
  const frame = useCurrentFrame();

  const focusX = interpolate(frame, [0, 36, 70, durationInFrames], [1250, 1000, 900, 900], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.inOut(Easing.cubic),
  });
  const focusY = interpolate(frame, [0, 36, 70, durationInFrames], [532, 400, 320, 316], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.inOut(Easing.cubic),
  });
  const scale = interpolate(frame, [0, 36, 70, durationInFrames], [1.6, 1.45, 1.4, 1.41], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.inOut(Easing.cubic),
  });

  const fill = interpolate(frame, [70, 92], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.out(Easing.cubic),
  });
  const archivedRing = interpolate(frame, [86, 96], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const settleRing = interpolate(frame, [4, 14, 88, 96], [0, 1, 0.7, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  return (
    <AbsoluteFill style={{ backgroundColor: '#ffffff', overflow: 'hidden' }}>
      <PageCamera src={BOARD} focus={{ x: focusX, y: focusY }} scale={scale}>
        <FocusRing box={{ x: 1139, y: 513, w: 174, h: 38 }} padding={5} opacity={settleRing} radius={8} />
        <div
          style={{
            position: 'absolute',
            left: SETTLE_CARD.x,
            top: SETTLE_CARD.y + SETTLE_CARD.h + 6,
            width: SETTLE_CARD.w,
            height: 3,
            borderRadius: 999,
            backgroundColor: '#e4e4e7',
          }}
        />
        <div
          style={{
            position: 'absolute',
            left: SETTLE_CARD.x,
            top: SETTLE_CARD.y + SETTLE_CARD.h + 6,
            width: SETTLE_CARD.w * fill,
            height: 3,
            borderRadius: 999,
            backgroundColor: '#047857',
          }}
        />
        <FocusRing box={BATCH_STATUS} padding={5} opacity={archivedRing} radius={8} color="#047857" />
      </PageCamera>
      <Caption text={captionOf('settle')} />
    </AbsoluteFill>
  );
};
