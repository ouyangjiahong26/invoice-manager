# 安全策略

## 报告漏洞

请使用 GitHub 的私密漏洞报告，在仓库的 Security 页选 Report a vulnerability，不要开公开 issue 或在 PR 里讨论漏洞细节。收到报告后会尽快确认与修复。

## 处理范围

本系统处理发票、支付凭证与个人信息，以下问题按漏洞对待：越权读取或下载他人附件、绕过登录与统一登录回跳校验、导出接口泄露其他组数据、模板注入导致的信息泄露。

## 部署方的责任

生产部署需要自行设置 `DJANGO_SECRET_KEY`、`DJANGO_ALLOWED_HOSTS` 与 `DATABASE_URL`，并通过 HTTPS 反代提供访问。媒体目录不要交给 nginx 直接下发，附件一律走 `file_serve` 鉴权。
