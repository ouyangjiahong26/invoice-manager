# 报销管理系统（invoice-manager）

面向学生组织的报销管理系统。学生自助提交报销条目，AI 识别发票与支付凭证并回填金额与单号，组内共享表格视图完成审核与结算，按批次一键导出用户格式 Excel 与票据 zip。

## 生产运行情况

自 2026 年 9 月起在生产环境持续运行，截至 2026 年 12 月 9 日：

- 累计 23 个报销批次，其中 9 个完成结算归档
- 492 条报销条目，478 条已通过审核
- 495 张发票、531 条支付记录、42 份证明材料
- 实付合计 113,997.42 元，已通过 108,951.92 元
- 3 个组、60 个账号

统计口径：运行起点取最早条目的创建时间，金额取条目实付合计，全部数字来自生产库聚合查询，不含个人明细。

## 功能

学生登录后自助提交报销条目（发票、支付记录、退款记录附件，AI 识别回填金额与单号，页内预览核对加实付金额），在本组共享表格视图中查看与筛选（批次切换、行内编辑，staff 可拖拽调序、行内审核），点行打开侧边栏编辑详情。管理员按报销批次一键导出报销 Excel 与票据 zip。账号仅由管理员开通，开放注册已关闭。账号与批次按组隔离，管理员可同时管理多个组。

登录后可在页面右下角打开 AI 助手，按用户指南解释报销流程与系统用法。助手只读，不读取条目、附件或批次数据，不代用户操作。

批量提交（`/items/batch/`）支持混合上传一批票据：逐张自动识别类型与字段，确定性规则配对（单号互证、退款挂组、金额兜底），配不上时由配对智能体做多轮定向重读再配，最后在分组预览页人工确认。配不上支付侧的发票生成缺支付侧组，补传支付记录或对公转账凭证后才能提交。

## 技术形态

Django 6.1，全函数视图加 Django 模板，服务端渲染，无前端构建链。项目配置包 `config`，唯一 app `core`，中文界面。数据库默认 SQLite，生产可切 PostgreSQL。模型调用走 DeepSeek，密钥留空时识别、配对与助手整体关闭，系统其余部分照常可用。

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

## 账号与组

管理员在 `/admin/` 建组，组页面可直接选成员，用户页面也可勾选组，一人可属于多个组。批次建在组下，提交时可选择本组未上报批次，缺省取最近创建的未上报批次。非管理员只能看到自己所属组的批次、条目与附件，管理员看全部组。组设置可开启成员自助，开启后成员可以创建自己的批次，并审批自己批次中的条目。批次分未上报、已上报、已归档：上报后条目内容冻结，款项逐条标记到账、财务退回或不再上报，上报集合全部结清时自动归档。

## 配置

全环境变量驱动，均可缺省（完整清单见 `config/settings.py`）：`DEEPSEEK_API_KEY` 为空时 AI 识别整体关闭。`ASSISTANT_ENABLED` 默认在配置 `DEEPSEEK_API_KEY` 时开启，设为 0 可单独下线 AI 助手。`ASSISTANT_MODEL` 可选，为空时沿用 `DEEPSEEK_MODEL`。`EXPECTED_INVOICE_TITLE` 与 `EXPECTED_INVOICE_TAX_ID` 非空时启用对应校验。

品牌与仓库入口同样走环境变量：`APP_BRAND_NAME` 是顶栏与落地页显示的名称，`APP_BRAND_LOGO` 与 `APP_BRAND_LOGO_DARK` 是 static 路径，缺省用仓库自带素材，留空则只显示文字品牌名。换成自己的品牌时，把文件放进 `DJANGO_BRANDING_STATIC_DIR` 指向的目录，再用环境变量指过去。`APP_FAVICON` 是标签页图标，`APP_PROMO_COVER` 是落地页宣传片封面。`APP_REPO_URL` 指向公开仓库，缺省为空，页面不显示仓库入口。

生产部署还需要 `DJANGO_SECRET_KEY`、`DJANGO_ALLOWED_HOSTS`、`DATABASE_URL` 与 `DJANGO_MEDIA_ROOT`。走统一登录时再配 `OIDC_ISSUER`、`OIDC_CLIENT_ID` 与 `OIDC_CLIENT_SECRET`，只配客户端 ID 不配签发方会在启动时被拦住。

## 工程规范

开发命令见 `docs/development.md`，测试见 `docs/testing.md`，架构与领域约定见 `docs/architecture.md`，术语见 `GLOSSARY.md`，设计决策见 `docs/adr/`。

## 许可

[MIT](LICENSE)。内置的中文字体是 Noto Sans SC，SIL Open Font License 1.1，全文见 `core/fonts/OFL-NotoSansSC.txt`。
