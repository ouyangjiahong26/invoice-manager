# ADR 0024：接入 cislunarspace-login 统一登录（OIDC）

状态：已接受
日期：2026-11-10
相关 ADR：取代 ADR 0022（login 子域作为统一登录入口），修订 ADR 0018（跨子域统一登录与身份透传）

## 修订（2026-11-23）

统一登录平台的用户入口从 `login.cislunarspace.cn` 迁到 `accounts.cislunarspace.cn`，旧域名以 301 跳转。OIDC 客户端的令牌兑换用 POST，`urllib` 跟随 301 时把请求降级成 GET 并丢弃表单体，令牌端点返回 404，登录回跳一律 502。`OIDC_ISSUER` 默认值与生产配置改为 accounts 子域，授权、令牌与 userinfo 直接走新域名，不再经过跳转。下文决策与后果里写 `login.cislunarspace.cn` 的位置，身份源域名以本节为准。故障成因与修复见 `CHANGELOG.md` 的 1.13.0 修复段。

## 背景

统一登录平台 cislunarspace-login 已上线，主站、mineru 与文档站都经 Casdoor 的 forward-auth 门控，本站仍是自有口令体系：`/accounts/login/` 表单、`session-check` 给 nginx 的 `auth_request` 用、login 子域把登录页借给本站渲染。结果是同一批人在 Casdoor 与 Django 各有一套口令，登录入口有两个，账号开通要两边各做一次。

ADRs 0018 与 0022 是在没有身份提供方时的折中：共享父域 session cookie，靠 `session-check` 做边缘鉴权。它们的前提（本站同时承担身份源）已经不成立。

## 决策

1. 本站改为标准 OIDC 客户端，身份源唯一是 `login.cislunarspace.cn`。授权、令牌兑换与 userinfo 拉取在 `core/oidc.py`，授权码流程带 state 与 PKCE（S256）。
2. 按 userinfo 的 `preferred_username` 映射到本地 `auth_user`，不自动建号。用户名与 Casdoor 一一对应，`Batch`、`Item`、`AuditLog` 的外键不变。
3. 开启 Django 的 `LoginRequiredMiddleware`，未登录访问一律跳 `/oidc/start/`，`next` 回到原页面。
4. 本地登录页保留为管理人员应急入口，默认只接受 `is_staff` 账号。身份提供方故障时管理员仍可自救，普通账号在此登录会被拒绝。本地开发需要普通账号口试时显式打开 `OIDC_ALLOW_LOCAL_LOGIN`，该开关与凭据是否配置无关。
5. 退出先清本地会话，再跳 Casdoor 的 RP-initiated logout，结束 SSO 会话。
6. `session-check` 保留且不要求登录：`download` 镜像站的 nginx 仍用它做 `auth_request`，需要稳定的 204 与 401 语义。

## 备选

- 边缘 forward-auth 加信任 `X-Forwarded-User` 头：需要 nginx 在业务层前注入身份，并要求应用永久不能直连，身份建立在网络边界上，审计面更大。仅在 OIDC 短期做不出来时作为过渡，本轮不采用。
- 引入 `mozilla-django-oidc`：该库对 Django 6 的支持未经验证，而流程只有三段请求，自己实现更可控，也省一个依赖。
- 保留双轨登录：与统一登录的目标相反，用户还要记两套口令。

## 后果

- 口令不再由本系统签发与校验，账号开通与停用只在 Casdoor 一处操作。旧 Django 口令对普通账号失效，staff 账号仍保留。
- 登录可用性依赖 Casdoor 与 `login.cislunarspace.cn` 的网络连通，故障时普通用户无法登录，staff 可走应急入口。
- ADR 0022 的 login 子域不再由本站渲染，该页面的品牌与回跳逻辑随之作废；ADR 0018 的 `session-check` 与 `X-User` 透传继续供 download 使用。
- 部署时 Casdoor 的 `app-invoice` 应用须在 Redirect URIs 中登记退出回跳地址 `https://invoice.cislunarspace.cn/` 与 `https://download.cislunarspace.cn/`，与登录回调 `https://invoice.cislunarspace.cn/oidc/callback/` 并列。回跳地址由 `core/views.py` 的退出视图按当前请求主机生成，凡由本站服务的域都要登记。缺少时 `/api/logout` 返回 `Redirect URI: <地址> doesn't exist in the allowed Redirect URI list`，中文请求显示“重定向 URI：<地址>在许可跳转列表中未找到”，浏览器停在 JSON 错误页。
- 登录页模板 `core/login.html` 只服务应急入口，普通用户从此不再接触。
