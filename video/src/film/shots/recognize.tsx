import type { FC } from 'react';
import { AbsoluteFill, Img, interpolate, staticFile, useCurrentFrame } from 'remotion';
import { Caption } from '../components/caption';
import { captionOf } from '../copy';
import { FONT_FAMILY } from '../fonts';
import { useProductFont } from '../hooks';
import type { ShotProps } from '../types';

const GRID = staticFile('captures/batch-staging/file-grid.png');

const GRID_W = 898;
const GRID_H = 1564;
const COL_STEP = 227.33;
const ROW_STEP = 532;
const SCALE = 1.12;

const TYPES = [
  '发票',
  '发票',
  '发票',
  '发票',
  '发票',
  '实物图',
  '平台订单截图',
  '支付记录',
  '支付记录',
  '支付记录',
  '退款记录',
  '证明材料',
];

const SELECT_TOP = 238;
const SELECT_LEFT = 13;
const SELECT_W = 190;
const SELECT_H = 31;

/**
 * 逐张识别：扫描线从网格顶走到网格底，越过一行后按阅读顺序框住该行的类型选择框，
 * 并在右上角读数区更新识别计数与类型。
 */
export const Recognize: FC<ShotProps> = ({ durationInFrames }) => {
  const frame = useCurrentFrame();
  useProductFont();
  const scanEnd = durationInFrames - 20;
  const rel = interpolate(frame, [4, scanEnd], [0, GRID_H], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const offset = Math.min(Math.max(rel * SCALE - 560, 0), GRID_H * SCALE - 1020);
  const lineY = 60 - offset + rel * SCALE;

  const triggers = TYPES.map((_, index) => {
    const row = Math.floor(index / 4);
    const col = index % 4;
    const target = row * ROW_STEP + SELECT_TOP + SELECT_H;
    return 4 + (target / GRID_H) * (scanEnd - 4) + col * 3;
  });
  const fired = triggers.filter((trigger) => frame >= trigger).length;
  const active = triggers.reduce((last, trigger, index) => (frame >= trigger ? index : last), -1);

  return (
    <AbsoluteFill style={{ backgroundColor: '#ffffff', overflow: 'hidden' }}>
      <div
        style={{
          position: 'absolute',
          left: (1920 - GRID_W * SCALE) / 2,
          top: 60 - offset,
          width: GRID_W,
          height: GRID_H,
          transform: `scale(${SCALE})`,
          transformOrigin: '0 0',
        }}
      >
        <Img src={GRID} style={{ width: GRID_W, height: GRID_H, display: 'block' }} />
        {active >= 0 ? (
          <div
            style={{
              position: 'absolute',
              left: (active % 4) * COL_STEP + SELECT_LEFT,
              top: Math.floor(active / 4) * ROW_STEP + SELECT_TOP,
              width: SELECT_W,
              height: SELECT_H,
              border: '2px solid #1d4ed8',
              borderRadius: 6,
            }}
          />
        ) : null}
      </div>

      <div
        style={{
          position: 'absolute',
          left: (1920 - GRID_W * SCALE) / 2,
          top: lineY,
          width: GRID_W * SCALE,
          height: 140,
          transform: 'translateY(-140px)',
          background: 'linear-gradient(180deg, rgba(29,78,216,0) 0%, rgba(29,78,216,0.14) 100%)',
          pointerEvents: 'none',
        }}
      />
      <div
        style={{
          position: 'absolute',
          left: (1920 - GRID_W * SCALE) / 2,
          top: lineY - 1,
          width: GRID_W * SCALE,
          height: 3,
          backgroundColor: '#1d4ed8',
        }}
      />

      <div style={{ position: 'absolute', right: 96, top: 56, textAlign: 'right' }}>
        <div style={{ fontFamily: `${FONT_FAMILY}, sans-serif`, fontSize: 24, letterSpacing: 0.48, color: '#52525b' }}>
          识别 {fired} / 12
        </div>
        {active >= 0 ? (
          <div style={{ marginTop: 12 }}>
            <span style={{ fontFamily: `${FONT_FAMILY}, sans-serif`, fontSize: 18, color: '#71717a', marginRight: 10 }}>类型</span>
            <span
              style={{
                display: 'inline-block',
                padding: '5px 12px',
                borderRadius: 4,
                backgroundColor: '#1d4ed8',
                color: '#ffffff',
                fontFamily: `${FONT_FAMILY}, sans-serif`,
                fontSize: 20,
                lineHeight: 1.25,
              }}
            >
              {TYPES[active]}
            </span>
          </div>
        ) : null}
      </div>
      <Caption text={captionOf('recognize')} />
    </AbsoluteFill>
  );
};
