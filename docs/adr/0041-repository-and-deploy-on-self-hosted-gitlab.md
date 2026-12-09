# ADR-0041: 仓库与部署迁移到自建 GitLab

日期：2026-11-23　状态：已接受

## 背景

仓库、issue、MR、CI 与 Release 原在极狐 GitLab（jihulab.com），生产部署也从极狐拉取。现在已有自建 GitLab 实例 `gitlab.cislunarspace.cn`，部署在腾讯云跳板机上，数据、账号与备份都由自己掌握。继续留在极狐意味着代码与开发记录存放在第三方托管服务，CI 依赖外部共享 Runner。

## 决策

- 自建实例 `cislunarspace/invoice-manager` 成为唯一权威仓库，极狐项目停止推送。
- 迁移用 GitLab 项目导出与导入完成，导出带上 git 历史（全部分支、标签与 MR 引用）、issue、MR、评论、标签、看板与上传附件。导入后 issue 与 MR 编号不变。
- 本地 `origin` 指向新仓库，走 HTTPS，凭据用 git credential store 保存。旧 remote 删除。
- 生产服务器 `/home/ubuntu/invoice-manager` 的 `origin` 改指新仓库，认证用新项目上新建的只读 deploy token（用户名 `baoxiao`，`read_repository` 范围）。旧极狐 deploy token 吊销。
- CI 由本机（工作站）已有的 GitLab Runner 执行。为项目新建 docker executor runner，跑未打标签的作业，`.gitlab-ci.yml` 不改。
- 新实例迁移时没有评审 bot，合并前只等 CI 与人工审查。（已由 ADR-0043 修订：实例随后接入 `cislunarspace-bot`，合并前同时等 CI 与 bot 结论。）

## 后果

- issue、MR 编号与历史评论在新实例可查，站内链接继续有效。
- 部署流程不变，仍是 `git pull` 加重启 `invoice-manager.service`，只换 remote 与令牌。
- 极狐项目保留为只读历史，不再同步，也不再作为备份。备份与可用性由自建实例负责。
- 文档中的 Issue tracker 主机、API 基址、看板地址与徽章同步改为新实例。
- runner 登记在本机并与实例绑定，换机器或重建实例时要重新登记。本机关机或断网时流水线排队。
