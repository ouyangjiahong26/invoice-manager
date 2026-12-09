import type { FC } from 'react';
import { AbsoluteFill, Easing, Img, interpolate, staticFile, useCurrentFrame } from 'remotion';
import { Caption } from '../components/caption';
import { captionOf } from '../copy';
import type { ShotProps } from '../types';

const LIST = staticFile('captures/batch-paired/group-list.png');

const LIST_W = 898;
const LIST_H = 1890;

/** 配对组列表里各组的纵向区间，取自采集时记录的组卡位置。 */
const GROUPS = [
  { top: 0, height: 335 },
  { top: 347, height: 391 },
  { top: 750, height: 391 },
  { top: 1154, height: 390 },
  { top: 1556, height: 334 },
];

const LANDING = [4, 16, 28, 40, 52];
const FLIGHT = 16;

/** 配对预览：真实组卡逐行从空中嵌入列表，单边发票组以虚线框强调。 */
export const GroupsEmbed: FC<ShotProps> = ({ durationInFrames }) => {
  const frame = useCurrentFrame();
  const pan = interpolate(frame, [10, durationInFrames], [0, 840], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const scale = interpolate(frame, [0, durationInFrames], [0.9, 0.86], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  return (
    <AbsoluteFill style={{ backgroundColor: '#ffffff', overflow: 'hidden' }}>
      <div
        style={{
          position: 'absolute',
          left: 0,
          top: 0,
          width: LIST_W,
          height: LIST_H,
          transformOrigin: '0 0',
          transform: `translate(${(1920 - LIST_W * scale) / 2}px, ${60 - pan * scale}px) scale(${scale})`,
        }}
      >
        {GROUPS.map((group, index) => {
          const since = frame - LANDING[index];
          if (since < 0) {
            return null;
          }
          const land = interpolate(frame, [LANDING[index], LANDING[index] + FLIGHT], [0, 1], {
            extrapolateLeft: 'clamp',
            extrapolateRight: 'clamp',
            easing: Easing.out(Easing.cubic),
          });
          const lift = (1 - land) * 72;
          const flash = interpolate(since, [FLIGHT - 2, FLIGHT + 4, FLIGHT + 14], [0, 1, 0], {
            extrapolateLeft: 'clamp',
            extrapolateRight: 'clamp',
          });
          const single = index >= 3;
          return (
            <div
              key={index}
              style={{
                position: 'absolute',
                left: 0,
                top: group.top,
                width: LIST_W,
                height: group.height,
                overflow: 'hidden',
                borderRadius: 10,
                transform: `perspective(900px) translateY(${lift}px) rotateX(${(1 - land) * 14}deg) scale(${1.02 - land * 0.02})`,
                willChange: 'transform',
                transformOrigin: 'top center',
                opacity: interpolate(land, [0, 0.2], [0, 1], {
                  extrapolateLeft: 'clamp',
                  extrapolateRight: 'clamp',
                }),
              }}
            >
              <Img
                src={LIST}
                style={{
                  position: 'absolute',
                  left: 0,
                  top: -group.top,
                  width: LIST_W,
                  height: LIST_H,
                  maxWidth: 'none',
                  display: 'block',
                }}
              />
              <div
                style={{
                  position: 'absolute',
                  left: 12,
                  right: 12,
                  bottom: 0,
                  height: 2,
                  backgroundColor: single ? '#1d4ed8' : '#047857',
                  opacity: flash,
                  transform: `scaleX(${flash})`,
                }}
              />
              {single ? (
                <div
                  style={{
                    position: 'absolute',
                    inset: 0,
                    border: '2px dashed #1d4ed8',
                    borderRadius: 10,
                    opacity: interpolate(frame, [LANDING[index] + 6, LANDING[index] + 16], [0, 0.8], {
                      extrapolateLeft: 'clamp',
                      extrapolateRight: 'clamp',
                    }),
                  }}
                />
              ) : null}
            </div>
          );
        })}
      </div>
      <Caption text={captionOf('groups-embed')} />
    </AbsoluteFill>
  );
};
