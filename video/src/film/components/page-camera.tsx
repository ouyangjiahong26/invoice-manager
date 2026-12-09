import type { FC, ReactNode } from 'react';
import { AbsoluteFill, Img } from 'remotion';

/** 采集页面的设计尺寸：浏览器视口 1600×1000，截图按 2 倍像素比保存。 */
export const PAGE_WIDTH = 1600;
export const PAGE_HEIGHT = 1000;

type PageCameraProps = {
  src: string;
  /** 画面中心对准的页面坐标，单位是页面 CSS px。 */
  focus: { x: number; y: number };
  scale: number;
  /** 叠加层用页面坐标摆放，随相机一起缩放。 */
  children?: ReactNode;
};

/**
 * 把 1600×1000 的整页截图按焦点与缩放铺满 1920×1080 画布。
 * 截图纹理只缩放一次，与页面坐标换算保持一一对应。
 */
export const PageCamera: FC<PageCameraProps> = ({ src, focus, scale, children }) => {
  return (
    <AbsoluteFill style={{ backgroundColor: '#ffffff', overflow: 'hidden' }}>
      <div
        style={{
          position: 'absolute',
          left: 0,
          top: 0,
          width: PAGE_WIDTH,
          height: PAGE_HEIGHT,
          transformOrigin: '0 0',
          transform: `translate(${1920 / 2 - scale * focus.x}px, ${1080 / 2 - scale * focus.y}px) scale(${scale})`,
        }}
      >
        <Img src={src} style={{ width: PAGE_WIDTH, height: PAGE_HEIGHT, display: 'block' }} />
        {children}
      </div>
    </AbsoluteFill>
  );
};
