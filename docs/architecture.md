# 架构与领域

这一篇讲报销管理系统的模块划分、页面与数据流、条目与批次的领域约定、目录结构与代码约定。面向用户的报销规则与系统用法见 [user-guide.md](user-guide.md)，术语对照见根目录 [GLOSSARY.md](../GLOSSARY.md)，架构决策见 [docs/adr/](adr/)，开发命令见 [development.md](development.md)，测试见 [testing.md](testing.md)，部署见 [deployment.md](deployment.md)。

## 系统概览

报销管理（发票报销管理）服务学生组织的报销流程：账号由管理员在后台开通（用户名 = 姓名拼音+年级）并归入组（一人可属多组）。学生登录后自助提交报销条目（发票、支付记录、对公转账凭证、私对公转账凭证、退款记录附件 + AI 识别回填 + 实付金额），在本组共享表格视图中查看与筛选（批次切换、行内编辑，学生限改己行），点行打开侧边栏承载新建、编辑、附件与留痕。管理员在表格内审核（改状态、付款人）、拖拽调序、按报销批次一键导出用户格式 Excel（按类别小记+合计）与票据 zip。管理员看全部组，其他用户只看自己所属组。开启成员自助的组，成员可自建批次并审批自己批次中的条目。开启成员只看自己批次的组，组内非管理员只能看到、提交自己创建的批次（ADR-0025）。组可指定发票管理员，在批量上传页替任意付款人上传条目，付款人可以没有账号（ADR-0027）。登录后提供只读 AI 助手，依据 user-guide.md 解释报销规则与系统用法（ADR-0020）。登录后每个会话首次进入先播 60 秒宣传片，可随时跳过（ADR-0044）。开放注册已关闭（ADR-0003）。

## 技术形态

Django 6.1 项目，项目配置包 `config`，唯一 app `core`，全函数视图 + Django 模板，服务端渲染，无前端构建链。中文界面（`zh-hans`）。

