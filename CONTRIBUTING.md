# 贡献指南

欢迎 Bug 报告、功能建议与代码贡献。技术讨论就事论事。提交即表示同意以与仓库一致的许可授权你的贡献。

## 提 Issue
先搜索避免重复，按表单填写。标题以 [BUG] / [FEAT] 开头，后接一句中文结论句。AI 生成的 issue 与 PR，标题最前面加 [AI Generated]。

## 提 PR
1. 先开 Issue，PR 描述写 `Fixes #NN`。纯文档小修可不挂。
2. 从默认分支切 `fix/<简述>` 或 `feat/<简述>` 分支。
3. 本地验证通过（见各仓库 CONTRIBUTING），改动保持最小，不含无关格式化。
4. CI 通过后 squash 合并。

## 代码风格
静态检查与格式由 pre-commit 执行，规则见 `ruff.toml`，Django 版本升级改写见 `.pre-commit-config.yaml`。

```bash
uv tool install pre-commit    # 或 pipx install pre-commit
pre-commit install            # 写入 .git/hooks/pre-commit
pre-commit run --all-files    # 全仓检查
```

## 本地验证
各仓库验证命令以其自身 CONTRIBUTING.md 或 CI 配置为准。本仓库与 CI 一致，见 .github/workflows/ci.yml。

界面与用户流程的改动在本地冒烟实例上按场景跑一遍，约定见 `docs/agents/issue-tracker.md` 的“预览环境”一节。

```bash
./scripts/smoke-instance.sh --reset                          # 独立库与媒体目录，种子数据，启动
npm install --prefix /tmp/invoice-smoke-tools playwright-core
npx playwright install chromium
NODE_PATH=/tmp/invoice-smoke-tools/node_modules node scripts/smoke-drive.js
```
