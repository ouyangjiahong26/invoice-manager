# 票据标注字体

`NotoSansSC-GBK.ttf` 用于导出 zip 时在票据上盖序号、平台单号与付款人姓名。

- 来源：Noto Sans SC（`notofonts/noto-cjk` 的 `Sans/Variable/TTF/Subset/NotoSansSC-VF.ttf`）。
- 许可：SIL Open Font License 1.1，全文见 `OFL-NotoSansSC.txt`。该许可允许嵌入文档与再分发，修改版保留版权声明即可。
- 处理：先把可变字体实例化为 `wght=400`，再用 fontTools 的 `pyftsubset` 按 GBK 字符集（21886 个符号与汉字，含 ASCII）子集化。GBK 之外的生僻字会被渲染成缺字，替换字体前先确认目标人群的姓名用字在覆盖范围内。
- 为什么随仓库分发：标注层必须嵌入字体，渲染器（含 pypdfium2）才能显示中文。依赖部署机安装中文字体会让 CI 与生产环境行为不一致（ADR-0032）。
- 更新：替换同名文件后跑 `core.tests.ExportStampingTests`，确认字体仍能嵌入、文本可抽取、标注布局与截断不变。同时替换 `video/public/fonts/NotoSansSC-GBK.ttf`，视频渲染依赖这份副本保证字形一致。
