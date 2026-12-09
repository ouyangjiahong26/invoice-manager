import type { FC } from 'react';
import { AbsoluteFill, Img, interpolate, staticFile, useCurrentFrame } from 'remotion';
import { Caption } from '../components/caption';
import { captionOf } from '../copy';
import { FONT_FAMILY } from '../fonts';
import { useProductFont } from '../hooks';
import type { ShotProps } from '../types';

const PAGE_W = 560;
const PAGE_H = 374;
const PAGE_TOP = 353;
const PAGE_LEFT = [80, 680, 1280];

type Ticket = {
  image: string;
  seq: string;
  order: string;
  stampAt: number;
};

/** 票据页与标注内容取自演示批次的发票与支付记录，序号从 1 连续排。 */
const TICKETS: Ticket[] = [
  {
    image: staticFile('captures/fixtures/demo-batch-invoice-108.png'),
    seq: '1',
    order: '订单号: 20261126001111222233',
    stampAt: 24,
  },
  {
    image: staticFile('captures/fixtures/demo-batch-invoice-198.png'),
    seq: '2',
    order: '交易单号: 4200001234202611209876543210',
    stampAt: 56,
  },
  {
    image: staticFile('captures/fixtures/demo-batch-invoice-469.png'),
    seq: '3',
    order: '总订单编号: 312345678902',
    stampAt: 88,
  },
];

/**
 * 盖章：扫描线逐页掠过票据首页，序号与平台单号依次盖上。
 * 票据页是视频道具，内容取自演示批次的发票样本。
 */
export const Stamp: FC<ShotProps> = ({ durationInFrames }) => {
  const frame = useCurrentFrame();
  useProductFont();

  const sweep = interpolate(frame, [8, 104], [60, 1860], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const beam = interpolate(frame, [6, 14, 98, 108], [0, 1, 1, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const drift = interpolate(frame, [0, durationInFrames], [1, 1.02], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  return (
    <AbsoluteFill style={{ backgroundColor: '#ffffff', overflow: 'hidden' }}>
      <AbsoluteFill style={{ justifyContent: 'center', alignItems: 'center' }}>
        <div style={{ position: 'relative', width: 1920, height: 1080, transform: `scale(${drift})` }}>
          {TICKETS.map((ticket, index) => {
            const stamped = interpolate(frame, [ticket.stampAt, ticket.stampAt + 7], [0, 1], {
              extrapolateLeft: 'clamp',
              extrapolateRight: 'clamp',
            });
            const pop = interpolate(frame, [ticket.stampAt, ticket.stampAt + 7], [1.18, 1], {
              extrapolateLeft: 'clamp',
              extrapolateRight: 'clamp',
            });
            return (
              <div
                key={ticket.seq}
                style={{
                  position: 'absolute',
                  left: PAGE_LEFT[index],
                  top: PAGE_TOP,
                  width: PAGE_W,
                  height: PAGE_H,
                  borderRadius: 6,
                  border: '1px solid #e4e4e7',
                  backgroundColor: '#ffffff',
                  boxShadow: '0 16px 40px rgba(24, 24, 27, 0.16)',
                  overflow: 'hidden',
                }}
              >
                <Img
                  src={ticket.image}
                  style={{ width: '100%', height: '100%', objectFit: 'cover', display: 'block' }}
                />
                <div
                  style={{
                    position: 'absolute',
                    left: 24,
                    top: PAGE_H - 86,
                    fontFamily: `${FONT_FAMILY}, sans-serif`,
                    fontSize: 14,
                    lineHeight: 1.4,
                    letterSpacing: 0.28,
                    color: '#18181b',
                    opacity: stamped,
                  }}
                >
                  {ticket.order}
                </div>
                <div
                  style={{
                    position: 'absolute',
                    left: 24,
                    top: PAGE_H - 62,
                    fontFamily: `${FONT_FAMILY}, sans-serif`,
                    fontSize: 30,
                    lineHeight: 1.2,
                    color: '#18181b',
                    opacity: stamped,
                    transform: `scale(${pop})`,
                    transformOrigin: 'left center',
                  }}
                >
                  {ticket.seq}
                </div>
                <div
                  style={{
                    position: 'absolute',
                    right: 24,
                    top: PAGE_H - 54,
                    fontFamily: `${FONT_FAMILY}, sans-serif`,
                    fontSize: 14,
                    lineHeight: 1.4,
                    color: '#18181b',
                    opacity: stamped,
                  }}
                >
                  林小满
                </div>
              </div>
            );
          })}

          <div
            style={{
              position: 'absolute',
              left: sweep - 46,
              top: PAGE_TOP - 24,
              width: 46,
              height: PAGE_H + 48,
              background: 'linear-gradient(90deg, rgba(29,78,216,0) 0%, rgba(29,78,216,0.12) 100%)',
              opacity: beam,
            }}
          />
          <div
            style={{
              position: 'absolute',
              left: sweep - 1,
              top: PAGE_TOP - 24,
              width: 2,
              height: PAGE_H + 48,
              backgroundColor: '#1d4ed8',
              opacity: beam,
            }}
          />
        </div>
      </AbsoluteFill>
      <Caption text={captionOf('stamp')} />
    </AbsoluteFill>
  );
};
