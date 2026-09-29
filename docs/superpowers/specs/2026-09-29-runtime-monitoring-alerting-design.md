# 运行监控与钉钉告警设计

## 目标

在现有日志、SQLite 任务账本和异常处理中心之上，增加一套主动监控与告警能力，使系统在无人打开后台时也能发现并通知以下问题：

- IMAP 连续收信失败。
- LLM 逻辑调用失败率升高。
- AI 服务鉴权、额度或余额相关错误。
- SMTP 结果待确认任务堆积。
- 死信数量超过阈值。
- 知识库重建失败。
- 钉钉通知投递失败。

告警通过钉钉机器人 Webhook 主动推送，并在 Web 工作台保留当前告警、恢复历史和通知记录。故障恢复后发送恢复通知。

本设计继续采用单机 Windows、SQLite 和现有五分钟计划任务的部署模式，不引入 Redis、消息队列或独立监控平台。

## 成功标准

- 告警判断基于结构化数据，而不是扫描日志文本。
- 同一故障只维护一个活动告警，不因每次轮询重复创建或连续轰炸钉钉。
- 首次触发、持续提醒、人工确认和恢复具有明确状态。
- 邮件业务与钉钉通知相互隔离；通知失败不阻断收信、分析、草稿或发送。
- 健康事件和通知内容不包含客户正文、附件内容、密码、API Key、Webhook 或签名密钥。
- 告警规则和阈值可通过 `config.yaml` 调整，敏感通知配置只从环境变量读取。
- 现有 SQLite 数据能够原地升级，不需要破坏性迁移。

## 方案选择

采用“结构化健康事件 + 独立监控任务”方案：

1. 业务模块只负责报告结构化成功或失败事件。
2. 告警引擎从健康事件和现有邮件任务账本计算规则。
3. 独立的 `python main.py monitor` 命令评估规则并投递钉钉。
4. Windows 安装命令同时注册邮件轮询和监控两个计划任务。
5. Web 工作台从 SQLite 读取健康摘要、告警和通知历史。

没有采用日志扫描，因为日志格式和文案变化会破坏规则，也无法可靠表达恢复状态。没有引入 Prometheus/Grafana/Alertmanager，因为当前是单机应用，额外部署成本高于收益。

## 约束与边界

- 独立监控任务能发现邮件任务失败或停止更新，但同一台电脑完全关机、计划任务服务停止或整机断网时，本机无法向钉钉发送消息。主机离线告警需要未来增加外部探针。
- 第一版不轮询厂商账户余额。API 额度异常根据真实 API 响应的 HTTP 状态和脱敏错误类别识别。
- 普通 `429` 限流计入 LLM 失败率；只有响应明确表示 quota、balance、insufficient 等额度问题时才立即触发额度告警。
- 第一版只有一个钉钉机器人通道，不实现短信、电话、企业微信或邮件通知。
- 告警不自动修改业务状态、不自动重发邮件、不自动切换 `semi_auto`/`full_auto`。

## 总体架构

### `HealthStore`

负责监控数据的 SQLite schema、事务和查询：

- 追加健康事件。
- 记录邮件轮询和监控任务心跳。
- 查询连续结果和滑动时间窗口统计。
- 原子创建、更新、确认和恢复告警。
- 保存钉钉通知尝试与脱敏结果。
- 清理超过保留期的健康事件和通知明细。

它不发送通知，也不包含业务规则。

### `HealthReporter`

向 `HealthStore` 写入统一事件。调用方提供：

- `component`：`imap`、`llm`、`knowledge` 等。
- `operation`：`ingest`、`intent`、`translation`、`reply`、`rebuild` 等。
- `outcome`：`success` 或 `failure`。
- `provider`：如 `deepseek`，没有时为空。
- `error_code`：稳定的脱敏错误类别。
- `http_status`：可用时记录整数状态码。
- `metadata`：只允许白名单统计字段，不接受原始请求或客户内容。

Reporter 在记录异常前统一分类错误。HTTP 响应正文只用于内存中的分类判断，不原样写入数据库。

### `AlertEngine`

读取配置、健康事件和现有 `mail_jobs`，输出每条规则的当前结果。规则用稳定的 `rule_key` 标识，例如 `imap.consecutive_failures`。

每次评估在 SQLite 事务内完成：

