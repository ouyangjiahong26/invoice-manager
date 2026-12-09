import copy from '../../copy.json';

/** 文案表是字幕与字标的唯一来源，镜头组件不各自硬编码文案。 */
export const BRAND: { name: string; sub: string; tagline: string } = copy.brand;

export const captionOf = (id: string): string | null =>
  copy.shots.find((shot) => shot.id === id)?.caption ?? null;
