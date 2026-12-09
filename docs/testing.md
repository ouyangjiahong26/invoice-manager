# 测试

```bash
uv run python manage.py test --settings=config.settings_test          # 全量
uv run python manage.py test --settings=config.settings_test --parallel 4
uv run coverage run --source=core,config manage.py test --settings=config.settings_test
uv run coverage report -m      # 终端逐文件覆盖率与未覆盖行
uv run coverage html           # 浏览器打开 htmlcov/index.html
```

用 Django `TestCase`。测试设置（`config/settings_test.py`）在开发配置之上把密码哈希换成 MD5，减少用例创建账号的耗时。同时固定环境敏感配置（OIDC、DeepSeek、反馈、宣传片门禁等）、固化当前接受的部署检查项（`SILENCED_SYSTEM_CHECKS`），其余继承开发配置。

测试数据库缺省为项目内 sqlite。设置 `TEST_DATABASE_URL`（专用变量，不读生产部署的 `DATABASE_URL`）指向 postgres:// 时，整套测试切到该 PostgreSQL 实例：CI 的 test 作业挂 `postgres:16` service 跑同一套测试，`select_for_update` 的行锁并发用例只在 PostgreSQL 上执行（sqlite 后端会跳过）。本地复现命令（#171）：

```bash
docker run -d --name invoice-test-pg -e POSTGRES_PASSWORD=postgres-test \
  -e POSTGRES_DB=invoice_test -p 5433:5432 postgres:16
TEST_DATABASE_URL='postgres://postgres:postgres-test@127.0.0.1:5433/invoice_test' \
  uv run python manage.py test --settings=config.settings_test
```

## 基类与隔离

`SubmissionTestCase` 为每个用例把 `MEDIA_ROOT` 与 `DELETED_BATCH_SNAPSHOT_ROOT` 隔离到仓库外的独立临时目录并覆盖全部子类，多进程 `--parallel` 运行互不影响，子类无需自建，基类自带的用例在每个子类校验隔离生效。基类还负责种入公共数据（类别、组、批次、账号）与禁止真实识别外呼的守卫。

## 外呼打桩

测试不得发起真实外呼：识别与配对入口用 `mock.patch` 打桩，`SubmissionTestCase` 会拦截未打桩的 `core.vision._post` 调用并判失败。助手测试用 `mock.patch` 打桩 `core.assistant._post`。`PROMO_GATE_ENABLED` 在测试设置里关闭，门禁用例用 `override_settings` 单独打开。

## 验收标准

真实报销批次按人名分文件夹整理，某人登录后把自己文件夹里的文件整批丢进批量提交，应全部正确识别并配对成组（对照人工最终整理版本判定）。验收数据私密，只放共享盘本地跑，路径与内容不入仓库、不上生产。端到端验证用 `scripts/smoke-drive.js` 驱动本地冒烟实例，做法见 [development.md](development.md)。
