# 报销管理系统（invoice-manager）

[![CI](https://github.com/ouyangjiahong26/invoice-manager/actions/workflows/ci.yml/badge.svg)](https://github.com/ouyangjiahong26/invoice-manager/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![Django 6.1](https://img.shields.io/badge/Django-6.1-green)

面向学生组织的报销管理系统。学生自助提交报销条目，AI 识别发票与支付凭证并回填金额与单号，组内共享表格视图完成审核与结算，按批次一键导出用户格式 Excel 与票据 zip。

## 业务场景

### 学生提交一条报销

登录后新建条目，上传发票与支付记录，识别结果自动回填金额、发票号码与平台单号。实付款必须有不低于发票净额的支付侧附件，缺支付记录时用对公转账凭证补齐。保存前页面提示警告，不阻断，审核时会看到同一套结论。

### 管理员按批次审核与导出

同一组的条目在一张表里排队，按类别与付款人聚拢。行内改审核状态、换付款人、拖拽调序，批语必填。上报后条目内容冻结，款项逐条登记到账、财务退回或不再上报，全部结清自动归档。导出按批次生成 Excel 汇总、发票号码台账与盖了序号与平台单号的票据 zip。

### 混合票据整批上传

`/items/batch/` 支持一次拖进一批发票、支付截图、退款记录与证明材料。逐张识别类型与字段，按单号互证、退款挂组与金额兜底做确定性配对，配不上的交给配对智能体多轮重读。分组预览页确认后才写库，缺支付侧的发票组不能提交。

### 页面内的 AI 助手

右下角助手按用户指南解释报销规则与系统用法，只读，不查条目、附件与批次，不代用户操作。

## 生产运行情况

自 2026 年 9 月起在生产环境持续运行，截至 2026 年 12 月 9 日：

- 累计 23 个报销批次，其中 9 个完成结算归档
- 492 条报销条目，478 条已通过审核
- 495 张发票、531 条支付记录、42 份证明材料
- 实付合计 113,997.42 元，已通过 108,951.92 元
- 3 个组、60 个账号

统计口径：运行起点取最早条目的创建时间，金额取条目实付合计，全部数字来自生产库聚合查询，不含个人明细。

## 技术形态

Django 6.1，全函数视图加 Django 模板，服务端渲染，无前端构建链。项目配置包 `config`，唯一 app `core`，中文界面。数据库缺省 SQLite，生产可切 PostgreSQL。模型调用走 DeepSeek，密钥留空时识别、配对与助手整体关闭，系统其余部分照常可用。

附件全部经 `file_serve` 鉴权下发，`/media/` 不设静态路由。可见范围、编辑与结算权限集中在 `core/access.py`，警告类业务规则集中在 `core/validation.py`。

## 界面预览

![表格视图](docs/images/preview-board.png)

![条目侧边栏](docs/images/preview-form.png)

## 宣传片

60 秒横版，无旁白，配 BGM、字幕与音效，画面取自演示数据的页面采集。成片挂在 [Release](https://github.com/ouyangjiahong26/invoice-manager/releases/tag/promo-60s-2026-12) 上，渲染工程在 [`video/`](video/)，终端检查命令是 `npm run check:film`。

## 快速开始

```bash
uv venv --python 3.12
uv pip install -r requirements.lock
DEBUG=1 uv run python manage.py migrate
DEBUG=1 uv run python manage.py runserver   # http://127.0.0.1:8000/
```

首次进入用 `python manage.py createsuperuser` 建管理员账号，在 `/admin/` 建组并开通成员。需要演示数据时执行 `DEBUG=1 uv run python manage.py seed_demo_data --reset`，账号与密码见命令输出。

## 部署

生产需要显式提供 `DJANGO_SECRET_KEY`、`DJANGO_ALLOWED_HOSTS`、`DATABASE_URL` 与 `DJANGO_MEDIA_ROOT`，用 gunicorn 或等价 WSGI 服务器承载，通过 HTTPS 反代提供访问。完整变量清单、发布步骤与定时任务见 [`docs/deployment.md`](docs/deployment.md)。

`manage.py` 不读取 `.env`。用 systemd 的 `EnvironmentFile` 或等价机制注入环境变量，手动执行迁移前先加载。

## 账号与组

管理员在 `/admin/` 建组，组页面可直接选成员，一人可属于多个组。批次建在组下，提交时可选本组未上报批次，缺省取最近创建的未上报批次。非管理员只能看到自己所属组的批次、条目与附件，管理员看全部组。组设置可开启成员自助，开启后成员可以创建自己的批次，并审批自己批次中的条目。

## 配置

全环境变量驱动，均可缺省，完整清单见 `config/settings.py`。常用的几项：

- `DEEPSEEK_API_KEY` 为空时识别、配对与 AI 助手整体关闭
- `ASSISTANT_ENABLED` 默认在配置密钥时开启，设为 0 可单独下线助手
- `EXPECTED_INVOICE_TITLE` 与 `EXPECTED_INVOICE_TAX_ID` 非空时启用抬头与税号校验
- `APP_BRAND_NAME`、`APP_BRAND_LOGO`、`APP_BRAND_LOGO_DARK`、`APP_FAVICON`、`APP_PROMO_COVER` 控制品牌与图标，缺省用仓库自带素材，留空则只显示文字品牌名
- `DJANGO_BRANDING_STATIC_DIR` 指向自己的品牌素材目录，作为 collectstatic 的额外源
- `APP_REPO_URL` 指向公开仓库，缺省为空，页面不显示仓库入口

走统一登录时再配 `OIDC_ISSUER`、`OIDC_CLIENT_ID` 与 `OIDC_CLIENT_SECRET`，只配客户端 ID 不配签发方会在启动时被拦住。

## 工程规范

开发命令见 [`docs/development.md`](docs/development.md)，测试见 [`docs/testing.md`](docs/testing.md)，架构与领域约定见 [`docs/architecture.md`](docs/architecture.md)，术语见 [`GLOSSARY.md`](GLOSSARY.md)，设计决策见 [`docs/adr/`](docs/adr/)，参与方式见 [`CONTRIBUTING.md`](CONTRIBUTING.md)。

## 许可

[Apache License 2.0](LICENSE)，版权与署名见 [NOTICE](NOTICE)。内置的中文字体是 Noto Sans SC，SIL Open Font License 1.1，全文见 `core/fonts/OFL-NotoSansSC.txt`。
