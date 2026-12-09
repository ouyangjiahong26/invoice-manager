# 报销管理系统宣传片工程

报销管理系统的横版宣传片，Remotion 4.0.484 工程。成片规格是 1920×1080、30 fps、h264。

## 环境

- Node 22 及以上，本机用 24。
- npm 10 及以上。
- ffmpeg 与 ffprobe，用于检查渲染产物。

## 命令

```bash
npm ci
npm run render        # 渲染整片到 out/promo.mp4，含 AAC 48 kHz 双声道音轨
npm run still         # 渲染一帧到 out/still.png
npm run check:timeline
npm run test:timeline   # 校验时间线脚本自身的用例
npm run check:spec
npm run check:audio   # 校验音频清单、哈希、钉帧与大小
npm run test:audio    # 校验脚本自身的用例
npm run check:mix     # 校验成片音频格式、响度、真峰值与静音空洞
npm run check:mix -- --alignment   # 额外渲染 BGM 静音参考音轨，核对每个音效的峰值钉帧
npm run test:mix      # 校验混音计划脚本自身的用例
npm run check:film    # 成片终检：抽帧、黑帧、占位文案、捕获图哈希、规格与封面
npm run test:film     # 校验终检脚本自身的用例
npm run capture
npm run model-stub
npm run typecheck
```

`npm run check:spec` 校验设计令牌与界面样式表一致、设计规范的颜色表与令牌文件一致、分镜帧区间连续且合计 1800 帧、转场在允许列表内、文案与分镜逐条一致。镜头卡存在性校验需要设置 `VIDEO_SHOTCRAFT_ROOT` 指向 video-shotcraft 克隆目录，或传 `--shotcraft <目录>`，未设置时跳过并在输出里提醒。

## 采集素材

演示数据由仓库根目录的管理命令生成，默认写入 `media-dev`：

```bash
cd ..
uv venv --python 3.12
uv pip install -r requirements.lock
uv run python manage.py migrate
DEBUG=1 OIDC_ALLOW_LOCAL_LOGIN=1 uv run python manage.py seed_demo_data --reset
```

批量页只有配置了识别服务才渲染上传区。采集时把模型地址指向本地桩，桩按图片哈希返回固定识别结果，其余请求返回空对象，配对仍由服务端规则完成：

```bash
PORT=8765 npm run model-stub          # 模型桩，默认 127.0.0.1:8765
DEBUG=1 OIDC_ALLOW_LOCAL_LOGIN=1 ASSISTANT_ENABLED=0 \
  DEEPSEEK_API_KEY=demo DEEPSEEK_BASE_URL=http://127.0.0.1:8765 \
  uv run python manage.py runserver 127.0.0.1:8000 --noreload
```

另一个终端在 `video/` 里执行：

```bash
npm run capture -- --base-url http://127.0.0.1:8000
```

输出到 `public/captures/`：每个状态一张整页图、若干元素切片、`layout.json` 与 `manifest.json`。清单记录每个文件的 sha256、视口与像素比，坐标表记录元素在整页里的 CSS px 位置。

- 采集脚本按演示配置里的白名单校验页面文本，出现白名单之外的付款人姓名、账号或邮箱即失败退出。
- 每次采集前先运行 `seed_demo_data --reset`：命令会清空演示账号的配对会话，采集脚本发现残留暂存文件时直接失败，避免看板与文件卡被上一轮提交污染。
- 批量页的识别请求按到达顺序串行应答，配对仍走真实服务端规则，只在响应里关闭智能体补配轮次，重置后连续两次采集的 sha256 相同。
- 改动演示数据或页面后重新采集并提交 `public/captures/`，不要手工编辑其中的图片。

## 时间线

`src/film/plan.json` 是镜头顺序与时长的唯一来源，`shots` 数组的顺序就是播放顺序，整片时长是各镜头时长之和。当前是 60 秒版，共 1800 帧，与 `docs/storyboard.md` 的镜头表逐镜一致：开场与看板、批量提交与配对五镜、提交确认、筛选、行内审核、结算与归档、导出、盖章、标语与收尾。

每个镜头是一个独立组件，注册在 `src/film/timeline.tsx` 的组件表里，并从时间线收到本镜头的 `durationInFrames`，镜头内部的淡入淡出按这个值推导，不读整片时长。`plan.json` 出现未注册的镜头 id 时渲染直接失败，不留静默空镜。

`npm run check:timeline` 校验 fps 与画幅、id 唯一、id 字符集、时长为正整数，并把时间线与分镜镜头表逐镜比对 id、顺序与帧数，合计必须为 1800 帧。

## 混音

`audio/mix.json` 是混音的唯一来源，`src/film/audio.tsx` 按它把 BGM 与音效挂到时间线：

- `bgm.segments` 按分镜逐镜声明入点、出点与音量，段首 `ramp_frames` 平滑过渡，片头 `fade_in_frames` 淡入，片尾 `fade_out_frames` 淡出，结尾留出 outro 音效的尾音。
- `sfx.peak_offsets_frames` 记录每个音效从文件起点到能量峰的帧数。清单 `frame` 是峰值落点，音频层把文件前移到 `钉帧 - 峰值偏移 - 编码延迟补偿` 起播。
- `sfx.pipeline_delay_frames` 补偿 MP3 编码前置与 AAC 解码延迟，默认 1 帧。
- `master_gain_db` 是成片母带增益。`scripts/render.mjs` 按分镜把画面分成 15 段 PNG 序列逐段渲染，每段用新的浏览器上下文，避免连续渲染时合成层状态漂移。随后渲染一条 WAV 音轨，用 ffmpeg 施加母带增益与 `alimiter` 真峰值限制，编码成 AAC 48 kHz 双声道。

