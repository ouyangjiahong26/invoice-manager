# ADR-0017: 仓库与部署全面迁移到极狐 GitLab

日期：2026-11-05　状态：已接受

## 背景

仓库原先托管在 GitHub，CI 与 Release 走 GitHub Actions。迁移到极狐 GitLab 后（#61），issue、MR、流水线与发版都已在极狐，但生产部署仍从 GitHub 拉取。GitHub 仓库没有同步迁移后的提交，`git pull` 显示已是最新却拿不到新代码；服务器也没有极狐凭据，SSH 公钥未授权，HTTPS 拉取要交互输入账号密码。结果是合并到极狐的修复无法上线。

## 决策

- 极狐 `cislunarspace/invoice-manager` 是唯一权威仓库，issue、MR、CI、Release 都在极狐。
- 生产服务器 `/home/ubuntu/invoice-manager` 的 `origin` 指向极狐仓库，用只读 deploy token（`read_repository` 范围）认证，不另配 SSH 部署密钥。部署仍是 `git pull` 加重启 `invoice-manager.service`（2026-11-17 目录由 `/home/ubuntu/baoxiao` 改为 `/home/ubuntu/invoice-manager`，systemd 单元由 `baoxiao.service` 改为 `invoice-manager.service`，数据库名仍为 `baoxiao`）。
- GitHub 仓库停止同步，不再作为镜像或备份。GitHub 专属的自动化配置 `.github/dependabot.yml` 删除。

## 后果

- 部署恢复可用的 `git pull`，上线前提是改动已合并到极狐 `main`。
- deploy token 以用户名加密码的形式写在服务器 `.git/config` 的 remote URL 里，只读、可单独吊销。需要轮换时在项目设置里重建 token 并更新 remote，不涉及代码改动。
- GitHub 仓库冻结在 `3d00b2b`。历史 issue 与 Release 不迁回，查历史改看极狐。