```
浏览器 ──登录──> core.views（函数视图）
  │                     ├─ board：按本组批次展示表格视图（序号=导出序号，?batch=&batch_state=（unarchived、draft、submitted、archived、all，缺省或无法识别时取默认组合 unarchived）&status=&settlement=&category=&payer=&q= 筛选）
  │                     ├─ item_create/item_update/item_panel：侧边栏新建/编辑（ItemPanelForm + 多附件上传 invoices/payments/transfers/personal_transfers/refunds/orders/supports/items），新建时提交到指定批次，未指定则取最近未上报批次，侧边栏显示目标批次；保存后条目或拆分组必须至少有一份付款凭证附件（支付记录、对公转账凭证或私对公转账凭证），否则拒绝，见 ADR-0048；付款人姓名与账号全员可填，留空或填本人姓名按提交者本人记账（ADR-0054）；识别发票后可点采用服务端给的明细与类别建议
  │                     ├─ item_split：未上报批次按发票拆成两条目，实付按发票净额（发票合计减优惠加扣款）比例分摊，绑定到被移出发票的调整随发票移动，两条目共享 split_group，校验按组汇总
  │                     ├─ item_field_update/item_bulk_category/item_reorder/batch_add/batch_report/batch_withdraw/batch_unarchive：表格行内单字段保存 / 批量改类别（整批可编辑才执行，落到目标类别末尾） / staff 类别内拖拽调序 / staff 或自助组成员选组建批 / 上报批次 / 撤回上报 / 解除归档
  │                     ├─ item_settlement/item_bulk_settlement：行内与侧边栏更新单条结算，已上报未归档批次按同一状态、日期或原因批量更新已通过条目，拆分组按整组应用，整批校验后在同一事务写入并只检查一次自动归档
  │                     ├─ item_review：批次创建者、上传者或 staff 改审核状态，审核意见必填
  │                     ├─ attachment_update/attachment_delete：已保存附件行内编辑/删除
  │                     ├─ file_serve：/items/attachments/<pk>/file/ 鉴权下发（ADR-0002），限本组、付款人本人或管理员
  │                     ├─ prefill：附件文件送 DeepSeek 识别，结果回填 JSON（无状态），PDF/图片按内容魔数分流（ADR-0011），PDF 按页路由：文本页走文本接口、扫描页渲染成图，页数 10 页与文本量 20000 字超限拒绝并提示拆分，一个文件多张发票或多种票据类型标存疑提示拆页（ADR-0051）；PDFium 调用在进程内互斥锁内串行化、模型调用不占锁（ADR-0045）
  │                     ├─ 批量配对 /items/batch/：依次为 stage 暂存上传、detect 逐张识别（可带 kind 按指定类型重识别）、pair 规则配对（含平台订单截图按同单号挂组、证明材料金额与候选材料均唯一时挂组，响应含本批次疑似重复组，依据同文件哈希、同发票号码、同支付单号或商户单号，单号证据只在同类型内比对，只提示与删除清理，不改变配对规则）、响应另含平台订单截图与证明材料的归属建议（摘要作为证据发给模型，订单截图目标为发票加付款凭证组，证明材料目标为含发票的组，由未配对区点选确认，见 ADR-0034、ADR-0035）、agent-round 配对智能体多轮定向重读（ADR-0008，重读发票、支付与带单号的证明材料，含已成组支付记录的平台单号为空或格式不符时补号、改号）、submit 按组建条目。batches 供切组页内换批次候选（切组不整页跳转，配对结果保留）、state 保存页面配对状态到会话（刷新或重新进入按 active_session 恢复，恢复后配对报告需重新核对）、流程条可回退到上传、识别、配对（回退丢弃配对结果与分组调整，保留卡片上已识别的类型、金额、单号与摘要，已删除的文件不回退，未配对状态写回会话，重新识别可整批重读；已配对后追加文件同样复位到配对步骤，暂存失败保留原分组）、file 下发暂存文件预览、delete 删除暂存文件（单张删除与文件卡片区批量删除共用该端点，均限会话归属用户，删除见 ADR-0047）。提交时所有成员可为每组指定付款人，付款人可以是账号或任意姓名，分组付款人必填（前端以提交者姓名预填），填本人姓名且未关联账号按提交者记账（ADR-0027、ADR-0054）。单边发票组只在预览中展示，缺付款凭证附件的组不能提交，补传付款凭证后才能继续（ADR-0048）。对公转账凭证与私对公转账凭证按付款凭证参与金额配平、退款挂组与证明材料金额命中，没有平台单号与商户单号（ADR-0048、ADR-0057）。平台订单截图与证明材料按规则挂组（ADR-0029、ADR-0035），实物图不参与配对，手动加入组（ADR-0028）。配对响应为成组与单边发票组按序各回一条明细与类别建议，模型未配置、失败或漏组时用发票摘要经 normalize_item_title 兜底，类别留空
  │                     ├─ item_advice：侧边栏与看板行内警告旁的“怎么改”，按需把本条目白名单字段与警告送 DeepSeek，返回修正建议，只读（ADR-0033）
  │                     ├─ item_suggest：侧边栏已识别的发票按摘要与金额取一条明细/类别建议，模型不可用时用 normalize_item_title 兜底，只读不落库
  │                     ├─ assistant_chat：登录用户提问，读 docs/user-guide.md 拼系统提示，代理 DeepSeek，只读
  │                     ├─ feedback_submit/feedback_dismiss：登录反馈弹窗按评分分流提交 / 稍后再说，写 Feedback（ADR-0036）
  │                     └─ export_excel/export_invoice_ledger/export_zip（staff 或自助组批次创建人）：按批次导出 approved 条目，Excel 汇总表、两列发票号码台账（单据编号取 Excel 序号，一票一行）与 zip 附件盖票据标注（每页导出序号、第一张发票附件首页写平台单号、图片转 PDF，见 core/stamping.py 与 GLOSSARY.md）。zip 走临时文件流式构建下发，冻结批次按内容版本缓存成品（media/exports/，键含条目最大更新时间、条目数与附件数），同一批次同时只允许一个构建，占用中返回 429（#176）
  └─ /admin/：条目审核（改 status）、组与成员管理（含发票管理员）、账号开通、类别/批次管理（含 description 参考说明）
```

## 条目、附件与金额

