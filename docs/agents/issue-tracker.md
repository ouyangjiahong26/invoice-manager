# Issue tracker: GitHub

本仓库的 issue 与合并请求在 GitHub 的 `ouyangjiahong26/invoice-manager`。所有操作使用 `gh` CLI，认证由 `gh auth status` 确认。

## 连接参数

| 项 | 值 |
| --- | --- |
| 仓库 | `ouyangjiahong26/invoice-manager` |
| 认证 | `gh auth status` 显示已登录即可，令牌在系统钥匙串里 |

`gh` 默认按 `origin` 识别仓库，命令里不必重复写仓库名。需要显式指定时加 `--repo ouyangjiahong26/invoice-manager`。

## 约定

- 创建 issue：`gh issue create --title "..." --body-file body.md --label bug`。多行正文先写到临时文件，再用 `--body-file`，分类标签按表单口径打（`bug` 或 `enhancement`）。
- 仓库提供两个 issue 表单（Bug 报告、功能请求），网页端新建 issue 时选表单，标题自动带 `[BUG]` 或 `[FEAT]` 前缀并打分类标签。命令行创建时按表单的字段顺序写正文，标题同样以 `[BUG]` 或 `[FEAT]` 开头，不换别的结构。
- 读取 issue：`gh issue view <number> --json title,body,labels,comments`。
- 列出 issue：`gh issue list --state open --json number,title,labels --limit 100`，按需加 `--label`。
- 评论：`gh issue comment <number> --body-file body.md`。
- 加标签：`gh issue edit <number> --add-label ready-for-agent`，移除用 `--remove-label`。
- 关闭：`gh issue close <number> --comment "..."`。

AI 贡献标记：AI 提交的 issue 与 PR 标题以 `[AI Generated][<类型>]` 开头。类型是大写标签，issue 用 `[BUG]`、`[FEAT]`，PR 用 `[FEAT]`、`[FIX]`、`[DOCS]`、`[CHORE]`、`[TEST]`。

## 合并请求（PR）

- 创建：`gh pr create --base main --title "..." --body-file body.md`。正文按 `.github/pull_request_template.md` 的节填写，描述里写 `Fixes #<number>` 会自动关联并关闭 issue。
- 读状态：`gh pr view <number> --json state,mergeable,statusCheckRollup`。
- 等评审与检查：先 `bash docs/agents/pr-status.sh <编号> review`，评审到达即退出；再对同一 head 跑 `bash docs/agents/pr-status.sh <编号> checks`。不要用 `all`，也不要用 `gh pr checks <编号> --watch`，原因见“等待评审与检查”。`gh pr checks <编号>` 只反映 PR 页面上可见的检查。
- 评论、评审、打标签：`gh pr comment`、`gh pr review --approve|--request-changes`、`gh pr edit --add-label`。
- 分支落后时先更新再重走评审：`gh pr update-branch <编号>`，随后按上一行两段式重跑 `review` 与 `checks`。更新分支是向 PR 分支推送，旧的批准会失效。
- 合并（squash）：

  ```bash
  gh pr merge <编号> --squash --delete-branch \
    --subject "feat(core): 一句话改动 (#<编号>)" --body-file body.md
  ```

  必须显式给 `--subject`，否则 squash 提交标题取 PR 标题（含 `[AI Generated][...]` 前缀），与仓库历史的 `类型(范围): 描述 (#iid)` 格式不符。

## bot 评审

本仓库的 PR 由 `cislunarspace-bot` 评审。bot 只读 diff 与周边代码，不运行测试、构建或脚本，测试与检查以 CI 的 lint、check、test 三个作业为准。

触发条件：PR 的 `opened`、`reopened`、`ready_for_review`、`synchronize`（推送新提交）事件。草稿 PR 与 bot 自己开的 PR 不评审。评论里出现“重新评审”“复审”这类明确要求再审的词会排入一轮，作者与维护者不 @ bot 也行。只 @ bot 是提问，bot 只读回答，不触发评审。

bot 在评审开始时按改动类型给 PR 打 `kind/*` 标签（`kind/feature`、`kind/bug-fix`、`kind/doc`、`kind/testing`、`kind/cleanup`、`kind/dependency`）与 `area/*` 标签，仓库里要有这些标签。

