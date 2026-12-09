import type { FC } from 'react';
import { AbsoluteFill, Easing, Img, interpolate, staticFile, useCurrentFrame } from 'remotion';
import { Caption } from '../components/caption';
import { captionOf } from '../copy';
import type { ShotProps } from '../types';

const GRID = staticFile('captures/batch-staging/file-grid.png');

const GRID_W = 898;
const GRID_H = 1564;
const CARD_W = 216;
const COL_STEP = 227.33;
const ROW_STEP = 532;
const ROW_HEIGHTS = [520, 520, 500];
const COLUMNS = 4;

const TILES = Array.from({ length: 12 }, (_, index) => ({
  index,
  col: index % COLUMNS,
  row: Math.floor(index / COLUMNS),
}));

/**
 * 批量上传：12 张文件卡从底部成叠发出，落到采集图里的真实网格位置。
 * 卡片纹理直接裁自 file-grid 截图，落位后与原图逐像素重合。
 */
export const UploadDeal: FC<ShotProps> = ({ durationInFrames }) => {
  const frame = useCurrentFrame();
  const scale = interpolate(frame, [0, durationInFrames], [0.62, 0.69], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  return (
    <AbsoluteFill style={{ backgroundColor: '#ffffff', overflow: 'hidden' }}>
      <AbsoluteFill style={{ justifyContent: 'center', alignItems: 'center' }}>
        <div
          style={{
            position: 'relative',
            width: GRID_W,
            height: GRID_H,
            transform: `scale(${scale})`,
            filter: 'drop-shadow(0 16px 40px rgba(24, 24, 27, 0.16))',
          }}
        >
          {TILES.map(({ index, col, row }) => {
            // 发牌节拍按镜头卡的硬加速曲线收缩，越到后段落得越快
            const start = 6 + 2.6 * index - 0.09 * index * index;
            const land = interpolate(frame, [start, start + 16], [0, 1], {
              extrapolateLeft: 'clamp',
              extrapolateRight: 'clamp',
              easing: Easing.out(Easing.cubic),
            });
            const visible = interpolate(frame, [start, start + 4], [0, 1], {
              extrapolateLeft: 'clamp',
              extrapolateRight: 'clamp',
            });
            const lift = (1 - land) * 720;
            const tilt = (1 - land) * -5;
            return (
              <div
                key={index}
                style={{
                  position: 'absolute',
                  left: col * COL_STEP,
                  top: row * ROW_STEP,
                  width: CARD_W,
                  height: ROW_HEIGHTS[row],
                  overflow: 'hidden',
                  borderRadius: 10,
                  opacity: visible,
                  transform: `translateY(${lift}px) rotate(${tilt}deg) scale(${1 + (1 - land) * 0.05})`,
                  boxShadow: `0 ${16 * (1 - land)}px ${40 * (1 - land)}px rgba(24, 24, 27, ${0.16 * (1 - land)})`,
                }}
              >
                <Img
                  src={GRID}
                  style={{
                    position: 'absolute',
                    left: -col * COL_STEP,
                    top: -row * ROW_STEP,
                    width: GRID_W,
                    height: GRID_H,
                    maxWidth: 'none',
                    display: 'block',
                  }}
                />
              </div>
            );
          })}
        </div>
      </AbsoluteFill>
      <Caption text={captionOf('upload-deal')} />
    </AbsoluteFill>
  );
};