- 条目下可有多个 `Attachment`（kind ∈ invoice/payment/transfer/personal_transfer/refund/discount/deduction/order/support/item，discount=优惠与 deduction=扣款合称调整记录，不要求文件，可绑定本条目一张发票，不进入实付公式，见 ADR-0038；payment=支付记录、transfer=对公转账凭证与 personal_transfer=私对公转账凭证合称付款凭证，两类转账凭证必须有文件与金额，不存平台单号、商户单号与发票号码，见 ADR-0048、ADR-0057；order=平台订单截图，按同单号挂组但不参与金额，ADR-0029；support=证明材料按金额唯一命中且候选材料金额唯一时挂组但同样不参与金额与配平，item=实物图不参与金额与配对，ADR-0011、ADR-0028、ADR-0035），金额与号码（平台单号/商户单号/发票号码）挂在附件上，实物图只存内容摘要，见 ADR-0005。条目或拆分组至少有一份付款凭证附件才能保存、提交与通过审核。
- 实付款 = 付款凭证合计 − 退款记录合计，付款凭证包含支付记录、对公转账凭证与私对公转账凭证，发票金额 = 发票附件合计，发票净额 = 发票金额 − 优惠合计 + 扣款合计。页面自动回填、服务端 `check_item` 核对一致性，调整记录只解释差额与参与拆分分摊。缺付款凭证在条目保存、附件变更、拆分、批量提交、审核通过与上报时拒绝。
- 拆分组由 `split_group` 标识，组内共享付款凭证与退款附件。看板显示“拆分组”标记，侧边栏列出同组条目与组合计，审核与结算可整组应用，整组写入后只归档一次。缺付款凭证闸口按组判定，组内任一付款凭证附件即放行（ADR-0048）。删除按整组执行：勾选组内任一条即选中整组，单条与批量删除都清理组内全部条目与附件，组内任一条越权或已上报时整组拒绝，决策见 ADR-0037。附件变化经 `core.audit.mark_attachments` 注入快照，仍由 Item 信号统一落 `AuditLog`。
- 合付组由 `shared_payment_group` 标识，多个条目共用同一笔付款凭证（如一笔支付为五张车票共同佐证）。侧边栏列出同组条目与组内实付、付款凭证合计，可编辑者勾选同组、同付款人、未上报批次中支付单号相同的条目建立，增减记入操作留痕。判重时组内支付记录的平台单号与商户单号不参与跨条目比对，发票号码与平台订单截图单号照常。金额按组合计，同一笔支付的多份截图按单号只计一次。与拆分组互斥，决策见 ADR-0056。
- 交通明细：市内交通费与高铁/飞机/火车两类的明细建议写成“出发地到目的地 YYYY-MM-DD”。识别结果在 `ocr_data` 存 `invoice_date`、`travel_date`、`paid_on`、`departure`、`destination`，日期按行程单或车票出行日期、支付交易日期、发票开票日期的顺序取第一个可用的，地点缺失时退回原摘要，归一化不拆路线与日期，决策见 ADR-0039。

## 校验与闸口

警告类业务规则唯一实现在 `core/validation.py: check_item`（十二条警告规则：缺付款凭证、附件合计、实付>发票净额、发票净额与实付差额未被调整解释、优惠合计超过发票、优惠金额超过所绑定发票、平台单号、深色支付记录、抬头/税号、跨条目单号重复、明细超长、明细含发票品类标记），保存后共用，不阻断。缺付款凭证、条目新建与侧边栏保存、附件行内编辑与删除、拆分、批量提交另走拒绝闸口，拆分组按组判定（ADR-0048）。跨条目单号判重 `duplicate_number_hits_for` 同时供审核置为已通过与批次上报（settlement.submit）作拒绝闸口，口径含发票号码、平台单号与商户单号，只在同类型附件之间比对，范围是全系统所有组、不限批次、含已归档批次，审核退回、财务退回与不再上报条目不参与，同一合付组内的支付记录单号不参与比对，保存警告只提示命中的单号不透露对方条目信息。闸口证据按 `can_view_item` 脱敏，无对方条目查看权的人只看附件类型、单号与“其他组”或“其他条目”提示。审核置为已通过还要求目标条目或拆分组至少有一份付款凭证附件，与单号判重同层。上报另检查参与上报的每个条目或拆分组都有付款凭证附件，以及每个发票附件都有发票号码，缺付款凭证或缺号码即拒绝并逐条列出条目与附件。

## 批次生命周期

