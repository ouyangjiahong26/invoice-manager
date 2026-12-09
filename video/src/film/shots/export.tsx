import type { FC } from 'react';
import { AbsoluteFill, Easing, interpolate, staticFile, useCurrentFrame } from 'remotion';
import { Caption } from '../components/caption';
import { PageCamera } from '../components/page-camera';
import { captionOf } from '../copy';
import { FONT_FAMILY } from '../fonts';
import { useProductFont } from '../hooks';
import type { ShotProps } from '../types';

const BOARD = staticFile('captures/board-default/full.png');

const EXCEL_BUTTON = { x: 956, y: 99, w: 89, h: 27 };

const CARD_W = 440;
const CARD_H = 290;
const CARD_TOP = 390;
const EXCEL_LEFT = 492;
const ZIP_LEFT = EXCEL_LEFT + CARD_W + 56;

type FileCardProps = {
  left: number;
  name: string;
  tag: string;
  note: string;
  progress: number;
  accent: string;
  icon: 'sheet' | 'archive';
};

const FileCard: FC<FileCardProps> = ({ left, name, tag, note, progress, accent, icon }) => {
  const scale = 0.94 + 0.06 * progress;
  const reveal = (start: number) =>
    interpolate(progress, [start, Math.min(1, start + 0.28)], [0, 1], {
      extrapolateLeft: 'clamp',
      extrapolateRight: 'clamp',
    });
  return (
    <div
      style={{
        position: 'absolute',
        left,
        top: CARD_TOP,
        width: CARD_W,
        height: CARD_H,
        borderRadius: 10,
        border: '1px solid #e4e4e7',
        backgroundColor: '#ffffff',
        boxShadow: '0 16px 40px rgba(24, 24, 27, 0.16)',
        opacity: progress,
        transform: `scale(${scale})`,
        fontFamily: `${FONT_FAMILY}, sans-serif`,
        overflow: 'hidden',
      }}
    >
      <div style={{ padding: 32, display: 'flex', alignItems: 'center', gap: 20, opacity: reveal(0.1) }}>
        <div
          style={{
            width: 64,
            height: 64,
            borderRadius: 10,
            backgroundColor: '#f4f4f5',
            border: '1px solid #e4e4e7',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
          }}
        >
          {icon === 'sheet' ? (
            <svg width={34} height={34} viewBox="0 0 34 34" fill="none">
              <rect x={5} y={3} width={24} height={28} rx={3} stroke={accent} strokeWidth={2} />
              <path d="M11 11H23M11 17H23M11 23H19" stroke={accent} strokeWidth={2} strokeLinecap="round" />
            </svg>
          ) : (
            <svg width={34} height={34} viewBox="0 0 34 34" fill="none">
              <path d="M5 10C5 8.3 6.3 7 8 7H14L17 10H26C27.7 10 29 11.3 29 13V24C29 25.7 27.7 27 26 27H8C6.3 27 5 25.7 5 24V10Z" stroke={accent} strokeWidth={2} />
              <path d="M12 16H22" stroke={accent} strokeWidth={2} strokeLinecap="round" />
            </svg>
          )}
        </div>
        <div style={{ minWidth: 0 }}>
          <div style={{ fontSize: 26, lineHeight: 1.3, color: '#18181b', letterSpacing: 0.26 }}>{name}</div>
          <div
            style={{
              marginTop: 8,
              display: 'inline-block',
              padding: '3px 10px',
              borderRadius: 6,
              backgroundColor: '#f4f4f5',
              color: '#52525b',
              fontSize: 16,
              lineHeight: 1.4,
              letterSpacing: 0.5,
            }}
          >
            {tag}
          </div>
        </div>
      </div>
      <div
        style={{
          marginTop: 8,
          padding: '0 32px',
          fontSize: 20,
          lineHeight: 1.5,
          letterSpacing: 0.4,
          color: '#71717a',
          opacity: reveal(0.4),
        }}
      >
        {note}
      </div>
    </div>
  );
};

/**
 * 导出：按下导出按钮，Excel 汇总卡与票据 zip 卡依次组装成形。
 * 两张卡是视频道具，文案只描述导出内容的组成，不另外编造金额。
 */
export const Export: FC<ShotProps> = ({ durationInFrames }) => {
  const frame = useCurrentFrame();
  useProductFont();

  const focusX = interpolate(frame, [0, 34, 60], [1000, 980, 960], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.inOut(Easing.cubic),
  });
  const focusY = interpolate(frame, [0, 34, 60], [112, 300, 540], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.inOut(Easing.cubic),
  });
  const scale = interpolate(frame, [0, 34, 60], [2, 1.6, 1.2], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.inOut(Easing.cubic),
  });
  const press = interpolate(frame, [24, 28, 32, 36], [0, 1, 1, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const veil = interpolate(frame, [30, 48], [0, 0.92], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  // 卡片组装按镜头时长推导，留最后 38 帧给落定与字幕，不写死帧位
  const settleAt = durationInFrames - 38;
  const excel = interpolate(frame, [settleAt * 0.48, settleAt * 0.8], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.out(Easing.cubic),
  });
  const zip = interpolate(frame, [settleAt * 0.67, settleAt], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.out(Easing.cubic),
  });

  return (
    <AbsoluteFill style={{ backgroundColor: '#ffffff', overflow: 'hidden' }}>
      <PageCamera src={BOARD} focus={{ x: focusX, y: focusY }} scale={scale}>
        <div
          style={{
            position: 'absolute',
            left: EXCEL_BUTTON.x,
            top: EXCEL_BUTTON.y,
            width: EXCEL_BUTTON.w,
            height: EXCEL_BUTTON.h,
            borderRadius: 6,
            backgroundColor: 'rgba(24, 24, 27, 0.16)',
            opacity: press * 0.9,
          }}
        />
      </PageCamera>
      <AbsoluteFill style={{ backgroundColor: '#ffffff', opacity: veil }} />
      <FileCard
        left={EXCEL_LEFT}
        name="20261126演示.xlsx"
        tag="Excel 汇总"
        note="按类别小计，末尾合计"
        progress={excel}
        accent="#047857"
        icon="sheet"
      />
      <FileCard
        left={ZIP_LEFT}
        name="20261126演示.zip"
        tag="票据附件"
        note="每页导出序号，首页平台单号"
        progress={zip}
        accent="#1d4ed8"
        icon="archive"
      />
      <Caption text={captionOf('export')} />
    </AbsoluteFill>
  );
};
