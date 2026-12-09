# ADR-0018: 跨子域统一登录与身份透传

日期：2026-11-05　状态：已接受

## 修订（2026-11-10）

登录态改由 cislunarspace-login 的 OIDC 流程签发，本 ADR 里的登录页渲染随 ADR 0022 一并失效。`LOGIN_REDIRECT_ALLOWED_HOSTS`（环境变量 `DJANGO_LOGIN_REDIRECT_HOSTS`）并未作废，改为供 OIDC 回跳与退出回跳的 `next` 校验使用。`session-check` 与 `X-User` 透传继续保留，供 download 的 nginx `auth_request` 使用，见 ADR 0024。

## 背景

`mineru.cislunarspace.cn` 是独立服务，经反向隧道接到另一台机器，没有自己的账号体系。两个子域共享挂在父域的 session cookie（ADR-0009 的 `DJANGO_COOKIE_DOMAIN`），mineru 侧 nginx 用 `auth_request` 调本项目的 `/accounts/session-check/` 判断是否登录。上游服务还需要知道当前用户是谁，且不能采信客户端自报的身份。登录后要回到 mineru，Django 的登录页必须接受站外 `next`。

这套接线此前只存在于服务器上：`config/urls.py` 与 `core/views.py` 有未提交改动，注释还是 GBK 乱码，没有测试，也没有文档。

## 决策

- `session-check` 已登录返回 204 并带 `X-User: <username>`，未登录返回 401。它只服务 nginx 的 `auth_request` 子请求。
- 边缘 nginx 用 `auth_request_set $auth_user $upstream_http_x_user` 取值，再以 `X-Forwarded-User` 注入上游，覆盖客户端同名头，身份只来自服务端会话。
- 登录回跳白名单由 `DJANGO_LOGIN_REDIRECT_HOSTS`（逗号分隔）配置，登录视图在请求时读取，默认空表示只允许本站。
- 不引入 SSO 协议，不新增服务间凭据，只复用同一份 session。

## 后果

- 未配置白名单的环境行为不变，站外 `next` 一律回落到登录后的默认页。
- 部署 mineru 时需要 `DJANGO_LOGIN_REDIRECT_HOSTS=mineru.cislunarspace.cn`，其余环境不用配。
- `X-User` 只对 nginx 子请求有意义。客户端直接请求该端点只能拿到自己的用户名，不泄露他人身份。
- nginx 配置不进仓库，变更记录在本 ADR 与服务器 vhost。
