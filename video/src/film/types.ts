/** 每个镜头组件收到的属性。时长由时间线传入，镜头内部不读整片配置。 */
export type ShotProps = {
  durationInFrames: number;
};

/** 整片属性。muteBgm 只用于校验音效对齐，正常渲染保持 false。 */
export type FilmProps = {
  muteBgm?: boolean;
};
