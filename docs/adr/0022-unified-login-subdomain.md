# ADR 0022：login 子域作为统一登录入口

状态：已被取代（见 ADR 0024）

## 背景

登录入口寄生于报销业务。其他子域（mineru、download 的 `/mineru/`）把未登录请求 302 到 invoice 的登录页，该页标题与品牌都是“报销管理”，跨站用户以为进错了系统（ADR 0018 只解决了回跳与身份透传，没有解决品牌）。退出只接受 POST，站外页面无法发起，用户被留在别的系统里找退出按钮。

## 决策

1. 新增 `login.cislunarspace.cn` 作为统一登录入口。仍是同一个 Django 进程（gunicorn 8100），不新建服务。边缘 nginx 在该域只放行 `/accounts/login/`、`/accounts/logout/`，其余路径 302 回 invoice 域，避免出现第二个业务入口。
2. 登录页去业务化：base 模板的顶栏包成 `appbar` 块，登录页置空该块；标题改为 `cislunarspace`，正文标题“统一登录”；带站外 next 时在表单下方显示要返回的主机名，让跨站回跳可见、可核对。
3. `LogoutView` 子类化，站外回跳白名单与登录共用 `LOGIN_REDIRECT_ALLOWED_HOSTS`，未带 next 时回到登录页。
4. mineru 与 download 两个 vhost 的未登录跳转改指 login 域。`session-check` 与 `X-User` 透传机制不变。

## 取舍

- 同一进程，invoice 故障时登录仍不可用，单点没有消除。彻底解耦需要独立认证服务与账号迁移，当前三个消费站、管理员手开账号的规模下成本远超收益。
- 登录页失去报销业务语境，invoice 自己的用户也在同一页登录。账号规则（姓名拼音加年级）是平台约定而非业务文案，保留在页面上。
- login 域不放行业务路径，未带 next 的登录落在登录页本身而不是看板，需要业务页面的用户从 invoice 域进入。

## 后果

- `DJANGO_ALLOWED_HOSTS` 与 `DJANGO_CSRF_TRUSTED_ORIGINS` 需包含 login 域；CSRF 源另加 mineru 域，供 mineru 页内表单直接 POST 退出（cookie 挂 `.cislunarspace.cn`，跨子域属同站请求）。
- `LOGOUT_REDIRECT_URL` 默认登录页，退出后无 next 不再落到 405。
- 证书与 DNS 为新子域各一条，acme http-01 续期与其它子域一致。