1. 获取规则当前值和触发条件。
2. 查找该 `rule_key` 的活动告警。
3. 正常到异常时创建活动告警并安排首次通知。
4. 持续异常时更新当前值；达到冷却时间后安排提醒。
5. 人工确认后继续更新状态，但停止持续提醒。
6. 连续健康检查达到恢复要求后关闭告警并安排恢复通知。

引擎不直接执行 HTTP 请求。它产生待发送通知，避免在数据库事务中访问外部服务。

### `DingTalkNotifier`

使用 `httpx` 调用钉钉机器人 Webhook：

- 从 `DINGTALK_WEBHOOK_URL` 读取完整地址。
- 从可选的 `DINGTALK_SECRET` 生成时间戳和 HMAC-SHA256 加签参数。
- 设置短超时和有限重试。
- 使用 Markdown 消息展示级别、规则、当前值、阈值、首次时间和后台地址。
- 不在日志、数据库、异常消息或 API 响应中输出完整 Webhook 和密钥。

通知投递在告警事务提交后执行。成功或失败都写入通知记录；失败不会抛回邮件业务流程，也不会生成递归钉钉告警。

### `MonitoringService`

应用层服务，编排一次监控运行：

1. 记录监控任务开始心跳。
2. 调用 `AlertEngine` 评估全部启用规则。
3. 领取待发送通知并调用 `DingTalkNotifier`。
4. 保存每次投递结果。
5. 清理过期明细。
6. 记录监控任务结束状态。

服务提供 CLI、Web API 和测试所需的稳定接口。

## SQLite 数据模型

### `health_events`

结构化健康事件：

| 字段 | 说明 |
| --- | --- |
| `id` | 自增主键 |
| `component` | 组件名 |
| `operation` | 操作名 |
| `outcome` | `success` 或 `failure` |
| `provider` | 外部服务提供方，可为空 |
| `error_code` | 脱敏后的稳定错误类别 |
| `http_status` | HTTP 状态码，可为空 |
| `metadata_json` | 白名单统计信息 |
| `occurred_at` | 事件时间 |

索引覆盖 `(component, operation, occurred_at)` 和 `(outcome, occurred_at)`。

### `monitor_heartbeats`

保存进程级运行心跳，每个任务键只保留当前状态：

| 字段 | 说明 |
| --- | --- |
| `task_key` | `mail_poll` 或 `monitor`，主键 |
| `started_at` | 最近开始时间 |
| `succeeded_at` | 最近成功时间 |
| `failed_at` | 最近失败时间 |
| `last_status` | `running`、`success`、`failure` |
| `last_error_code` | 脱敏错误类别 |
| `updated_at` | 更新时间 |

邮件轮询即使 IMAP 失败但本地任务继续处理，也将本轮 `mail_poll` 标记为失败，从而与进程崩溃区分。

### `monitor_alerts`

每条规则的告警生命周期：

| 字段 | 说明 |
| --- | --- |
| `id` | UUID |
| `rule_key` | 稳定规则标识 |
| `severity` | `warning` 或 `critical` |
| `status` | `open`、`acknowledged`、`resolved` |
| `title` | 固定、可展示标题 |
| `summary` | 脱敏摘要 |
| `current_value_json` | 当前统计值 |
| `threshold_json` | 触发阈值 |
| `healthy_checks` | 连续健康检查次数 |
| `first_triggered_at` | 首次触发时间 |
| `last_triggered_at` | 最近仍异常时间 |
| `acknowledged_at/by` | 人工确认信息 |
| `resolved_at` | 恢复时间 |
| `last_notified_at` | 最近通知时间 |
| `created_at` / `updated_at` | 审计时间 |

部分唯一索引保证每个 `rule_key` 最多只有一条 `open` 或 `acknowledged` 告警。

### `alert_notifications`

记录每次钉钉通知：

| 字段 | 说明 |
| --- | --- |
| `id` | UUID |
| `alert_id` | 对应告警；测试通知可为空 |
| `kind` | `triggered`、`reminder`、`recovered` 或 `test` |
| `status` | `pending`、`sending`、`sent`、`failed` |
| `payload_json` | 发送所需的脱敏告警快照；不含客户内容或密钥 |
| `attempt_count` | 尝试次数 |
| `next_attempt_at` | 失败后的下次重试时间 |
| `lease_owner` / `lease_expires_at` | 通知领取租约 |
| `response_code` | HTTP 状态码，可为空 |
| `error_code` / `error_summary` | 脱敏失败信息 |
| `created_at` / `sent_at` | 时间 |

