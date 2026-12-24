# 火翼邮件 AI Agent

一个面向技术售后场景的本地邮件智能处理系统。系统通过 IMAP 收取最近 30 天的客户邮件，使用大语言模型完成技术分类和风险判断，从本地知识库检索相关资料，并根据运行模式生成待审核草稿或发送低风险技术回复。

项目提供命令行和本机 Vue Web 审核工作台，使用 SQLite 保存邮件、任务、审核和投递记录，支持邮件审核、草稿编辑、批准发送、拒绝、知识文件管理以及 Windows 定时任务。

[快速启动](docs/QUICKSTART.md) · [项目结构](#项目结构) · [前端开发](frontend/README.md) · [售后知识库模板](docs/templates/售后问题问答知识库模板.md)

## 功能特性

- 通过 IMAP UID/UIDVALIDITY 增量发现邮件，先将原始 RFC 822 邮件原子保存到本地暂存区，再推进持久化任务。
- 使用 `asyncio` 并发处理多封邮件，可通过 `processing.max_concurrent` 控制并发上限。
- LLM 请求使用 `httpx.AsyncClient` 原生异步调用；标准库 IMAP 和 SMTP 操作移入工作线程，避免阻塞事件循环。
- AI 意图分类、摘要、关键词、情绪、紧急程度和人工介入判断。
- 区分技术问题与订单、报价、物流、退款等业务问题。
- 从本地知识文件中检索型号、中文术语和技术说明。
- DeepSeek 多模态识别，结合附件图片、正文内嵌图片和视频关键帧辅助判断售后问题。
- 保存并提取普通附件内容，支持 PDF、DOCX、XLSX、CSV/TXT 的受限文本提取。
- 从产品资料建立结构化产品索引，辅助匹配型号、端口、PoE、版本和管理/非管理类型。
- Web 邮件详情展示处理决策、阻断原因、附件清单、附件提取状态和下载入口。
- 半自动模式下生成草稿，等待人工编辑和批准。
- 全自动模式下仅允许配置中的低风险技术类型直接回复。
- SMTP 投递前先写入 SQLite 投递账本；发送前明确失败可重试，发送结果不明时停止自动重发并等待人工确认。
- 提供异常处理中心，支持查看重试、死信和待确认发送任务，并审计人工重试、转交、确认与授权重发。
- 人工工单按待认领、处理中、等待客户、已解决跟踪转人工邮件，记录负责人、处理备注、结案及重开历史。
- 历史案例可从当前邮件或关键词检索已发送回复和人工结案说明。售后分析支持按日期、类型查看占比、处理状态及转人工原因，并可导出离线图表。
- 提供运行监控中心，持续检测收信、AI 服务、SMTP、死信、知识库重建和 API 额度异常，并通过钉钉机器人发送触发、提醒和恢复通知。
- 提供本机 Web 审核工作台和 CSRF 防护。
- 支持知识文件上传、解析校验、失败回滚、删除和索引重建。
- 支持 Windows 邮件轮询计划任务和 Web 登录自启。
- 内置 BM25、型号精确召回、Ollama 或云端向量召回和 RRF 融合，并支持可选的本地重排模型。

## 安全边界

- 默认使用 `semi_auto` 半自动模式，AI 生成的草稿需人工批准。工作台保存的模式优先于配置文件。常驻收件进程在每轮轮询和生成回复后重新读取模式，读取失败或值无效时按半自动处理。
- 运行目录与邮箱账号绑定。切换账号时请使用独立的 `EMAIL_AGENT_RUNTIME_ROOT`，避免旧任务被新账号领取或标记已读。旧库存在不同账号的任务或游标时，程序会停止启动并提示检查目录。
- 收信时检查 From 与 Reply-To，多个候选地址、格式错误、地址冲突或不支持的国际化地址均转人工。工作台审批和授权重发会从原始邮件复核地址。历史原件缺失、摘要不符或存在冲突时，请在原邮箱中核对原件及已发送记录。
- 审核页面用草稿版本识别过期操作。进入准备发送或发送中后，不可编辑、拒绝或删除。详情展示投递时保存的正文。若另一窗口已处理该草稿，请先保留必要的修改，再刷新页面。
- 自动投递在提交 SMTP 前再次核对工作台设置。切回半自动会拦截尚未登记为 `sending` 的自动回复，正文保留为待审核草稿。此时仍可人工批准发送。已进入发送阶段的邮件无法通过切换模式撤回。
- 主题或正文同时包含技术问题和退款、订单、固件升级等诉求时，命中规则后整封邮件转人工。无法解析意图时也转人工。
- 低风险技术问题可继续检索和起草。只有模型明确返回布尔值 `needs_human=false` 才有资格自动发送。译文、附件提取文本、图片识别内容或生成的回复命中风险规则时，草稿需人工审核。中英文规则无法覆盖所有语言和表述。
- 不得自动承诺退款、赔偿、费用或未经确认的处理时效。
- 涉及升级、重置、清除数据、断电拆机或安全风险时应由人工复核。
- 多模态识别发现烧毁、进水、裸线、拆机、电源异常等风险信号时转人工处理。
- 逐份检查附件提取文本。遇到空文本、未支持格式、解析失败、内容截断或上下文超过限额时阻止自动发送。模型分类不明确、风险字段缺失或回复重试后仍不完整时，不会自动投递。
- 附件提取正文只用于本地知识检索和回复生成，不会直接发送给 Tavily。
- 本地知识未命中时，Tavily 只为允许的低风险技术问题提供通用参考。默认情况下，使用外部参考的草稿需要人工审核。
- 图片识别出的管理/非管理类型与产品索引冲突时阻止自动发送。
- Web 服务监听所有本机 IPv4 接口（`0.0.0.0:8765`）；仅在可信局域网放行防火墙，不配置公网端口映射，调试模式保持关闭。
- Web 首次使用时创建本机管理员，浏览器会话和修改类请求分别受持久化会话、CSRF 校验保护。
- 邮箱密码、AI API Key、多模态 API Key、Tavily API Key、钉钉 Webhook 和加签密钥应存放在 `.env` 或系统环境变量中，不要写入源码或提交到版本库。

## 运行环境

- Python 3.10 或更高版本
- Windows 10/11（Windows 自动任务功能仅支持 Windows）
- 支持 IMAP 和 SMTP 的邮箱账号
- OpenAI、Claude 或 DeepSeek API
- Node.js 18 或 20 及以上版本（用于前端开发和构建）

## 快速开始

### 1. 安装依赖

建议先创建虚拟环境：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

### 2. 配置敏感信息

复制环境变量模板：

```powershell
Copy-Item .env.example .env
```

编辑 `.env`：

```dotenv
MAIL_ACCOUNT=your-account@example.com
MAIL_PASSWORD=your-client-specific-password
AI_API_KEY=your-ai-api-key
# 仅在 rag.embedding.provider 为 openai_compatible 时使用下列云端配置
# EMBEDDING_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
# EMBEDDING_API_KEY=your-dashscope-api-key
# EMBEDDING_MODEL=qwen3.7-text-embedding
MULTIMODAL_API_KEY=your-deepseek-vision-api-key
TAVILY_API_KEY=
DINGTALK_WEBHOOK_URL=
DINGTALK_SECRET=
```

`MAIL_PASSWORD` 应使用邮箱服务商生成的客户端专用密码，而不是网页登录密码。

只有 `MAIL_ACCOUNT`、`MAIL_PASSWORD` 和 `AI_API_KEY` 是启动必需项。`MULTIMODAL_API_KEY` 为空时复用 `AI_API_KEY`。Embedding、Tavily 搜索和外部 API 访问所需变量按实际启用的功能填写。浏览器登录不需要配置 `EMAIL_AGENT_API_TOKEN`，该令牌仅供 MCPilot 等外部程序通过 Bearer Token 调用 API。

系统环境变量的优先级高于 `.env`。也可以在 PowerShell 中临时设置：

```powershell
$env:MAIL_ACCOUNT="your-account@example.com"
$env:MAIL_PASSWORD="your-client-specific-password"
$env:AI_API_KEY="your-ai-api-key"
```

### 3. 调整业务配置

主要配置位于 `config.yaml`：

- `mail`：IMAP/SMTP 地址、端口和轮询间隔。
- `ai`：模型提供商、API 地址、模型名称和生成参数。
- `rag`：检索模式、返回数量和切块参数。
- `web_search` 控制 Tavily 联网搜索开关、请求超时、候选数量和允许外搜的技术类别。
- `multimodal`：DeepSeek 图片识别、媒体数量限制、图片/视频大小限制和视频关键帧数量。
- `attachments`：普通附件数量、大小和提取文本长度限制。
- `product_index`：从知识库构建结构化产品事实索引。
- `workflow`：半自动或全自动模式、草稿目录和自动回复类型。
- `database`：SQLite 数据库路径。
- `processing`：邮件时间范围、批量大小、并发数、最大尝试次数、重试间隔、任务租约、SMTP 超时和原始邮件保留时间。
- `monitoring`：检查间隔、告警阈值、提醒/恢复策略、事件保留时间和钉钉发送参数。

建议首次运行保持：

```yaml
workflow:
  mode: "semi_auto"
```

当前 RAG 默认使用 Hybrid 检索：

```yaml
rag:
  mode: "hybrid"
  top_k: 5
  chunk_size: 900
  chunk_overlap: 120
  min_confidence: 0.65

processing:
  mail_lookback_days: 30
  max_concurrent: 3
  batch_size: 20
  max_attempts: 3
  retry_delays_seconds: [60, 300, 1800]
  lease_seconds: 600
  smtp_timeout: 30
  spool_retention_days: 30
```

系统按 `mail_lookback_days` 控制处理范围，默认为滚动 30 天。收件时间优先使用 IMAP 的 INTERNALDATE，其次读取邮件头时间，统一换算为本机时间。首次处理时间另存为 `first_processed_at`。历史工单不会因升级重写原有日期。超过期限的邮件记为 `skipped_stale`，日期无法判断时仍继续处理。

原始邮件保存在 `data/inbox_spool/`。待审核草稿、未办结的转人工邮件、待处理、重试、死信和待确认投递的原件均保留。已发送、已拒绝、跳过自身或过期邮件的原件在超过 `spool_retention_days` 后可清理。对未办结工单需要另行关注磁盘占用。

默认使用 [本机 Ollama 与 BGE-M3](docs/BGE-M3-Windows.md)。`rag.embedding.provider: ollama` 只读取 YAML 中的本机模型和地址，忽略启动进程继承的云端向量环境变量。切换为 `openai_compatible` 时，环境变量、`.env`、YAML 按此顺序生效。不同模型请使用独立的 `rag.index_path`，先执行 `python main.py rag-build` 建库。

工作台「系统设置 → 连接检测 → 检测向量服务」使用一条固定测试文本检查实际客户端与本地索引，不读取客户邮件。向量调用失败时先用 BM25。当前进程遇到一般故障后等待 30 秒，HTTP 401/403 等待 300 秒，到期后由下一次检索自动重试。手动检测可提前复检。此机制不会自动启动 Ollama 或重建索引。

售后检索对端口、扫码绑定、PoE、DHCP、VLAN 等词做中英扩展。相同售后条目中，已达到门槛的原因或解决方案可优先于重复的症状表述。明确的询价和开票请求不会仅因出现型号而命中技术资料。

当前 `config.yaml` 已启用 DeepSeek 多模态。投入实际邮箱处理前，请确认 API Key、模型权限、费用和人工审核流程：

```yaml
multimodal:
  enabled: true
  provider: "deepseek"
  api_base: "https://api.deepseek.com"
  model: "deepseek-v4-flash-vision-exp"
```

`MULTIMODAL_API_KEY` 为空时会复用 `AI_API_KEY`。当前版本支持图片附件、视频附件关键帧、`cid:` 正文内嵌图片和 HTML base64 图片；不会主动下载公网图片 URL。视频不会直接上传给 DeepSeek，而是抽取少量关键帧作为图片分析。

多模态识别会优先读取交换机标签上的型号、设备 ID、端口组成、Ver/版本、管理型或非管理型标识以及标签原文。这些字段会参与知识库匹配，并在 Web 邮件详情中展示。多模态识别失败时，半自动模式仍会生成待审核草稿并记录错误；全自动模式下如果邮件含媒体且识别失败或识别到风险信号，不会直接发送。低风险技术问题不会因为带附件或图片而自动转人工。

普通附件默认保存到 `data/attachments/`，并对 `.pdf`、`.docx`、`.xlsx`、`.csv`、`.txt` 提取有限文本。压缩包等归档文件只保存元数据，不自动解压。提取出的文本会参与本地知识库匹配和回复生成。

产品索引默认启用，会从 `knowledge/结构化数据/products.json`、`products.vector.json` 以及型号 Markdown 文件中提取型号、端口、PoE、版本和管理类型。它只补充现有 RAG，不替代知识库检索；当图片标签识别结果与产品索引存在管理/非管理冲突时，系统会阻止自动发送并在处理决策里记录 `product_conflict`。

生成回复时只加载同一客户、同一邮件回复链上的上下文。客服回复以投递账本中已确认接受的正文为准，排除未发送草稿和被拒绝的旧版本。资料发生变化时，收信进程会刷新本地知识及产品索引，已失效的向量片段不能继续参与召回。向量服务恢复后仍需成功重建索引才能恢复新资料的向量检索。

#### Tavily 联网搜索（可选）

在 `config.yaml` 的 `web_search` 下使用 `enabled: true` 和 `provider: tavily`。将 Tavily 密钥填入本机 `.env` 的 `TAVILY_API_KEY`，或设置同名环境变量。已有 `.env` 时只需添加或更新这一项。修改后重启常驻工作台和收件进程，按次启动的收件任务会在下次运行时读取新配置。未配置密钥或关闭外搜时，系统跳过 Tavily，本地检索仍可使用。

本地没有通过置信度筛选的证据、问题属于允许的低风险技术类别且存在可公开的技术词时，系统才会请求 `https://api.tavily.com/search`。搜索深度固定为 `basic`，当前配置 `max_results: 3`，每次最多请求 3 条候选。用量按 [Tavily 官方计费说明](https://docs.tavily.com/documentation/api-credits) 计算。

系统从邮件主题、正文、译文和图片识别出的型号中筛选允许公开的网络技术词、产品型号及版本号。附件名称及正文、图片原文、设备编号、客户联系方式和产品库补充内容不作为搜索字段。此规则仅用于联网搜索，AI 翻译、图片分析、回复生成和本地检索仍使用各自所需的上下文。

系统过滤技术主题无关或产品型号冲突的结果。检索记录保留实际查询词，来源链接会移除查询参数和片段。陌生型号可能被过滤，依赖链接参数的网页可能无法直接定位原文。保持 `auto_send_low_risk: false` 时，即使工作台处于全自动模式，使用外部参考的回复也须人工审核。

### 4. 检查邮箱连接

```powershell
python main.py test
```

该命令检查 IMAP 连接，不会自动发送测试邮件。

### 5. 启动 Web 审核工作台

Windows 推荐直接双击根目录的 `start.bat`，也可以在 PowerShell 中运行：

```powershell
.\start.bat
```

新版启动器会按以下顺序启动当前项目：

1. 优先使用 `EMAIL_AGENT_PYTHON`，其次使用项目 `.venv`，最后使用系统 Python；
2. 检查 Python 依赖，缺失时按 `requirements.txt` 安装；
3. 当前端源码比构建产物更新时，自动使用 Vite 重建前端；
4. 如果目标端口运行的是本项目旧进程，先停止旧进程再启动当前版本；
5. 输出实际 Web 地址并在前台运行，按 `Ctrl+C` 停止。

`start.bat` 只负责 Web 工作台。持续收取邮件请另行运行 `python main.py forever`，或按“Windows 后台运行”一节安装邮件轮询计划任务。

默认访问地址：

[http://127.0.0.1:8765](http://127.0.0.1:8765)

可通过环境变量更换端口：

```powershell
$env:WEB_PORT="8877"
.\start.bat
```

首次打开页面时，系统会要求创建本机管理员。用户名为 3-64 位字母、数字、点、横线或下划线；密码至少 12 位，并包含大小写字母、数字和符号中的至少三类。连续登录失败 5 次会锁定 15 分钟。

不使用一键启动器时，可手动启动已经构建好的 Web 应用：

```powershell
python web_app.py
```

### 局域网设备访问

Web 启动入口已监听 `0.0.0.0`，其他设备应访问运行主机的实际 IPv4 地址，例如 `http://192.168.1.100:8765`。`0.0.0.0` 是监听设置，不能作为客户端访问地址；`EMAIL_AGENT_BASE_URL` 不控制监听地址。

1. 先在本机打开 `http://127.0.0.1:8765` 完成管理员初始化，再向局域网开放。当前系统只有一个管理员，不包含多用户权限隔离。
2. 在运行主机用 `ipconfig` 查看正在使用的网卡 IPv4 地址，建议在路由器中保留该地址。
3. 仅当办公网络可信时，将 Windows 网络类型设为“专用/私人”或使用公司“域网络”。在管理员 PowerShell 中添加限定来源的规则：

```powershell
New-NetFirewallRule `
  -DisplayName "Email AI Agent LAN 8765" `
  -Direction Inbound -Action Allow `
  -Protocol TCP -LocalPort 8765 `
  -Profile Private,Domain -RemoteAddress LocalSubnet
```

该规则不会放行“公用网络”。不要关闭整台电脑的防火墙；如果使用自定义端口，规则和访问地址都要使用实际端口。多网卡主机可进一步用 `-InterfaceAlias` 或指定远端网段缩小范围。已存在同名规则时先检查其端口、来源和网络类型，不要重复创建。

4. 重启 Web 工作台后，其他设备打开 `http://主机IPv4:8765`，使用已有管理员账号登录；不要在其他设备输入 `127.0.0.1`。
5. 若无法访问，在另一台 Windows 电脑运行 `Test-NetConnection 主机IPv4 -Port 8765`，检查网络互通、防火墙和 Wi-Fi 设备隔离。只做端口连通检查不需要邮箱凭据。

短期内网联调可使用现有启动器；长期部署应使用适合 Windows 的 WSGI 服务（例如 Waitress），并配置 HTTPS。HTTP 不加密密码、会话和邮件内容。不要把当前开发服务器直接映射到公网。需要恢复仅本机访问时，把 `web_app.py` 中的 `host` 改回 `127.0.0.1`，重启服务并停用对应防火墙规则。

### 6. 处理一次邮件

```powershell
python main.py once
```

不传命令时也默认执行一次：

```powershell
python main.py
```

### Web 工作台功能

Web 工作台支持：

- 查看待审核、转人工、已发送和全部邮件；
- 按主题、发件人、意图或正文搜索邮件。总数统计全部匹配记录，每页最多 100 封。同秒入库的邮件按入库顺序倒序显示。
- 查看客户原始邮件和 AI 草稿；
- 查看图片/视频识别、处理决策、普通附件和附件提取状态；
- 编辑、批准或拒绝草稿；
- 在异常处理中心查看失败任务、事件记录和发送标识；
- 对死信重新分析或转人工，对发送结果不明的邮件确认已发送、明确授权重发或转人工；
- 删除无效邮件及其草稿；
- 上传和删除知识文件；
- 切换半自动和全自动模式。
- 查看运行健康状态、当前告警与历史记录，确认正在处理的告警，并测试钉钉通知通道。

## CLI 命令

| 命令 | 说明 |
| --- | --- |
| `python main.py once` | 增量发现新邮件并处理本地持久化任务 |
| `python main.py forever` | 按配置的间隔持续轮询 |
| `python main.py test` | 测试 IMAP 连接，不发送邮件 |
| `python main.py drafts` | 列出待审核草稿 |
| `python main.py review ID` | 查看指定邮件及草稿 |
| `python main.py edit ID 正文文件` | 使用 UTF-8 文本文件替换草稿正文 |
| `python main.py approve ID` | 批准并发送指定草稿 |
| `python main.py reject ID [原因]` | 拒绝指定草稿 |
| `python main.py stats` | 查看各状态邮件数量 |
| `python main.py monitor` | 立即执行一次监控规则检查并投递待发送通知 |
| `python main.py monitor-status` | 查看当前告警、任务心跳和钉钉通道状态 |
| `python main.py test-alert` | 向已配置的钉钉机器人发送一条测试通知 |
| `python main.py enable-mail-alerts` | 发送一次测试，钉钉确认接收后启用新增邮件提醒。已启用时重复执行不会再发送 |
| `python main.py disable-mail-alerts` | 停用邮件数量提醒，保留运行告警 |
| `python main.py backup-db` | 在运行目录的 `data/backups/` 创建 SQLite 一致性备份并检查完整性 |
| `python main.py repair-ticket-times` | 只读预览可补齐首次处理时间的历史待审核草稿 |
| `python main.py repair-ticket-times --apply` | 先备份，再核验证据并补齐符合条件的待审核草稿 |
| `python main.py repair-ticket-times --all-statuses` | 预览所有状态的历史邮件，额外指定 `--apply` 才备份并执行 |
| `python main.py quality-report 7` | 只读统计最近 7 个自然日的 AI 处理决定、阻断原因和知识缺口 |
| `python main.py rag-build` | 增量构建知识向量索引 |
| `python main.py rag-search 查询` | 调试检索命中、来源和置信度 |
| `python main.py rag-health` | 主动检测向量服务、模型维度和有效索引覆盖率，不收发邮件 |
| `python main.py rag-eval-support` | 用 [中英文售后题集](evaluation/support_cases.jsonl) 评估回答依据与无答案误命中，不改写原评测集 |
| `python main.py rag-eval-support --holdout` | 用 [独立验收题集](evaluation/support_holdout.jsonl) 检查其他表达方式，指标释义见 [评测说明](evaluation/README.md) |
| `python main.py rag-eval` | 计算 Hit@1、Hit@3、MRR 和来源命中率 |
| `python main.py install-task` | 安装 Windows 邮件轮询计划任务 |
| `python main.py remove-task` | 删除 Windows 邮件轮询计划任务 |
| `python main.py install-web-task` | 注册 Web 工作台登录自启并立即启动 |
| `python main.py remove-web-task` | 取消 Web 登录自启并停止对应进程 |

`ID` 是数据库中保存的邮件 `Message-ID`。

## 来信过滤

- 系统按发件地址识别 Facebook 平台来信（`facebookmail.com`、`facebook.com`、`fb.com` 及其子域名）。仅在内容中提到 Facebook 的客户邮件仍可正常处理。
- 根据主题和本次来信正文开头识别展会邀约、展位搭建、展品运输推广、折扣促销等中英文广告。群发邮件头、退订链接或“展会”一词单独出现时不会触发过滤。规则会优先保留有明确故障描述的客户来信。
- 新命中的邮件在建单前跳过，收件队列记录为 `skipped_promotion`，不调用 AI、不生成草稿、不发送钉钉来信提醒，保留原邮件及其已读状态。
- 历史数据按查询时的规则过滤，适用于邮件列表、客户历史、回复上下文、相似案例、售后统计及质量报告。历史库不保存群发邮件头，仅使用已存的发件地址、主题和正文。已有人跟进的人工工单仍可在工单页处理。

打开工作台的「邮件过滤」可搜索主题或发件人，查看命中原因和最多 4000 字的纯文本预览。恢复旧件只恢复该封邮件的可见性。新过滤件需要先核验本地原件，恢复后进入人工队列，保留邮箱已读状态。原件过期或校验失败时，请从原邮箱核对。恢复不会自动发送，也不会将发件人加入白名单。

收件规则支持完整邮箱地址的白名单、黑名单和 2 至 80 字的关键词。白名单优先于内置过滤和关键词，同一地址不能同时加入两种名单。关键词匹配新主题与当次正文开头，忽略大小写和全半角差异。新规则只影响后续来信，不改写历史记录。白名单不会免除投递前的地址或风险核验。

## 转人工纠错与回复反馈

1. 本轮问题与引用的旧文分开处理。仅说明过去买过设备且有明确技术问题时，可以继续检索和起草。报价、退款、保修和高风险操作仍需人工核实。投递前继续检查完整原文，包含风险词的邮件不会因此自动发出。
2. 打开未结案的转人工邮件，核对地址及业务诉求。选择「由 AI 重新识别分类」或指定技术分类，再点击「生成待审核草稿」。工作台使用现有模型重新分析、翻译和起草，复用已保存的附件文字和图像分析结果，只查询本地知识库。恢复的过滤件如未提取附件，请下载原件自行核对。
3. 同一工作台一次生成一封，期间仍可浏览其他邮件。版本冲突、缺少依据或生成失败时保留工单。成功后转入待审核，详情保留原始分流、采用的分类、操作人和最新检索依据。即使处于全自动模式，也必须单独批准才能发送。选择「拒绝并退回人工」会恢复原工单的负责人和跟进记录。重启会中断未完成任务，刷新详情核对最新状态后再操作。
4. 在邮件详情下方的「AI 处理反馈」选择主要评价并填写可选备注。转人工邮件可以评价分流，已有回复的邮件还可评价内容。通过其他渠道处理的邮件单列。反馈不发送给客户，不会自动修改模型或知识库。「售后分析」按每封邮件最后一条反馈汇总，详情可回看最近五次旧评价。

### 人工起草失败时

检索译文超时、再次截断或格式无效时，工作台会丢弃不完整译文，改用本轮原文检索本地资料，并在「知识依据」标明原因。此行为只适用于人工重新起草。若仍没有可靠资料，系统保留人工工单。

明确提到 Amitres 或 Amitres IOT 注册验证邮件未送达时，系统会排除普通登录和设备绑定资料。仅在客服主动起草、应用明确且没有业务风险等冲突时，缺少直接资料可使用标有来源的人工核查模板，询问请求时间和时区。模板仍需人工审核，不查询账号、不执行激活、不索要密码或验证码。

若遇到认证、限流、网络或本地检索故障，可按页面提示的环节查看日志中的「人工起草」记录。DeepSeek V4 的分类、翻译和复核采用非思考模式并请求 JSON，普通英文草稿首轮沿用原模式。截断时扩大预算重试一次，仍不完整的结果不会写入草稿。

## 海外应用识别

| 设备 | 对应应用 |
| --- | --- |
| 交换机 | **Amitres IOT** |
| 摄像头 | **Amitres** |

工作台在邮件详情的「处理决策」中展示应用类来信的产品判断。先核对本轮主题、正文中的设备和型号，再看客户提及的完整应用名。仅有应用名时按该应用筛选知识。应用归属本身不能证明具体型号支持云管理。

例如，客户把 GS108 添加到 Amitres 时，系统会保留客户提到的名称，提示核对交换机应用 Amitres IOT，并要求人工审核。两款应用同时出现或无法判断设备时，先澄清用途。若生成的草稿混用应用，系统会舍弃可疑步骤，保留简短的应用说明或追问。人工编辑时可以明确说明两款应用的区别。

## 回复复核与好评案例辅助

工作台「设置」可查看开关。「邮件详情」在原文与草稿上方显示本次复核结果。两项功能只用于新生成的草稿和人工重新起草，不批量处理老邮件。

- `workflow.reply_review_enabled` 控制模型复核。开启时，起草后会额外请求现有 AI 服务，增加等待时间和用量。复核只使用本轮主题、正文、起草时采用的知识依据和草稿。模型逐项判断型号、硬件和固件版本、功能、参数、证据、问题覆盖、商业承诺及操作风险。模型复核不代替对附件、原件和实际设备的人工核实。
- 本地规则独立检查可识别的型号、版本、规格、链接和风险措辞。模型不能覆盖规则命中的风险。任何一项未通过、模型超时、判断格式异常或正文超出起草范围，均保留草稿并阻止自动投递。关闭模型复核时仅运行本地规则。编辑正文后，页面标明原复核结论已失效，人工确认仍须核对最终文本。
- `workflow.case_assistance_enabled` 控制好评案例辅助。仅在有合格本地知识、无产品冲突时，从最近最多 200 条符合条件的回复中选取最多 2 条。要求已确认投递，最新评价是在发送后给出的「完全正确」，且可识别的型号、版本与技术问题匹配。缺少可核对的案例时按原流程起草。
- 只向起草模型提供固定排查提示，不传历史案例的原文、邮件编号或客户资料。复核模型不把排查提示当作事实依据。使用案例后，即使模型各项检查均通过，也必须人工批准。可从草稿上方的案例链接在新标签页核对原文。

## 候选 FAQ

1. 在已发送邮件上标记「完全正确」，或在人工工单中填写处理结果并结案。系统从符合条件的技术案例中提取预设标签和通用排查步骤，生成待审核条目。可在邮件详情手动提名其他符合条件的已投递回复或已结案工单。草稿好评不会自动沿用到实际发出的回复。
2. 打开「知识库 → 候选 FAQ」，核对原始案例，检查适用产品、标准问题、风险、操作步骤和英文回复。自动提取无法确定的内容需要人工补全。可以暂存或拒绝，待审内容不会进入检索。
3. 确认技术内容及隐私检查后再发布。系统复查来源、版本及同产品的标准问题，复用正式知识库的保存与索引流程。自动去重覆盖知识库根目录的结构化表单文档。普通文档仍需人工检查。索引失败时保留候选供重试，已变更的来源须重新核实。

## 相似历史案例

登录后打开「历史案例」，输入型号或现象，如 PoE 供电、VLAN、光模块等，可按问题类型筛选。也可以在邮件详情中展开「相似历史案例」，以当前来信为检索条件，再补充关键词。

- 系统优先从已确认投递的回复中取证。旧邮件没有投递记录时，要求邮件状态为已回复、有回复时间，且同一发件人和邮件编号只有一份不同的客服回复。人工工单只使用已解决状态的最近一次结案说明。未审批草稿、状态不确定的投递、重开未结案的工单均不作为处理方案。
- 检索在本机完成。根据可识别的型号、常见中英文网络术语和关键词排序，排除当前会话并合并重复内容。相关度分值反映文本匹配程度，不代表方案有多大概率有效。无法确认型号时，仍可能显示通用案例。使用前应核对型号、硬件版本、固件和现场条件。
- 检索不会修改草稿、向客户发信或将历史回复发给模型。结果摘录过滤了常见联系方式、凭据、签名和引用内容。客户在正文中提到的人名、公司名和其他非标准敏感内容可能保留。带有邮件标识的内部链接与案例均不应对外分享。

## 售后分析

打开「售后分析」后，页面默认展示全时段技术售后。可切换至全部来信，按自然日选择日期范围。在环形图、饼图、矩形树图、层级树或明细表中选择某一类型，可联动下方来信趋势、处理状态和转人工原因。点击趋势柱能放大时段。点击「导出 CSV」下载当前时段和统计范围的类型明细。

每封邮件按唯一邮件编号统计一次，排除自发、重复、已跳过的过期邮件及上述平台通知和广告。同一问题的多轮往来可能有多个编号。技术售后包括故障排查、安装配置、网络连接、软件固件、使用指导、其他技术问题、兼容性问题和技术参数咨询。沿用已有意图分类，旧标签「故障」归入故障排查，其余无法识别的分类单列为未分类。选择全部来信时另纳入业务问题、其他和未分类。

趋势按系统记录的收件日期统计，部分旧版记录保存的是入库时间。收件日期缺失时使用首次处理日期，两者均不可用的邮件只纳入全时段总量。处理状态是当前状态。转人工原因取首个阻断原因，历史转交复核单独统计。转人工占比不能作为故障率或客户问题未解决率。

在项目根目录运行 `python scripts/export_support_report.py` 可将报表导出到 `outputs/`。依赖已安装的 Python 项目环境和前端 Node.js 依赖。导出的 HTML 仅包含汇总数，使用浏览器直接打开即可切换图表、筛选和导出 CSV。它是生成时的静态数据快照，不会同步最新邮件。

## AI 回复质量排查

邮件原文和图片标签中识别到的已知型号完全不一致时，系统停止混用产品资料，改为起草型号与硬件版本确认请求，保留人工审核。固件上传、安装、刷写镜像等操作也会触发安全检查。单纯查询版本可以继续走普通技术咨询流程。

`python main.py quality-report 7` 按本机首次处理日期统计，包含今天，可选 1 到 365 天。报告只读数据库，不运行收信、AI 或发信。可以用它决定下一批应补齐哪些 FAQ。

- `sample_size` 为时间范围内的样本数，排除自发邮件。`unclassified` 是其中缺少有效决策记录的数量。`unknown_time` 单列全库无法确定首次处理日期的邮件，未计入样本。
- `actions` 是当时的 AI 处理决定，后续工单结案不改变这组计数。`reasons` 按邮件和原因去重，同一邮件可以有多个原因。
- `knowledge_gaps` 仅按明确标记为知识不足的邮件分类汇总。业务问题、收件地址无法核验和型号冲突不自动归为知识缺口。`web_search` 为使用过外搜的邮件数。报告不能代替人工核对回复准确率。

## 人工工单

进入工作台的「人工工单」页面，按状态、负责人或关键词筛选。也可以从一封转人工邮件的详情页进入对应工单。旧版没有记录人工处理结果的邮件会显示为待认领，处理前请先核对原邮箱的已发送记录。

1. 点击「认领」将当前登录用户登记为负责人，或选择「分配负责人」填写姓名。分派只登记责任人，不会创建登录账号或私信对方。
2. 用备注保存跟进信息。已通过原邮箱联系客户、正在等回复时，可切换至「等待客户」。收到答复后手动恢复处理。
3. 标为已解决时填写结案依据。需要再次跟进时填写重开原因。页面会保留每一步操作的人员、时间和备注。

工单操作不会发信，也不会改写草稿、投递状态或原邮件的转人工标记。邮件列表的「转人工」包含已结案记录，当前工作量以工单页的「未解决」为准。多人同时操作同一工单时，后提交的页面需要刷新并核对最新记录。

待认领以首次处理时间起算，处理中从认领、改派、恢复处理或重开时起算。满 24 小时标为超时，添加备注不重置计时。等待客户和已解决期间暂停催办。旧记录缺少可靠的起始时间时不推算超时。

### 数据库备份与历史时间修复

备份命令会复制 SQLite 中已经提交的更改，包含邮件内容和登录数据。备份文件只应存放在可信位置，不要提交到 Git。附件、邮件原件、知识库和本机配置需另外备份。恢复前先停止工作台和后台任务，在隔离目录核对备份及相应文件，避免将不同版本的数据库和 WAL 文件混用。

修复命令默认只预览。只有旧版入库时间和同一发件人的首次客户会话时间一致，且处于唯一收件任务实际处理时段内，才会补齐空缺的首次处理时间。无可靠证据的记录保持原样。备份失败时停止修复。

## Windows 后台运行

### 邮件轮询与监控计划任务

```powershell
python main.py install-task
```

该命令安装两个相互独立的计划任务，默认均每 5 分钟运行一次：

- `EmailAIAgentSemiAuto`：使用 `pythonw.exe` 调用根目录 `main.py once`，负责收信和处理邮件；
- `EmailAIAgentMonitor`：使用 `pythonw.exe` 调用根目录 `main.py monitor`，负责规则检查和钉钉通知。

两项任务都会明确设置项目根目录为工作目录，隐藏运行，错过计划后尽快补跑，并忽略同一任务的重叠实例。监控任务比邮件任务错开 2 分钟，减少同时争用 SQLite 和网络资源。监控任务独立于邮件轮询，因此一次收信进程异常退出后，后续监控仍能发现长时间未成功轮询。

每次轮询的执行顺序如下：

1. 读取工作台保存的模式并恢复租约过期的任务。
2. 根据邮箱 `UIDVALIDITY` 和上次扫描 UID 增量发现新邮件，原文原子保存到 `data/inbox_spool/` 后在 SQLite 中登记任务。
3. 按 `processing.max_concurrent` 从本地暂存区并发处理任务。邮箱暂时不可用时，本地已入账任务仍可继续处理。
4. 明确的临时错误按配置退避重试，超过最大尝试次数后进入死信。
5. 草稿、转人工、已发送和超期跳过的任务才同步 IMAP 已读状态。未解决的死信保留原有已读状态。
6. SMTP 进入发送阶段后若结果不明，任务进入“待确认发送”，系统不会自动再次发送。

已回复的原邮件再次到达时，相应任务记为 `duplicate`，不会生成新的投递记录。历史补收任务可设置 `seen_hold=1` 保留原有已读标记，后续正常收件不受影响。邮件列表中的“历史补核”显示已从历史异常恢复、仍待人工核实的工单。待确认发送的任务即使转交人工，也会在核实前继续显示在异常处理中心。

运行库保存的原件位置使用暂存目录内的相对路径。切换运行目录时请同步复制原件。旧绝对路径只有在新目录内能够找到对应原件并且摘要一致时才会重定位。清理错误会保留引用和日志，不会阻止下一轮收信。

单封拉取失败时，系统将补拉记录和游标一起写入数据库，再处理其他邮件。补拉与已读写回分别按 1、5、30、60 分钟退避，后续每小时重试。断线时在下一轮重新连接。补拉仅针对相同账号、文件夹和 UIDVALIDITY，每轮最多处理一批新邮件及批量上限四分之一的补拉任务，补拉名额至少为 1。已读回写每轮最多 20 条。

后台只在有空闲处理能力时领取下一封邮件，每轮最多领取 `processing.batch_size` 封。每次领取都有独立凭证。异步处理期间，每经过三分之一的租期尝试续租。凭证过期或被其他进程接管后，旧任务不能改写邮件、安排重试或创建投递。

准备投递（`send_prepared`）时独立计时，时限取自 `processing.lease_seconds`，默认 600 秒。准备超时且尚未提交 SMTP 的邮件，会在提交前检查或超时后的下一轮轮询中恢复为待审核草稿。若已记录登录失败但程序在安排重试前退出，系统从失败时间再等待一个完整时限后恢复。恢复时保留已保存的人工编辑内容，不自动补发。若原邮件已删除或已办结，关联任务转入死信，供人工核对。

查看状态：

```powershell
Get-ScheduledTask -TaskName "EmailAIAgentSemiAuto"
Get-ScheduledTaskInfo -TaskName "EmailAIAgentSemiAuto"
Get-ScheduledTask -TaskName "EmailAIAgentMonitor"
Get-ScheduledTaskInfo -TaskName "EmailAIAgentMonitor"
```

`LastTaskResult` 为 `0` 表示最近一次执行成功。若为非零值，请检查 `logs/email_agent.log`，并确认任务 Action 中：

- `Execute` 是不含额外引号的 `pythonw.exe` 完整路径；
- `Arguments` 是 `"项目路径\\main.py" once`；
- `WorkingDirectory` 是项目根目录。

移除任务：

```powershell
python main.py remove-task
```

该命令会同时删除邮件轮询和运行监控任务。

### Web 工作台登录自启

```powershell
python main.py install-web-task
```

该命令将 `web_app.py` 注册到当前用户的 Windows 登录启动项，并通过 `pythonw.exe` 在后台启动。

移除登录自启并停止服务：

```powershell
python main.py remove-web-task
```

## 运行监控与钉钉告警

### 配置钉钉机器人

1. 首次接入前暂停监控计划任务，保留收信任务。这样配置期间不会向群内发送队列里的旧告警。
2. 在目标钉钉群中添加自定义机器人，选择加签。将机器人提供的完整地址写入项目根目录 `.env` 的 `DINGTALK_WEBHOOK_URL`，将加签密钥写入 `DINGTALK_SECRET`。
3. 在项目根目录执行 `python main.py enable-mail-alerts`。此命令会向群里发送一条不含邮件信息的测试通知。钉钉确认成功后，系统才记录启用起点。若回执超时，先查看群消息，程序不会自动重试测试通知。
4. 执行 `python main.py monitor-status`，确认 `dingtalk.configured` 和 `dingtalk.mail_notifications_enabled` 均为 `true`。启用 `EmailAIAgentMonitor` 计划任务。已在运行的 Web 工作台需要重启以读取新配置。

工作台的“测试通知”和 `python main.py test-alert` 只测试通道，每次确认后会发出一条群消息，不会改变邮件订阅。已经接入的环境可直接查看“运行监控”或执行 `monitor-status`，无需重复测试。

不要把真实 Webhook 或加签密钥写入 `config.yaml`、日志、截图、工单或版本库。未配置 Webhook 时，监控规则和 Web 页面仍可正常使用，通知会保留在 SQLite 中等待通道配置完成。

### 群内提醒范围

运行告警沿用下方阈值。邮件提醒默认每 5 分钟汇总一次，只包含本轮新增的新邮件、待审核和转人工数量，不包含客户地址、姓名、主题、正文或附件。没有新增时不发送邮件汇总。邮件须先完成收件解析，同一封信可同时计入新邮件和待审核，不能把三项相加作为收件总数。

首次启用和停用后重新启用都会跳过已有收件任务和历史告警。系统按邮件标识和处理状态去重，重复收取、自发邮件、已跳过的旧邮件不会重复计数。只想停用邮件汇总时执行 `python main.py disable-mail-alerts`，尚未提交的邮件汇总也会停止补发。更换目标群前先停用邮件汇总并暂停监控任务，再按首次接入流程操作。

新增邮件转人工后，达到 24 小时跟进期限会在同一条汇总里显示「跟进超时」数量，每次跟进周期只统计一次。历史工单可在工作台筛选，群里不补发催办。汇总显示最初统计时间，网络重试后送达的数量可能与工作台当前状态不同。

### 默认告警规则

监控逐条领取通知并在提交前复查最新状态。已失效或过期的通知标记为 `suppressed`，保留审计且停止补发。如果提交后进程退出导致结果无法确定，系统保留失败记录并停止队列自动重试。

默认值位于 `config.yaml` 的 `monitoring` 段：

将 `monitoring.enabled` 设为 `false` 会停止规则评估和通知投递；仅需暂时关闭钉钉时，可将 `monitoring.dingtalk.enabled` 设为 `false`。关闭期间不会删除已有告警和历史记录。

| 规则 | 默认触发条件 |
| --- | --- |
| IMAP 连续失败 | 连续失败 3 次 |
| 邮件轮询停滞 | 15 分钟没有成功轮询 |
| AI 服务失败率 | 30 分钟内至少 5 次调用，失败率达到 50% |
| API 鉴权或额度 | 发现鉴权、权限或额度耗尽错误 |
| SMTP 待确认 | 至少 1 封且最旧记录已等待 10 分钟 |
| 死信堆积 | 未处置死信达到 3 条 |
| 知识库重建 | 最近一次重建失败 |

同一问题首次触发时发送一次告警；问题持续且未确认时，默认每 60 分钟最多提醒一次。人工“确认”表示已经有人接手，只会停止重复提醒，不会把问题标记为恢复。规则连续两次检查正常后，系统才会将告警置为“已恢复”并发送一次恢复通知。

运行详情可在 [http://127.0.0.1:8765/monitoring](http://127.0.0.1:8765/monitoring) 查看。该页面沿用 Web 工作台登录和 CSRF 防护，支持立即检查、查看时间线、确认告警和测试通知。命令行也可使用：

```powershell
python main.py monitor
python main.py monitor-status
python main.py test-alert
```

健康事件和已完成通知的详细记录默认保留 90 天；告警生命周期记录会继续保留用于审计。监控数据库只保存经过筛选的组件、结果、错误分类、HTTP 状态码和计数，不保存客户邮件正文、附件内容、提示词、原始服务响应、Webhook 或密钥。

监控任务与业务任务位于同一台电脑。它能发现单个邮件任务崩溃、服务失败和数据堆积，但电脑断电、网络完全中断、Windows 计划任务服务停止或整机不可用时，同机监控也无法向钉钉发送通知。生产环境如需覆盖整机故障，应再配置一项来自其他主机或云平台的外部存活探测。

## 知识库

业务知识文件放在根目录 `knowledge/` 中。当前支持：

- `.json`
- `.txt`
- `.md`
- `.docx`
- `.xlsx`

可以直接放入目录，也可以通过 Web 工作台上传。上传和删除完成后会调用统一的 `rebuild()` 重建检索索引。

知识文件建议：

- 使用明确的产品型号和章节标题；
- 一个章节集中描述一个型号或一个技术主题；
- 参数单位、固件版本和兼容条件应写完整；
- 避免将未经确认的销售承诺混入技术资料；
- 更新资料后检查旧版本是否仍会造成知识冲突。

### 比较本地重排效果

默认启用 `rag.reranker.provider: local`。只调整前 12 条达标候选中同一文档、同一主题、同一型号的片段顺序，优先展示原因或处理步骤。原置信度、最低分和跨主题顺序保持不变。可将 `rag.reranker.enabled` 设为 `false` 恢复原排序。选择 `cross_encoder` 需另备 FastEmbed 依赖及兼容的离线模型目录 `model_path`。加载或推理失败时保留原检索顺序。

以下命令基于同一次召回比较原顺序与重排结果。使用本机 Ollama 和临时索引副本，无需收件或调用外部聊天模型。

```powershell
.\.venv\Scripts\python.exe -X utf8 -B scripts/compare_reranker.py
.\.venv\Scripts\python.exe -X utf8 -B scripts/compare_reranker.py --holdout
```

优先看 `evidence_hit_at_1`（首条含可用依据）和 `evidence_hit_at_3`（前三条含可用依据），同时核对无答案问题的误召回率 `false_positive_rate`。出现检索降级、过期样本或重排未生效时脚本返回非零退出码。

### RAG 接口

领域层定义了与具体检索算法无关的协议：

```python
class KnowledgeRetriever(Protocol):
    def retrieve(
        self,
        query: RetrievalQuery,
        top_k: int = 3,
    ) -> list[KnowledgeHit]: ...

    def rebuild(self) -> IndexStats: ...
```

`KnowledgeHit` 统一包含正文、来源、章节、置信度和 lexical/vector/fusion/rerank 扩展分数。当前默认由 `HybridKnowledgeRetriever` 实现 BM25、型号约束、向量召回和 RRF；Embedding 或重排模型不可用时安全降级，不需要修改邮件服务和 Web 路由。

## 项目结构

```text
email-ai-agent/
├─ main.py                         # CLI 兼容启动器
├─ web_app.py                      # Web 兼容启动器
├─ start.bat                       # Windows 推荐 Web 启动入口
├─ scripts/
│  ├─ start_web.ps1                # 环境检查、前端构建和服务替换
│  └─ frontend.bat                 # 两个前端批处理入口共用的安装与构建流程
├─ config.yaml                     # 非敏感业务配置
├─ requirements.txt
├─ src/email_agent/
│  ├─ bootstrap.py                 # 依赖组装
│  ├─ cli.py                       # CLI 命令分发
│  ├─ config.py                    # 配置与环境变量加载
│  ├─ paths.py                     # 项目路径解析
│  ├─ domain/
│  │  ├─ mail_jobs.py              # 收件任务和投递记录的状态转换
│  │  ├─ mail_routing.py           # 业务诉求、高风险操作与回复审核规则
│  │  ├─ web_query.py              # 提取可用于外部搜索的公开技术词和型号
│  │  ├─ models.py                 # 领域数据模型
│  │  └─ repositories.py           # 检索协议和上下文格式化
│  ├─ application/
│  │  ├─ delivery_service.py       # 持久化 SMTP 投递与人工确认
│  │  ├─ email_service.py          # 邮件处理编排
│  │  ├─ mail_retrieval.py         # 本地证据筛选、产品冲突和外部查询构造
│  │  ├─ mail_ingestion.py         # UID 增量发现与原始邮件入账
│  │  ├─ mail_worker.py            # 带租约的持久化任务执行器
│  │  ├─ review_service.py         # 草稿审核服务
│  │  ├─ knowledge_service.py      # 知识文件管理服务
│  │  ├─ health_reporting.py       # 脱敏运行健康事件上报
│  │  ├─ alert_engine.py           # 告警规则评估
│  │  └─ monitoring_service.py     # 告警生命周期与通知编排
│  ├─ infrastructure/
│  │  ├─ database.py               # SQLite
│  │  ├─ mail_fetcher.py           # IMAP
│  │  ├─ mail_job_store.py         # 邮件任务、投递和事件 SQLite 账本
│  │  ├─ mail_sender.py            # SMTP 与草稿文件
│  │  ├─ raw_mail_spool.py         # 原始 RFC 822 邮件暂存
│  │  ├─ media_storage.py          # 邮件图片、视频和关键帧本地存储
│  │  ├─ attachment_storage.py     # 普通附件保存和文本提取
│  │  ├─ multimodal.py             # DeepSeek 多模态识别
│  │  ├─ product_index.py          # 产品型号和结构化事实索引
│  │  ├─ llm.py                    # AI API
│  │  ├─ monitoring_store.py       # 监控事件、告警和通知 SQLite 账本
│  │  ├─ dingtalk.py               # 钉钉机器人通知
│  │  ├─ windows_tasks.py          # 邮件轮询与监控计划任务
│  │  └─ knowledge/
│  │     ├─ loaders.py             # 文档加载
│  │     ├─ lexical.py             # BM25 与精确检索
│  │     ├─ vector_index.py        # 向量索引
│  │     ├─ hybrid.py              # 混合检索与 RRF
│  │     └─ factory.py             # 检索器工厂
│  └─ web/
│     ├─ app.py                    # Flask 应用工厂
│     ├─ auth.py                   # 会话、密码和 CSRF 校验
│     ├─ routes/                   # 分业务维护的 API 路由
│     └─ dist/                     # Vue 构建产物
├─ frontend/                       # Vue 3 + Vite 前端源码
├─ tests/                          # Python 单元测试和集成测试
├─ docs/                           # 启动说明、模板和设计记录
├─ knowledge/                      # 本地知识文件
├─ data/                           # SQLite 运行数据，不提交
└─ drafts/                         # 待审核草稿，不提交
```

### 如何定位业务代码

收信入口是 `main.py`。`mail_ingestion.py` 先落盘原始邮件，再登记任务并推进邮箱游标。`mail_worker.py` 领取任务后调用 `email_service.py`。同步和异步处理共用 `mail_retrieval.py`，由它根据邮件、附件和产品资料筛选本地证据。自动回复规则仍由 `email_service.py` 判断。人工审批经过 `review_service.py`，最终投递由 `delivery_service.py` 记录和执行。

Web 入口是 `web_app.py`。应用工厂 `web/app.py` 注册一个以 `/api` 为前缀的蓝图。新增接口时，先在对应业务文件中定义视图，再在 `frontend/src/api/` 补充客户端调用。若新增业务文件，还要在 `web/routes/api.py` 中导入，确保装载路由。

| 业务 | 后端路由文件 | 主要页面 |
| --- | --- | --- |
| 初始化、登录与密码 | [auth.py](src/email_agent/web/routes/auth.py) | Login、Settings |
| 邮件、附件与审批 | [mail.py](src/email_agent/web/routes/mail.py) | MailList、MailDetail |
| 知识库与文章编辑 | [knowledge.py](src/email_agent/web/routes/knowledge.py) | Knowledge、KnowledgeEditor |
| 运行模式与连接测试 | [settings.py](src/email_agent/web/routes/settings.py) | Settings |
| 任务异常与投递确认 | [operations.py](src/email_agent/web/routes/operations.py) | Operations |
| 监控、告警与通知 | [monitoring.py](src/email_agent/web/routes/monitoring.py) | Monitoring |

`data/`、`drafts/` 和 `logs/` 存放运行数据。`output/`、`outputs/` 和 `docs/contracts/` 存放本机交付资料。`switch-tester/` 是独立的交换机测试项目。修改邮件系统时，请将格式化和测试限制在下方列出的目录内。

## 数据与状态

默认运行数据：

- SQLite 数据库：`data/emails.db`
- 草稿目录：`drafts/`
- 知识目录：`knowledge/`
- 多模态媒体目录：`data/media/`
- 普通附件目录：`data/attachments/`
- 原始邮件暂存目录：`data/inbox_spool/`
- 运行健康事件、任务心跳、告警生命周期和通知投递记录：同一个 `data/emails.db`

常见邮件状态：

| 状态 | 含义 |
| --- | --- |
| `pending` | 正在处理 |
| `draft_ready` | 草稿已生成，等待审核 |
| `escalated` | 需要人工处理 |
| `replied` | 已发送回复 |
| `rejected` | 人工拒绝发送 |
| `failed` | 处理失败 |
| `skipped_self` | 发件人为自身账号，已跳过 |
| `skipped_stale` | 邮件超过配置的处理时间范围，已跳过 |

SQLite 使用现有 schema 和数据文件，不需要执行破坏性迁移。

从旧目录升级到新目录时，可在 `.env` 中将 `EMAIL_AGENT_RUNTIME_ROOT` 指向旧项目根目录：

```dotenv
EMAIL_AGENT_RUNTIME_ROOT=D:\email-ai-agent-old
```

设置后，新版代码和 `config.yaml` 仍从当前项目加载，但会复用旧目录中的 `data/`、`drafts/`、日志和向量索引，因此旧邮件、附件、审核记录和管理员数据会继续可见。同目录覆盖升级不需要设置该变量；切换前应先停止旧版进程，并备份 SQLite 数据库。

持久化任务的关注状态：

| 状态 | 含义 | 人工操作 |
| --- | --- | --- |
| `retry_wait` | 明确失败，等待自动重试 | 可转人工 |
| `dead_letter` | 达到最大尝试次数 | 可重新分析或转人工 |
| `awaiting_confirmation` | SMTP 已进入发送阶段，但结果无法确认 | 可确认已发送、明确授权新邮件重发或转人工 |

授权重发必须填写原因，并创建新的外发 `Message-ID`。系统不会对 `sending` 或 `awaiting_confirmation` 状态自动重发，避免客户收到重复回复。

邮件详情会核对投递账本。发送结果不明时显示“待确认发送”和当次提交的正文，暂停草稿编辑、批准与拒绝。请先到异常处理中心核实。自动发送未收到明确回执时，处理决策记录为 `awaiting_confirmation`，阻断原因为 `smtp_uncertain`。旧记录无需重写。

多模态媒体清单保存在 `processed_emails.media_manifest`，识别结果保存在 `processed_emails.multimodal_trace`。普通附件清单保存在 `processed_emails.attachment_manifest`，处理决策保存在 `processed_emails.decision_trace`。这些数据用于审核追溯和 Web 详情页展示，不会写入知识库索引。

## 运行测试

项目测试可直接使用 Python 标准库 `unittest`：

```powershell
python -m unittest discover -s tests -v
```

开发环境安装了 `pytest` 时，也可以使用与持续验证相同的精简输出：

```powershell
python -m pytest -q -p no:cacheprovider
```

编译检查：

```powershell
python -m compileall -q src main.py web_app.py tests
```

测试覆盖：

- IMAP/LLM 异步调用、无控制台后台运行和邮件并发上限；
- 关键词、向量、混合检索和来源信息；
- 图片附件、正文内嵌图片、视频关键帧、多模态识别结果、普通附件提取、产品索引和 Web 审核展示；
- 中文型号和技术术语；
- 知识文件上传、删除和失败回滚；
- 草稿编辑、可靠批准、SMTP 投递账本、结果不明阻断重发和人工处置审计；
- 临时 SQLite 数据兼容；
- 监控规则边界、告警去重、通知租约、钉钉错误处理、恢复通知和计划任务；
- Web URL、模板、认证和 CSRF 校验。

测试不会连接真实邮箱、发送真实邮件或删除真实知识文件。

## 常见问题

### 提示缺少邮箱账号、密码或 API Key

确认项目根目录存在 `.env`，变量名称与 `.env.example` 一致。不要只修改 `.env.example`。

### IMAP 登录失败

检查：

1. 邮箱是否启用了 IMAP/SMTP；
2. 是否使用完整邮箱地址；
3. 是否使用客户端专用密码；
4. `config.yaml` 中服务器地址和端口是否与邮箱服务商一致。

### AI 意图分析连续失败

按以下顺序检查：

1. 确认 `.env` 中的 `AI_API_KEY` 有效，且账户余额、模型权限和请求额度正常；
2. 确认 `config.yaml` 中 `ai.api_base`、`ai.provider` 和 `ai.model` 属于同一个服务；
3. 在当前机器上确认能够访问对应 API 地址，并检查是否存在代理、证书或 DNS 问题；
4. 查看 `logs/email_agent.log` 中首次失败的 HTTP 状态码和错误正文，不要只看后续重试提示；
5. 修复配置后，在 Web 工作台“异常处理”中对死信选择“重新分析”。

明确的临时错误会按 `processing.retry_delays_seconds` 自动退避重试；达到 `processing.max_attempts` 后进入死信，避免单封异常邮件无限重试。多模态失败还应单独检查 `MULTIMODAL_API_KEY` 和 `multimodal.model`。

### 没有收到钉钉告警

按以下顺序检查：

1. 执行 `python main.py monitor-status`，确认 `dingtalk.configured` 为 `true`；
2. 执行 `python main.py test-alert`，查看安全错误分类，不要把真实 Webhook 粘贴到日志或工单；
3. 如果机器人启用了加签，确认 `.env` 中同时填写了 `DINGTALK_SECRET`；
4. 在 Web 工作台“运行监控”中查看通知通道最近状态；
5. 查看 `Get-ScheduledTaskInfo -TaskName "EmailAIAgentMonitor"`，确认最近结果为 `0`；
6. 修改 `.env` 后重启相关进程，避免旧进程继续使用启动时读取的环境变量。

钉钉返回 HTTP 200 但业务 `errcode` 非零时也会记为发送失败，并按配置退避重试。通知失败不会中断收信、AI 处理、草稿生成、SMTP 投递或知识库操作。

### 邮箱中存在新邮件，但任务没有发现

按以下顺序检查：

1. 手动执行 `python main.py test`，确认 IMAP 登录正常；
2. 执行 `python main.py once`，观察 UID 扫描、任务发现和暂存日志；
3. 查看 `Get-ScheduledTaskInfo -TaskName "EmailAIAgentSemiAuto"` 的 `LastTaskResult`；
4. 查看 `logs/email_agent.log` 是否出现“开始新一轮邮件检查”；
5. 如果任务配置异常，重新执行 `python main.py install-task`。

计划任务成功执行时 `LastTaskResult` 应为 `0`。系统按 UID/UIDVALIDITY 记住扫描位置，不依赖未读标记去重。默认只发现最近 30 天的邮件；需要补处理更早邮件时，应先谨慎调大 `processing.mail_lookback_days`。已入账任务可在 IMAP 暂时不可用时继续处理；需要人工关注的任务请在 Web 工作台“异常处理”中查看。

### 发送结果不明或任务进入死信

进入 Web 工作台的“异常处理”：

1. `死信` 可在核实历史回复及修复异常后选择“重新分析”，也可以转人工。原文无法解析时，系统会在转交时补建工单。原件仍可用时，登录后可在详情中下载原始邮件。
2. `待确认发送` 应先到邮箱服务商的已发送目录核对；
3. 已找到原邮件时选择“确认已发送”，该操作不会调用 SMTP；
4. 只有明确确认原邮件未发送时，才选择“确认未发送并重发”，系统会创建一封新的外发邮件并记录原因；
5. 无法确认时选择“转人工”记录交接原因。待确认投递仍保留在异常中心，核对完成前不要重复发送。

### 邮件生成草稿但没有自动发送

在 `semi_auto` 模式下，生成草稿后必须人工批准。全自动模式下请查看邮件详情里的阻断原因和备注，检查是否触发了人工审核规则，或发生投递准备超时。核对收件人和正文后，可在 Web 工作台批准，也可以执行以下命令。

```powershell
python main.py approve MESSAGE_ID
```

不建议在未充分验证知识库和安全规则前启用 `full_auto`。

### 知识文件上传后没有匹配结果

检查文件是否包含客户邮件中的产品型号、错误代码或明确技术术语。当前默认使用 Hybrid 检索，融合 BM25、型号精确召回和向量召回；Embedding 不可用时会降级为 BM25。还应检查 `rag.min_confidence`，低于阈值的结果不会作为回复依据。

### `start.bat` 启动的不是最新页面

当前启动器会比较 `frontend/src/`、`package.json`、锁文件和 Vite 配置与 `src/email_agent/web/dist/index.html` 的更新时间。如果检测到前端变更，会自动重新构建并替换运行在目标端口上的本项目旧进程。

如果仍看到旧页面：

1. 确认根目录同时存在 `start.bat` 和 `scripts/start_web.ps1`；
2. 查看启动窗口是否出现前端构建错误，必要时进入 `frontend/` 执行 `npm ci` 和 `npm run build`；
3. 浏览器执行强制刷新，或清除该地址的缓存后重新登录；
4. 确认访问的是启动窗口显示的实际地址和端口，而不是旧书签。

### 端口 8765 被占用

检查正在运行的 Web 进程：

```powershell
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" |
    Where-Object { $_.CommandLine -like "*web_app.py*" } |
    Select-Object ProcessId, CommandLine
```

可以先执行以下命令停止本项目 Web 服务：

```powershell
python main.py remove-web-task
```

新版 `start.bat` 会自动停止占用目标端口的本项目旧服务；如果端口属于其他程序，则会拒绝强行停止并显示进程号。此时可关闭对应程序，或设置其他 `WEB_PORT` 后重新启动。

## 代码格式

Python 采用 4 空格缩进，前端采用 2 空格缩进，建议行宽均为 100。项目根目录的 `.editorconfig`、`ruff.toml` 与 `frontend/.prettierrc.json` 定义具体规则。注释优先说明业务限制、异常处理和设计原因。

在项目根目录运行以下命令。开发工具 Ruff 单独安装，前端工具由 `frontend/package-lock.json` 锁定。

```powershell
python -m pip install ruff==0.14.10
python -m ruff check main.py web_app.py src/email_agent tests
python -m ruff format --check main.py web_app.py src/email_agent tests
npm --prefix frontend ci
npm --prefix frontend run format:check
npm --prefix frontend test
npm --prefix frontend run build
```

需要自动排版时，去掉 `ruff format` 命令中的 `--check`，前端执行 `npm --prefix frontend run format`。`src/email_agent/web/dist/` 由构建命令生成，Flask 直接读取该目录。

## 开发说明

- Web 路由应只调用应用服务，不直接操作 SQLite 或知识目录。
- 应用层通过领域协议使用检索功能，避免绑定具体向量数据库。
- 新增知识检索实现时，应返回 `KnowledgeHit` 并支持 `rebuild()`。
- 新功能应使用临时目录、临时 SQLite 和伪造 SMTP 客户端进行测试。
- 不要在自动测试中发送真实邮件、删除真实邮件或修改真实知识文件。

## 许可证

当前仓库未声明开源许可证。未经项目所有者明确授权，不应视为允许复制、分发或商用。
