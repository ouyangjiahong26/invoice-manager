#!/usr/bin/env node
// 采集素材时的模型桩：本地实例把 DEEPSEEK_BASE_URL 指到这里。
// 识别请求按图片字节的 sha256 命中夹具，返回对应的识别 JSON；
// 其余请求（配对兜底、字段建议）返回空对象，让规则与兜底逻辑接管。
import { createHash } from 'node:crypto';
import { existsSync, readFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const mapPath = resolve(
  process.env.MODEL_FIXTURES || join(root, 'public/captures/fixtures/model-responses.json'),
);
const responses = existsSync(mapPath) ? JSON.parse(readFileSync(mapPath, 'utf8')) : {};
const port = Number(process.env.PORT || 8765);

const contentFor = (payload) => {
  const parts = payload?.messages?.[0]?.content;
  const list = Array.isArray(parts) ? parts : [];
  for (const part of list) {
    if (part?.type !== 'image_url') continue;
    const url = String(part.image_url?.url || '');
    const base64 = url.split(',')[1];
    if (!base64) continue;
    const digest = createHash('sha256').update(Buffer.from(base64, 'base64')).digest('hex');
    if (responses[digest]) return JSON.stringify(responses[digest]);
  }
  return '{}';
};

const server = createServer((request, response) => {
  let body = '';
  request.setEncoding('utf8');
  request.on('data', (chunk) => {
    body += chunk;
  });
  request.on('end', () => {
    let content = '{}';
    try {
      content = contentFor(JSON.parse(body || '{}'));
    } catch {
      content = '{}';
    }
    response.writeHead(200, { 'content-type': 'application/json' });
    response.end(JSON.stringify({ choices: [{ message: { content } }] }));
  });
});
server.listen(port, '127.0.0.1', () => {
  console.log(`模型桩已启动：http://127.0.0.1:${port}，夹具 ${Object.keys(responses).length} 条`);
});
