import { staticFile } from 'remotion';

export const FONT_FAMILY = 'Noto Sans SC';

let loading: Promise<void> | null = null;

/**
 * 加载随工程分发的中文字体。
 * 中文字体不随机器走，渲染机缺字体时文字会变成方块，成片无法交付。
 */
export const ensureFont = (): Promise<void> => {
  if (loading) {
    return loading;
  }
  const face = new FontFace(
    FONT_FAMILY,
    `url(${staticFile('fonts/NotoSansSC-GBK.ttf')}) format('truetype')`,
    { weight: '400' },
  );
  loading = face.load().then((loaded) => {
    document.fonts.add(loaded);
  });
  return loading;
};