评审正文依次是 `## 结论`、`## 改动`、`## 意见`、`## 未做`，没有行内意见时省略 `## 意见`。判定句有三种。可合并时是 `可以合并。` 或 `可以合并，另有 N 条建议不影响合并。`。要求修改时是 `改掉下列各项后可合并。` 或 `改掉 N 条阻塞、M 条应改后可合并。`。需要维护者决定时是 `需要维护者决定是否纳入。`。

行内意见以 `阻塞项：`、`应改项：`、`建议：` 开头。有前两类意见时结论一定是要求修改，bot 提交 `CHANGES_REQUESTED`。两类都没有时结论是批准或评论，bot 相应提交 `APPROVED` 或 `COMMENTED`，`COMMENTED` 不算批准。`建议` 不改变结论。GitHub 上 bot 提交评审时不解决新开的建议会话，要到下一轮评审不再报出这条意见时才由 bot 标为已解决，规则集要求会话全部解决时得当轮由人处理。

上一轮的意见这一轮仍然成立时，bot 在原会话里回复，原会话已解决的会重新打开。上一轮的意见这一轮不再报出时，bot 把原会话标为已解决。

以“已收到”开头的评论是排队回执，不是结论，判定以带 `## 结论` 的评审为准。同一 PR 的评审、回答、补充共用一个队列位，串行执行。评审进行中推送新提交时，当前这一轮停止，不发布旧 head 的结论，改以新 head 重新评审。

评审结论跟着最后一轮 diff 走。推送后旧的批准会因规则集的 `dismiss_stale_reviews_on_push` 失效，要重新评审。

bot 在评审线程里的回复是一条正文为空的 `COMMENTED` 评审，不带结论。是否批准只看算数的评审：过滤 bot 用户名与 `commit_id`，略去正文为空的 `COMMENTED`，在其余评审里取最后一条，状态为 `APPROVED` 才算批准。取法写在 `ci/bot-review.sh`，复合动作 `require-bot-approval`、`review-gate` 与 `docs/agents/pr-status.sh` 都调用它。

### 等待评审与检查

等待时不按时间戳判断。GitHub API 返回 UTC 时间，本地 `date` 用本地时区，两边直接比较会漏掉刚到的事件。评审按 `commit_id` 对齐 PR 当前的 `headRefOid`，检查按 `headSha` 对齐当前 head。

bot 批准当前 head 后，`review-gate` 工作流在 PR head 分支上派发 `ci.yml`，等运行结束（最长 15 分钟）后把 `lint`、`check`、`test` 的结论写成 head 的 commit status，必需检查由这些 status 满足。`gh pr checks --watch` 的问题在时序：它只等启动时已经出现的检查，审批后最初只有派发作业一个检查，等它完成就提前返回，此时必需检查还没出齐，不能用它判断齐备。

用 `docs/agents/pr-status.sh` 等待：

```bash
bash docs/agents/pr-status.sh <编号> review   # 等当前 head 的 bot 评审，评审一到就退出
bash docs/agents/pr-status.sh <编号> checks   # 等派发的 ci.yml 与三个必需检查
bash docs/agents/pr-status.sh <编号> all      # 先评审后检查，同一个进程
```

分两段调用，不用 `all`。调用方只有在进程退出时才拿到结论，`all` 把评审与检查串在同一个进程里，bot 的结论要等 CI 跑完才随进程一起交回，表现为“bot 早已回复却迟迟没收到”。先跑 `review`，它在评审到达的那一刻退出；再对同一个 head 跑 `checks`。

退出码 0 表示齐备，1 表示阻塞或失败，124 表示超时。bot 提交 `CHANGES_REQUESTED` 时输出评审正文。脚本默认每 20 秒轮询一次，总超时 30 分钟，可用位置参数改。等待期间 head 变化时，脚本自动改等新 head，不按旧 head 报成功。

两处查询都不依赖本地窗口大小，避免“运行或评审一多就查不到”：

- 评审走 `ci/bot-review.sh`，按 bot 用户名与 `commit_id` 过滤，`--paginate` 逐页读完全部评审，取最后一条算数的。
- 派发的 CI 运行按 `head_sha` 与 `event=workflow_dispatch` 向 `actions/runs` 查询，再按 `path` 选出 `ci.yml`，不用 `gh run list` 的最近窗口。这一条是服务端过滤、单页上限 100 条；同一提交的派发运行远少于该上限，没有翻页。

### 合并前的会话