通知记录不保存最终签名 URL 或请求头。

## 健康事件接入点

### IMAP

`EmailAgent.run_once_async()` 在一次入站扫描成功后记录 `imap/ingest/success`，异常后记录 `imap/ingest/failure`。标记已读失败属于独立的 `imap/seen_sync` 事件，不混入收信连续失败规则。

邮件轮询开始和结束更新 `mail_poll` 心跳。这样监控任务可同时判断连续 IMAP 失败和邮件轮询是否长时间没有成功完成。

### LLM

统计“逻辑调用”而不是每次内部 HTTP 重试：

- `llm/intent`
- `llm/translation`
- `llm/reply`
- `llm/json_repair`
- `llm/multimodal`

同一逻辑操作经过内部重试后最终成功，只记一次成功；重试耗尽才记一次失败。错误分类器提取网络超时、鉴权、额度、限流、服务端错误、响应格式错误等稳定类别。

Embedding 与博查搜索可以写健康事件，但第一版的 LLM 失败率只统计上述 LLM 操作。额度规则按 `provider` 聚合所有外部 AI 调用，避免同一 API Key 在多模态路径报错却不告警。

### SMTP 与死信

不新增重复埋点，直接查询现有事实：

- `mail_jobs.status='awaiting_confirmation'`
- `mail_jobs.status='dead_letter'`
- 最早 `updated_at`

这保证告警值与异常处理中心完全一致。

### 知识库

所有知识库重建入口都通过 `KnowledgeService` 记录 `knowledge/rebuild/success` 或 `failure`，包括 Web 手工重建、上传后重建、删除后重建和 CLI `rag-build`。

## 告警规则

### IMAP 连续失败

- 规则键：`imap.consecutive_failures`
- 严重级别：`critical`
- 默认触发：最近连续 3 次 `imap/ingest` 均失败。
- 默认恢复：连续 2 次评估确认最新收信事件为成功。
- 展示：连续失败次数、首次失败时间和脱敏错误类别。

### 邮件轮询长时间未成功

- 规则键：`mail_poll.stale`
- 严重级别：`critical`
- 默认触发：监控已经正常运行，且最近 15 分钟没有成功的邮件轮询心跳。
- 默认恢复：出现一次新的成功轮询后，连续 2 次健康评估。
- 启动保护：系统从未产生邮件轮询心跳时，经过一个完整宽限窗口才触发。

### LLM 失败率

- 规则键：`llm.failure_rate`
- 严重级别：`warning`
- 时间窗口：最近 30 分钟。
- 最小样本：5 次逻辑调用。
- 默认触发：失败率大于等于 50%。
- 默认恢复：完整窗口低于阈值，连续 2 次健康评估。
- 展示：成功数、失败数、失败率和主要错误类别，不展示提示词或响应正文。

### API 鉴权或额度异常

- 规则键按提供方区分：`api.access_or_quota.<provider>`。
- 严重级别：`critical`。
- 触发：出现鉴权/权限错误，或错误响应明确匹配额度、余额不足类别。
- 普通 `429` 限流只进入失败率；明确的额度耗尽 `429` 立即触发。
- 恢复：同一提供方出现新的成功调用，连续 2 次健康评估。

### SMTP 待确认堆积

- 规则键：`smtp.awaiting_confirmation`。
- 严重级别：`critical`。
- 默认触发：至少 1 条待确认，且最早等待时间达到 10 分钟。
- 恢复：数量回到 0，连续 2 次健康评估。
- 展示：数量、最早等待时间和异常处理中心链接。

### 死信数量超阈值

- 规则键：`mail_jobs.dead_letter_count`。
- 严重级别：`warning`。
- 默认触发：未处置死信达到 3 条。
- 恢复：数量低于阈值，连续 2 次健康评估。

### 知识库重建失败

- 规则键：`knowledge.rebuild_failed`。
- 严重级别：`warning`。
- 触发：最近一次重建事件失败。
- 恢复：下一次重建成功，连续 2 次健康评估。

### 钉钉通道状态

钉钉通知失败记录在后台健康摘要和通知历史中，不再尝试通过同一失效通道发送“钉钉失败”告警，避免递归。下次存在到期通知时重新尝试；成功后页面状态恢复正常。

## 告警生命周期与通知策略

状态机：

```text
normal -> open -> acknowledged -> resolved
             \------------------> resolved
```

