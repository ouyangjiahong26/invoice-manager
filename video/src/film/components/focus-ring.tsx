import type { FC } from 'react';

/** 页面坐标里的矩形，单位是采集视口的 CSS px。 */
export type Box = { x: number; y: number; w: number; h: number };

type FocusRingProps = {
  box: Box;
  padding?: number;
  color?: string;
  opacity: number;
  dashed?: boolean;
  radius?: number;
  width?: number;
};

/** 在采集图上方框出元素，随相机一起缩放。 */
export const FocusRing: FC<FocusRingProps> = ({
  box,
  padding = 6,
  color = '#1d4ed8',
  opacity,
  dashed = false,
  radius = 8,
  width = 2,
}) => (
  <div
    style={{
      position: 'absolute',
      left: box.x - padding,
      top: box.y - padding,
      width: box.w + padding * 2,
      height: box.h + padding * 2,
      border: `${width}px ${dashed ? 'dashed' : 'solid'} ${color}`,
      borderRadius: radius,
      opacity,
      pointerEvents: 'none',
    }}
  />
);