`npm run check:mix` 读取 `out/promo.mp4`，核对音频流为 AAC 48 kHz 双声道、时长 60 秒、整片响度在 -16 到 -12 LUFS、真峰值不高于 -1 dBTP、没有超过 1.5 秒的静音空洞。传 `--alignment` 时会再渲染一条 `muteBgm` 的 WAV 参考音轨，逐个核对音效能量峰与清单钉帧的偏差不超过 2 帧。两次渲染一致性用 `--reference` 比较：

```bash
npm run render
cp out/promo.mp4 out/promo.first.mp4
npm run render
npm run check:mix -- --alignment --reference out/promo.first.mp4
```

`muteBgm` 只用于对齐校验，正常渲染保持默认值 `false`。

## 终检与发布

`npm run check:film` 读取 `out/promo.mp4`，逐项输出结果，任一项违规则以非零状态退出：

- 抽帧：每 2 秒取一帧写入 `out/film-check/`，不少于 24 帧。
- 黑帧：`blackframe` 与 `blackdetect` 双检，全片零命中。
- 占位文案：扫描 `copy.json` 与 `src/` 下的字符串字面量和 JSX 文本，命中占位、TODO、Lorem 等标记即失败。这些来源与捕获截图构成画面的全部文字，捕获截图由下一条的哈希固定。
- 捕获图：`public/captures/manifest.json` 的每张图逐张比对 sha256，目录内未登记的截图也报错。
- 规格：时长 60±0.5 秒、1920×1080、30 fps、h264、aac，MP4 不超过 80 MB。
- 封面：`../docs/images/promo-cover.jpg` 为 1920×1080 且不超过 500 KB，与应用静态副本字节一致，README 引用该文件并链接到 `promo-` Release 附件。
- 仓库产物：`git ls-files '*.mp4'` 必须为空。

封面从成片画面生成，在 `video/` 里执行：

```bash
ffmpeg -ss 1 -i out/promo.mp4 -frames:v 1 -q:v 3 ../docs/images/promo-cover.jpg
cp ../docs/images/promo-cover.jpg ../core/static/core/promo-cover.jpg
```

### Release

成片在合并到 main 后发布，tag 以 `promo-` 开头，与应用发布流水线的 `/^v/` 规则不重叠，不会触发应用发布。先跑 `npm run render` 与 `npm run check:film`。

```bash
TAG=promo-60s-2026-12

gh release create "$TAG" out/promo.mp4 ../docs/images/promo-cover.jpg \
  --title "宣传片 60 秒版（2026-12）" \
  --notes "60 秒横版宣传片，无旁白，配 BGM、字幕与音效。画面取自 2026-12 演示数据的页面采集。工程在 video/，终检命令是 npm run check:film。"
```

成片与封面同时作为 Release 附件发布，地址形如 `https://github.com/<owner>/<repo>/releases/download/<tag>/promo.mp4`。仓库不存成片，克隆后用 `npm run render` 自行渲染。入场页的视频与封面地址带文件版本查询，替换文件后浏览器会重新拉取，不需要改模板。

## 无头环境

- 渲染并发固定为 1。并发 2 时同一片段两次渲染的帧哈希不一致，不满足成片可复现。单核与多核都用这个设置，不要覆盖。
- 新版 Chrome 移除了旧无头模式，用 `chrome-headless-shell` 而不是完整 Chrome，命令加 `--browser-executable=<路径>`。
- `remotion.media` 不可达时自动下载无头浏览器失败，同样用 `--browser-executable` 指向本地 `chrome-headless-shell`。

## 字体

`public/fonts/NotoSansSC-GBK.ttf` 复制自仓库的 `core/fonts/`，与票据标注同源，许可为 SIL Open Font License 1.1，全文见同目录 `OFL-NotoSansSC.txt`。随工程分发是为了让任意渲染机得到相同的字形与断行，避免依赖机器上是否装了中文字体。

字体按 `wght=400` 实例化，页面只用 400 字重，不用合成粗体。更新字体时 `core/fonts` 与这里的两份副本一起替换，否则票据标注与视频会用两套字形。

## 制作方法

镜头卡、组件与流程来自 [video-shotcraft](https://github.com/Vincentwei1021/video-shotcraft)，固定提交 `1152363da5c824b32dba6d8a2ef7f935b677e445`。该 skill 不随本仓库分发，需要时单独克隆，并把目录链接到 agent 的 skills 目录，例如 `~/.agents/skills/video-shotcraft`。本工程只借用镜头卡与制作流程，不使用它自带的模板、演示数据与品牌件。

## 音频素材

`public/audio/bgm/cat-walk.mp3` 与 `public/audio/sfx/` 下的音效文件来自第三方素材库，文件名保留了素材站的编号，但仓库内没有逐条记录来源页面与许可类型。对外分发前需要补一份清单，写明每个文件的来源地址、作者与许可，或替换为可再分发的素材。

## 许可

本仓库代码按 Apache License 2.0 发布，`video/` 工程里的 npm 依赖与 Remotion 另有自己的许可。Remotion 对个人与小团队免费，公司用途可能需要购买许可。