- 条目必填归属报销批次（Batch），批次必填归属组（Django `auth.Group`，ADR-0013），并记录创建人。单条新建与侧边栏提交时选择可提交的未上报批次，缺省取最近创建的未上报批次（ADR-0016）。批量提交要求显式批次，接口缺 `batch` 返回 400。未开启自助的组，成员可选本组任意未上报批次。开启自助或限制成员只看自己批次的组，成员只能选自己创建的未上报批次，管理员不受此限。多组用户提交时选组，导出按批。
- 条目顺序 `position` 持久化，导出序号 = 按（类别顺序、付款人姓名、付款人账号 id、position、id）排当前批次内 approved 且未被排除结算的条目后的连续 1..N。staff 拖拽调序限同一类别、同一付款人内，类别内先按付款人聚拢，跨付款人拖拽被忽略，行内改类别自动归到目标类别中该付款人的末尾，调序与 position 变化不留痕（ADR-0007、ADR-0021）。
- 批次状态由 `submitted_at`、`archived_at` 推导：未上报、已上报、已归档（ADR-0019）。上报由管理员或批次创建人执行，要求无待审核条目且至少一条已通过，记录 `submitted_by` 与时间。上报后条目内容（明细、金额、类别、附件、审核状态、付款人、顺序、删除）冻结，结算字段仍可更新；财务退回的条目解锁内容更正。结算状态 `settlement_status` 取未到账、已到账、财务退回、不再上报，已到账必填 `paid_on`，财务退回与不再上报必填 `settlement_reason`。报销表格支持对已上报未归档批次的多条已通过条目批量更新结算，整批校验、同一事务写入并只检查一次自动归档，拆分组按整组应用，合付组不自动展开。上报集合（approved 条目）全部到账或不再上报时自动写入 `archived_at`，不允许人工提前归档；管理员可解除归档，已有结算记录时不能撤回上报。批次动作记 `BatchLog`，条目结算变更走 `AuditLog`。导出排除财务退回与不再上报条目。
- 批次删除只做 Django 后台单批操作，仅 `is_superuser` 可用，不做批量 action 与看板入口。闸口为批次未归档、未上报、全部条目未到账，已上报批次先撤回上报。确认页列出全部条目、合计与附件文件名，要求输入批次全名并勾选确认句。令牌 5 分钟过期并绑定批次与统计。删除前把导出快照写到 media 之外（汇总 Excel、附件 zip、manifest，位置由 `DJANGO_DELETED_BATCH_SNAPSHOT_ROOT` 配置，缺省仓库内 `snapshots/`），快照失败整笔回滚。删除在事务内锁批次与条目，条目删除写 `AuditLog` 快照，`BatchDeletion` 独立留痕。附件原文件保留 30 天，由 `cleanup_deleted_batches` 清理，快照长期保留（ADR-0042）。
- 每个用户创建的批次总数上限 `MAX_BATCHES_PER_USER = 100`，已归档批次计入，删除释放。看板与 Django 后台新增共用 `batch_quota_reached`，在事务内锁定用户行后计数，后台未填创建人记为当前操作人（ADR-0015）。
- 批量提交页默认沿用会话里上次提交或显式选择的组与批次。可访问多个组且没有历史时不自动选批次，只有单组或全部可访问组合计仅一个可提交批次才自动选最近批次。恢复配对会话时若会话目标与页面默认目标不同，页面提示差异。快照批次仍可提交时沿用会话目标，否则保留页面默认目标并要求重新选择。批量上传、识别与配对、暂存会话的流程约定见上方数据流的 `/items/batch/` 一节。

## 访问控制

可见范围统一由 `core/access.py` 判定：staff 看全部组，其他用户只看所属组的批次、条目与附件，条目付款人本人保留自己条目的查看权，写操作归上传者且要求上传者仍在组内。开启“成员只能看到自己创建的批次”的组，非管理员只能看自己创建的批次及其条目，看板、批次选择、侧边栏与 `file_serve` 同步限制（ADR-0025）。审核状态限 staff、自助组里仍在该组的批次创建人，或本组发票管理员审核自己替他人上传的代传条目，只能改状态，不能改付款人或编辑、删除他人条目。导出限 staff 或同一创建人判断下的批次创建人，非管理员缺省批次只从本人可导出批次中解析，越权返回 403（ADR-0046）。看板、侧边栏与 `file_serve` 都走同一套判断，`/media/` 不设静态下发路由，媒体文件全部走 `file_serve` 鉴权（ADR-0002）。

## AI 通道

