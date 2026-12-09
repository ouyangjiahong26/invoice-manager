# Issue tracker: GitHub

本仓库的 issue 与合并请求在 GitHub 的 `ouyangjiahong26/invoice-manager`。所有操作使用 `gh` CLI，认证由 `gh auth status` 确认。

## 连接参数

| 项 | 值 |
| --- | --- |
| 仓库 | `ouyangjiahong26/invoice-manager` |
| 认证 | `gh auth status` 显示已登录即可，令牌在系统钥匙串里 |

`gh` 默认按 `origin` 识别仓库，命令里不必重复写仓库名。需要显式指定时加 `--repo ouyangjiahong26/invoice-manager`。

## 约定

- 创建 issue：`gh issue create --title "..." --body "..." --label bug`。多行正文先写到临时文件，再用 `--body-file`。
- 读取 issue：`gh issue view <number> --json title,body,labels,comments`。
- 列出 issue：`gh issue list --state open --json number,title,labels --limit 100`，按需加 `--label`。
- 评论：`gh issue comment <number> --body "..."`。
- 加标签：`gh issue edit <number> --add-label ready-for-agent`，移除用 `--remove-label`。
- 关闭：`gh issue close <number> --comment "..."`。

AI 贡献标记：AI 提交的 issue 与 PR 标题以 `[AI Generated][<类型>]` 开头。类型是大写标签，issue 用 `[BUG]`、`[FEAT]`，PR 用 `[FEAT]`、`[FIX]`、`[DOCS]`、`[CHORE]`、`[TEST]`。

## 合并请求（PR）

- 创建：`gh pr create --base main --title "..." --body "..."`。描述里写 `Fixes #<number>` 会自动关联并关闭 issue。
- 读状态：`gh pr view <number> --json state,mergeable,statusCheckRollup`。
- 查看检查：`gh pr checks <number>`。
- 合并（squash）：

  ```bash
  gh pr merge <number> --squash --delete-branch \
    --subject "feat(core): 一句话改动 (#<number>)"
  ```

  必须显式给 `--subject`，否则 squash 提交标题取 PR 标题（含 `[AI Generated][...]` 前缀），与仓库历史的 `类型(范围): 描述 (#iid)` 格式不符。

## 评审与 CI

- 评审：由 `cislunarspace-bot` 评审，结论以 review 形式提交，`## 结论` 下给“可以合并”或“改掉”。
- CI：`.github/workflows/ci.yml` 跑 lint、check、test 三个作业，test 用 PostgreSQL 16。评审门禁进默认分支后，PR 推送不再自动启动 CI，bot 批准后由 `review-gate` 在 PR head 上派发。门禁合并的引导阶段，`ci.yml` 暂时保留 `pull_request` 触发，由紧随其后的 PR 移除。
- 合并门槛：bot 批准、派发的 CI 通过、会话全部解决，由维护者 squash 合并。

## 合并方式

`squash`。合并后本地分支用 `git branch -D` 删除。

## 历史归档

2026-12 之前的 issue 与 MR 在旧的自建 GitLab 上只读保留，不再新增。编号在新的 GitHub 仓库里从 1 开始，旧编号只作历史记录。

## 当技能说“发布到 issue tracker”时

创建一个 GitHub issue（见上面的创建命令）。

## 当技能说“获取相关工单”时

运行 `gh issue view <number> --json title,body,labels,comments`。

## 看板映射

工作状态由标签承载，状态迁移就是增删标签：

| 列（状态标签） | 含义 |
| --- | --- |
| `Inbox` | 新建未分诊 |
| `Backlog` | 暂不处理 |
| `Ready` | 已就绪待开发 |
| `In progress` | 开发中 |
| `In review` | PR 评审中 |
| `Done` | 已完成 |
| `No action` | 不处理（同 wontfix） |

分诊标签（`needs-triage`、`needs-info`、`ready-for-agent`、`ready-for-human`、`wontfix`）与状态标签独立，映射见 `docs/agents/triage-labels.md`。

## 预览环境

本项目不部署 PR 预览环境，产品验证在开发机的本地冒烟实例上做。

`qa-loop` 取预览地址时按下面三项依次解析：

1. 调用参数传入的地址。
2. 本节：没有共享预览环境，本地冒烟实例的地址由执行者提供。
3. PR 的部署状态：没有部署，恒为空。

三项都取不到时，不拿生产环境顶替。按下面的约定在本地实例上取证。

### 本地冒烟实例

`scripts/smoke-instance.sh` 起一个独立实例：sqlite 库与媒体目录落在仓库外（`SMOKE_ROOT`，默认 `/tmp/invoice-smoke`），种子数据由 `seed_demo_data` 生成。

```bash
./scripts/smoke-instance.sh --reset        # 清空后重建并启动，默认 127.0.0.1:8740
SMOKE_PORT=8741 ./scripts/smoke-instance.sh
```

账号 `demo_admin`、`demo_student`、`demo_student2`、`demo_invoice`，密码 `demo-pass-2026`。

浏览器场景用 `scripts/smoke-drive.js`，依赖装在仓库外：

```bash
npm install --prefix /tmp/invoice-smoke-tools playwright-core
npx playwright install chromium
NODE_PATH=/tmp/invoice-smoke-tools/node_modules node scripts/smoke-drive.js
```

证据写到 `SMOKE_EVIDENCE`（默认 `/tmp/invoice-smoke/evidence`）。退出码 0 表示全部通过，1 表示有场景失败，2 表示参数错误或找不到浏览器。
