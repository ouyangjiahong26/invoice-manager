import { useEffect, useState } from 'react';
import { cancelRender, continueRender, delayRender } from 'remotion';
import { ensureFont } from './fonts';

/**
 * 渲染文字的组件挂载时阻塞当前帧，直到随工程分发的中文字体就绪。
 * Remotion 分帧渲染的页面各自加载 bundle，document.fonts 不跨页面共享，每个用字的组件都要自己等。
 */
export const useProductFont = (): void => {
  const [handle] = useState(() => delayRender('加载中文字体'));
  useEffect(() => {
    ensureFont()
      .then(() => continueRender(handle))
      .catch((error) => cancelRender(error));
  }, [handle]);
};