- `open`：首次触发后立即创建 `triggered` 通知。
- 持续 `open`：默认每 60 分钟最多创建一条 `reminder`。
- `acknowledged`：记录操作者和时间，停止提醒；规则仍显示异常。
- `resolved`：连续健康检查达到 2 次后关闭并创建 `recovered` 通知。
- 同一规则恢复后再次异常时创建新的告警生命周期，保留旧历史。

通知领取使用状态和租约，避免两个监控进程重复发送。进程在 HTTP 请求后、结果落库前退出时，通知结果可能不确定；钉钉消息中包含告警 ID，并通过长冷却和领取租约降低重复概率。第一版不承诺外部 Webhook 严格 exactly-once。

## 配置

`config.yaml` 新增：

```yaml
monitoring:
  enabled: true
  interval_minutes: 5
  event_retention_days: 90
  notification_retention_days: 90
  reminder_cooldown_minutes: 60
  recovery_consecutive_checks: 2
  dashboard_base_url: "http://127.0.0.1:8765"
  rules:
    imap_consecutive_failures: 3
    mail_poll_stale_minutes: 15
    llm_window_minutes: 30
    llm_min_requests: 5
    llm_failure_rate: 0.50
    smtp_awaiting_count: 1
    smtp_awaiting_age_minutes: 10
    dead_letter_count: 3
  dingtalk:
    enabled: true
    timeout_seconds: 10
    retries: 2
```

`.env.example` 新增：

```dotenv
DINGTALK_WEBHOOK_URL=
DINGTALK_SECRET=
```

`DINGTALK_SECRET` 可为空，兼容未启用加签的机器人。API 和页面只能返回 `configured: true/false`，不能返回这些值。

## CLI 与 Windows 计划任务

新增命令：

- `python main.py monitor`：执行一次规则评估、通知投递和保留期清理。
- `python main.py monitor-status`：在控制台输出脱敏健康摘要和当前告警数。
- `python main.py test-alert`：发送明确标记为测试的钉钉消息，不创建业务告警。

`install-task` 同时安装：

- `EmailAIAgentSemiAuto`：保持每 5 分钟执行 `main.py once`。
- `EmailAIAgentMonitor`：每 5 分钟执行 `main.py monitor`，与邮件任务错开启动时间，设置 `MultipleInstances=IgnoreNew`。

`remove-task` 同时删除两个任务；其中一个不存在时仍继续处理另一个，并给出汇总结果。安装失败时报告具体失败任务，不默默留下不完整状态。

## Web API

新增已认证接口：

- `GET /api/monitoring/summary`：组件健康状态、规则当前值、配置状态和最后监控时间。
- `GET /api/monitoring/alerts?status=open,acknowledged,resolved&page=...`：分页告警列表。
- `GET /api/monitoring/alerts/<id>`：告警详情和通知时间线。
- `POST /api/monitoring/alerts/<id>/acknowledge`：人工确认，要求 3-500 字原因并记录管理员。
- `POST /api/monitoring/run`：人工执行一次监控评估。
- `POST /api/monitoring/test-notification`：发送钉钉测试通知。

所有写接口沿用现有登录、Bearer Token 和 CSRF 规则。分页、状态和 ID 在服务端校验。返回值只包含脱敏摘要。

## Web 页面

新增 `/monitoring` 页面和侧栏入口“运行监控”。页面面向日常运维，不做营销式展示：

1. 顶部紧凑状态行：邮件轮询、LLM、SMTP、知识库和钉钉通道。
2. 当前告警表：级别、标题、当前值/阈值、持续时间、最近通知和状态。
3. 告警详情抽屉：规则说明、生命周期、健康统计和通知投递记录。
4. 人工确认操作：填写原因后确认，停止重复提醒但不伪造恢复。
5. 已恢复历史：分页查看恢复时间和持续时长。
6. 工具栏：刷新、立即检测、发送测试通知。

页面使用现有 Vue 3、Element Plus、路由和请求封装。布局保持密集、可扫描，不使用嵌套卡片。窄屏下状态行换行，表格提供横向滚动，按钮和文本不能重叠。

异常处理中心继续负责处置具体邮件任务；监控页面的 SMTP 和死信告警链接到 `/operations`，不复制重试或发送操作。

## 错误处理与安全

