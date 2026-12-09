# ADR-0030: 以宽松许可库替换 pymupdf

日期：2026-11-13　状态：已接受

## 背景

pymupdf 采用 AGPL-3.0 或 Artifex 商业许可双许可。本仓库以 MIT 许可发布，极狐仓库私有，生产通过 gunicorn 加 nginx 向用户提供网络服务。AGPL 第 13 条要求向通过网络交互的用户提供完整对应源码，私有仓库不满足该义务。dependabot 又在 !49 把 pymupdf 从 1.28.2 升到 2.0，带入 networkx、numpy、onnxruntime、pyyaml、psutil、tabulate、pymupdf-layout、pymupdf4llm 八个传递依赖，而代码只用到 PDF 取文本、逐页渲染、图片转 PDF、中文测宽与页内盖字（#86 分诊核实）。服务范围确认为仅限课题组成员，无对外开放计划。

## 决策

- 移除 pymupdf，按能力替换为宽松许可组合：PDF 取文本与逐页渲染用 pypdfium2（Apache-2.0/BSD），中文盖字与文本测宽用 reportlab（BSD，`UnicodeCIDFont` 的 STSong-Light 对应原 china-s，序号字体 hebo 对应内置 Helvetica-Bold，`pdfmetrics.stringWidth` 对应 `get_text_length`），叠加层合并回原 PDF 页用 pypdf（BSD），图片按 150 dpi 转单页 PDF 用 Pillow。字体部分后由 ADR-0032 改为嵌入的 TrueType 子集，其余不变。
- 票据标注行为契约不变：每页盖导出序号与付款人姓名，姓名右侧与页面右边界对齐、放不下截断，发票首页写平台单号行，图片按 150 dpi 换算页面尺寸全幅铺放。识别回填的 PDF 路径不变：文本充足走文本接口，不足时逐页渲染识别。
- 运行时依赖不接受 AGPL/GPL 这类要求整个应用开源的许可。评审遇到此类依赖升级或新增时拒绝。

## 备选

- 开源仓库：公开源码即满足 AGPL 向网络用户提供源码的义务，代码零改动。但仓库文档含部署细节（跳板别名、服务器路径、nginx 布局），公开前需要清理，公开范围也远大于义务对象（课题组成员），为一个库改变仓库可见性不成比例。
- 向服务用户开放仓库读取：AGPL 第 13 条的义务对象是与本服务远程交互的用户，即课题组成员，把仓库只读权限开给全部成员即可满足提供源码的义务，不必整体公开。代价是成员变动时要维护权限，业务代码的可见范围也从依赖义务扩大到全部代码。
- 购买 Artifex 商业许可：立即合规，但内部学术工具没有采购预算与流程，为几个 API 调用付费不成比例。
- 回退 pymupdf==1.28.2：消除 2.0 的传递依赖膨胀（1.28.2 无依赖），但 AGPL 义务原样保留。
- 维持现状：内部工具实际暴露低，但依赖的许可状态应当是确定的，不是侥幸的。

## 后果

- 实施 #86 后 requirements.txt 以 pypdfium2、reportlab、pypdf 替换 pymupdf（Pillow 已是直接依赖），部署不再安装八个传递依赖。
- 同字号下 reportlab 的中文测宽数值与 pymupdf 可能略有差异，对齐与截断以行为契约的测试断言为准。
- pypdf 自 7.0 起要求先构造 `PdfWriter` 再修改页内容，直接在 reader 的页上合并会抛 `DeprecationError`（烟测 pypdf 7.0.1 实证）。
- `GLOSSARY.md` 的自动识别与票据标注词条写死了 pymupdf 与字体名（hebo、china-s），实施 #86 时一并更新，术语描述不绑定实现库。
- 标注与识别回填的测试改用替换后的库生成和解析 PDF，断言口径不变。