`main` 的规则集要求评审会话全部解决，未解决时会阻止合并并提示 `A conversation must be resolved before this pull request can be merged.`。bot 提交评审时不解决自己新开的建议会话，下一轮评审不再报出时才由它标为已解决；采纳或驳回意见后由作者本轮解决，不留到下一轮。

```bash
# 列出未解决的会话
gh api graphql -f query='query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){pullRequest(number:$number){reviewThreads(first:100){nodes{id,isResolved,comments(first:1){nodes{path,author{login}}}}}}}}' \
  -F owner=<所有者> -F name=<仓库> -F number=<编号>

# 逐条解决：回复依据之后用会话 id 调这个名字的 mutation
gh api graphql -f query='mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{isResolved}}}' -f id=<会话 id>
```

解决前先在该会话里回复：采纳的写明改了哪里，驳回的写明依据。会话只标为已解决不算回复。

## CI 与检查

`.github/workflows/ci.yml` 跑 lint、check、test 与平台骨架作业（check-windows、build-linux-arm64），test 用 PostgreSQL 16，必需检查只有前三个，骨架作业不进门槛。触发方式：`main` 与 `v*` 标签的推送直接触发；PR 推送不启动 CI，等 bot 批准后由 `review-gate` 派发，派发的每个作业都带 `require-bot-approval` 校验，确认派发的 head 与 bot 批准的 head 一致。

## 合并约定

合并方式：`squash`。仓库设置只允许 squash，合并后自动删除源分支，PR 分支落后时可用更新分支按钮。squash 合并后本地分支不在 base 历史中，删除用 `git branch -D`。

`main` 的规则要求：至少一个拉取请求、一个批准、线性历史、所有会话解决、`lint`、`check`、`test` 三个状态检查通过、分支与 `main` 同步。PR 作者不能自我批准，AI 写的 PR 由 `cislunarspace-bot` 或另一位协作者批准。管理员不绕过规则，检查不过时先改代码。

## 分支规则

`main` 的规则集定义在 `.github/rulesets/main.json`，包括禁止删除与强制推送、要求线性历史、要求拉取请求、要求一个批准、要求会话解决、只允许 squash 合并、要求三个必需状态检查：`lint`、`check`、`test`。

规则集 `no-force-push.json` 面向全部分支，禁止非快进更新（强推），评审分支同样不可强推，修订以追加提交的方式推送。分支删除不在其管辖内，由各分支自己的规则与仓库设置决定。

规则集文件的改动合入默认分支后再同步线上规则集。`main.json` 更新既有规则集，`no-force-push.json` 首次合入时以 `POST` 新建。同步前先读线上规则集与文件比对，差异确认后写入，最后读回确认：

```sh
gh api repos/ouyangjiahong26/invoice-manager/rules/branches/main
id=$(gh api repos/ouyangjiahong26/invoice-manager/rulesets --jq '.[] | select(.name=="main") | .id')
gh api -X PUT "repos/ouyangjiahong26/invoice-manager/rulesets/$id" \
  --input .github/rulesets/main.json
gh api repos/ouyangjiahong26/invoice-manager/rulesets --jq '.[] | [.name,.enforcement] | @tsv'
```

首次合入 `no-force-push.json` 时线上还没有这条规则集，用 `POST` 新建：

```sh
gh api -X POST repos/ouyangjiahong26/invoice-manager/rulesets \
  --input .github/rulesets/no-force-push.json
```

## PR 作为分诊渠道

PR 作为请求渠道：否。外部贡献先开 issue，再按 issue 的流程处理。

## 编号空间

GitHub 的 issue 与 PR 共用一个编号序列，`#42` 可能是其中任一。解析引用时运行 `gh api "repos/ouyangjiahong26/invoice-manager/issues/42" --jq '.pull_request != null'`，结果为 `true` 的是 PR。不要按编号猜类型。

## 工作状态

项目没有看板，状态只用标签表达。分诊后按 `/triage` 的角色与流转规则打状态标签，不做额外的状态字段同步。分诊角色到标签字符串的映射见 `docs/agents/triage-labels.md`。

## 历史归档

2026-12 之前的 issue 与 MR 在旧的自建 GitLab 上只读保留，不再新增。编号在新的 GitHub 仓库里从 1 开始，旧编号只作历史记录。

## 当技能说“发布到 issue tracker”时

创建一个 GitHub issue（见“约定”一节的创建命令）。

## 当技能说“获取相关工单”时

运行 `gh issue view <number> --json title,body,labels,comments`。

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