- 模型调用统一走 `core.llm.post`：识别类 30 s、助手 60 s 超时，连接失败、读超时、429 与 5xx 最多 2 次尝试、退避 2 s 加抖动，429 的 `Retry-After` 不超过 2 s 才等待，连续 5 次可恢复失败后进程内熔断 30 s 并放行一个探测。阈值走设置项，见 ADR-0050。
- 修正建议与 AI 助手是两条独立通道：`item_advice` 只读当前条目自己的白名单字段（明细、类别、金额、附件摘要、警告原文），不含付款人姓名、批次、他人条目与文件内容，只返回建议不写数据；入口仅在 `DEEPSEEK_API_KEY` 配置时出现，点击才请求（ADR-0033）。
- AI 助手只读，不查询条目、附件或批次，不代用户操作。知识源是 `docs/user-guide.md`，`GLOSSARY.md` 只用于校对术语。`ASSISTANT_ENABLED` 控制入口，`ASSISTANT_MODEL` 为空时取 `DEEPSEEK_MODEL`，决策见 ADR-0020。
- DeepSeek 凭据与期望抬头/税号走环境变量，缺省静默降级，不报错。

## 反馈与公告

- 登录反馈弹窗由 `FEEDBACK_ENABLED` 控制，默认关闭。只有成功新建条目后的看板渲染弹一次，账号至少上传过一条条目才参与，只当付款人不算。评分 1 到 5 必选，1 到 3 分至少选一项不顺手的地方，4 到 5 分必须写改进建议。提交后永久不再弹，“稍后再说”满 7 天后下一次新建条目再弹一次，第二次关闭后不再弹。反馈只在后台只读查看，决策见 ADR-0036。
- 顶栏版本号取自 `settings.APP_VERSION`，发布提交同时更新该值、`CHANGELOG.md` 的最新版本段与桌面壳 `desktop/tauri/tauri.conf.json` 的 `version`，`AppVersionTests` 校验一致。登录时 `LoginRelease` 记下当时的版本，看板公告列出该账号上次登录之后发布的每一个版本段，没有新版本时不显示，会话里没有基线时只显示当前版本。顶栏版本号进入 `/changelog/` 全部版本页面，页面按版本列出 `CHANGELOG.md` 的章节与条目标题。同一浏览器同一账号同一版本关闭后不再显示，关闭状态存 localStorage，见 ADR-0049 与 ADR-0052。

## 目录结构

- `config/`：settings/urls/wsgi/asgi，settings 全环境变量驱动；`local.py` 与 `settings_local.py` 承载本地服务的数据目录、端口与服务栈约定（ADR-0053）
- `core/`：models（GroupSettings、Batch、BatchLog、BatchDeletion、Category、Item、Attachment、Feedback、LoginRelease、AuditLog）、views、forms、access（组、可见范围、编辑与结算权限）、settlement（批次生命周期与条目结算状态流转）、batch_deletion（批次删除七道闸口、快照与留痕）、exporting（导出与删除快照共用的 Excel/zip 构建）、payment_groups（合付组成员边界与组合计）、splitting（拆分组查询与组合计）、assistant（AI 助手提示与模型代理）、llm（模型调用共用的超时、退避与熔断）、advice（条目校验的按需修正建议）、feedback（登录反馈弹窗的触发条件）、onboarding（入站宣传片门禁与视频流）、validation、vision、pairing、staging（配对会话暂存）、audit、attachments（附件构造/解析共享工具）、suggest（LLM 配对/建议共享工具）、admin、management/commands（import_batch、cleanup_deleted_batches、find_orphan_attachments、seed_demo_data、storage_report、cleanup_archived_attachments）、templates/core/
- `local/`：本地服务入口与打包（`entry.py`、`local.spec`、`build.sh`、`build.ps1`），Tauri 桌面壳（`desktop/tauri/`）与独立可执行共用，见 [desktop-tauri.md](desktop-tauri.md) 与 [local-web.md](local-web.md)
- `docs/agents/`：工程技能 harness 配置（issue tracker、分诊标签、领域文档约定）
- `docs/adr/`：架构决策记录；`docs/user-guide.md` 为面向用户的报销指南；`GLOSSARY.md` 为领域术语表

## 代码约定

- 函数视图 + `ModelForm`。权限用 `login_required` / `user_passes_test`，越权改他人条目抛 `PermissionDenied`（403）。
- 付款人用 `payer_name` 记录姓名，`owner` 是可选的付款人账号，`uploaded_by` 记录上传者。发票管理员可在批量上传页代传，付款人可以没有账号。不建 Person/Student 模型。
- 组 = Django `auth.Group`，成员关系用 `user.groups`，不使用其权限语义。不另建业务组模型，组级开关放 `GroupSettings`。建批与审核权限判断集中在 `core/access.py`。
- 中文 verbose_name/choices，英文标识符。
