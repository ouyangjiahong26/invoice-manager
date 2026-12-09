import { Config } from '@remotion/cli/config';

// jpeg 中间帧会让编码器固定输出 yuvj420p（全范围），播放器兼容性差。
// png 中间帧加显式 yuv420p 才能得到标准范围的 h264。
Config.setVideoImageFormat('png');
Config.setPixelFormat('yuv420p');
Config.setOverwriteOutput(true);
// WAV 音轨固定 48 kHz，成片再由 render.mjs 编码为 AAC。
Config.setSampleRate(48000);
Config.setChromiumOpenGlRenderer('angle');
// 并发 2 时同一片段两次渲染的帧哈希不一致，成片要求可复现，固定为 1。
Config.setConcurrency(1);