- 健康上报失败只写应用日志，不覆盖原业务异常。
- 告警评估单条规则失败时记录监控运行失败，其他规则继续评估。
- 钉钉 HTTP 失败使用有限重试；最终失败留在 `alert_notifications`，不影响邮件业务。
- 错误分类器先提取状态码和稳定错误类别，再丢弃响应正文。
- 通知中不包含客户地址、主题、正文、附件名、模型提示词或完整外部响应。
- Webhook 和密钥不进入 `config.yaml`、SQLite、日志、API 和前端状态。
- 人工确认需要认证、CSRF、操作者和原因；确认不会把告警标成恢复。
- SQLite 继续使用 WAL、`busy_timeout` 和短事务；外部 HTTP 请求不在事务内执行。

## 数据保留

- `health_events` 默认保留 90 天。
- `alert_notifications` 默认保留 90 天，但保留每条告警最近一次触发和恢复通知摘要。
- `monitor_alerts` 长期保留，便于回溯故障频率。
- 清理只由监控任务执行，使用批量删除，避免长事务。

## 测试策略

### 单元测试

- 健康事件写入、白名单元数据和敏感字段拒绝。
- 连续 IMAP 失败边界与恢复检查。
- 邮件轮询心跳宽限和陈旧判断。
- LLM 滑动窗口、最小样本和失败率边界。
- HTTP 鉴权、额度、限流、超时和服务端错误分类。
- SMTP 待确认数量与最老等待时间。
- 死信阈值和知识库最近重建结果。
- 告警去重、冷却提醒、人工确认、恢复和再次触发。
- 通知领取租约和失败重试。
- 钉钉无签名、有签名、超时、非 2xx 和业务错误响应。
- 通知正文与持久化记录的敏感信息扫描。

### 集成测试

- IMAP 成功/失败事件从 `run_once_async()` 正确落库。
- LLM 重试最终成功只记一次逻辑成功，耗尽后只记一次失败。
- 知识库所有重建入口统一上报结果。
- 现有任务账本状态触发和恢复 SMTP/死信告警。
- `monitor` CLI 完成评估、投递和清理。
- Windows 安装和删除同时管理两个计划任务。
- 监控 API 的认证、CSRF、分页、确认审计和脱敏。

### 前端与回归测试

- 监控页面正常、空、加载失败、未配置钉钉和多条告警状态。
- 桌面与窄屏布局无文本或按钮重叠。
- 前端生产构建成功。
- Python 完整测试集通过。
- 现有邮件处理、异常中心、审核、附件、多模态和知识库行为不回归。

## 发布步骤

1. 部署 SQLite 表、健康上报和 Web 页面，保持钉钉通知关闭，观察事件数据一天。
2. 配置钉钉 Webhook，使用 `test-alert` 验证加签和机器人权限。
3. 手工制造 IMAP 失败、LLM 失败、知识库重建失败和待确认任务，验证触发、去重、确认和恢复。
4. 使用 `install-task` 安装独立监控任务，确认五分钟周期和任务错峰。
5. 开启钉钉通知，先使用默认阈值运行，根据真实邮件量调整 LLM 最小样本和死信阈值。

## 不在本期范围

- 主机断电、操作系统宕机或整个网络出口中断的外部探测。
- Prometheus 指标导出、Grafana 仪表盘和 Alertmanager。
- 短信、电话、邮件、企业微信等其他通知渠道。
- 自动查询厂商账户余额或预测费用耗尽时间。
- 根据告警自动重发 SMTP、自动处置死信或自动修改工作流模式。
- 多租户、多邮箱分别配置通知接收人。

## 验收标准

- 连续 3 次 IMAP 收信失败后只创建一个活动告警，并发送一条钉钉触发通知。
- 持续故障在 60 分钟内不会重复提醒；达到冷却时间后最多发送一条提醒。
- 人工确认停止持续提醒，但规则仍显示异常；恢复后仍发送恢复通知。
- 最近 30 分钟至少 5 次 LLM 调用且失败率达到 50% 时触发告警，低于最小样本时不误报。
- API 鉴权或明确额度错误无需等待失败率窗口即可触发严重告警。
- SMTP 待确认和死信告警值与异常处理中心数据一致。
- 知识库重建失败触发告警，后续成功重建后自动恢复。
- 钉钉投递失败不影响邮件业务，并可在监控页面看到失败记录。
- 页面和 API 不泄露 Webhook、签名密钥、API Key 或客户内容。
- 安装命令创建邮件与监控两个计划任务，移除命令可清理两者。
- 新增测试和现有完整测试集全部通过，前端生产构建成功。
