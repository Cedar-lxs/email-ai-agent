# 在这台 Windows 电脑上部署 BGE-M3

适用于 `D:\email-ai-agent`。采用 **Windows 原生 Ollama + BGE-M3 + 现有 SQLite 混合检索**。DeepSeek 继续负责邮件分析和起草。先用本机独立索引验证，再切换正式配置。整个准备阶段无需打开邮箱、发送邮件或调用云端模型。

## 这台电脑怎么选

| 本机检查 | 推荐配置 |
| --- | --- |
| Windows 11 x64，Ryzen 5 4500U，6 个逻辑处理器 | 使用 Windows 原生安装包，按 CPU 性能规划，接电后在业务低峰建库 |
| AMD Radeon 集成显卡 | 让 Ollama 自动选择处理器，用 `ollama ps` 查看实际结果。先用默认驱动，不强制启用显卡加速 |
| 系统可用总内存 15.4 GiB，检查时空闲约 2.4 GiB | 先关闭闲置虚拟机和占内存较多的软件。建议任务管理器显示至少 5 GiB 可用后再建库，首次每批 1 条 |
| C 盘剩余约 30 GiB，D 盘约 231 GiB | 程序按默认位置安装，模型放 `D:\AI\Ollama\models`，与 Git 项目分开 |
| 968 个知识片段，原 Qwen 索引 968 条 | 新建 `data\vector_store\bge-m3.sqlite`。保留 `index.sqlite`，不同模型即便维度相同也要分别建库 |

5 GiB 是为 Windows、邮件程序和集显留出余量的建议值。内存余量会随使用情况变化。[Ollama 的 BGE-M3 模型](https://ollama.com/library/bge-m3)下载约 1.2 GB，文件大小不能代表运行时占用。[模型卡](https://huggingface.co/BAAI/bge-m3)列出的稠密向量为 1024 维，支持多语言。现有系统沿用 BM25 和 RRF。

## 1. 安装 Ollama 并把模型放到 D 盘

如果本机已经安装 Ollama 和 BGE-M3，直接从第 2 步验证。首次部署时打开普通 PowerShell，用当前 Windows 账号设置模型目录。已有其他 Ollama 模型的电脑请先核对原目录，这一步会影响同一账号下的全部 Ollama 模型。

```powershell
$models = 'D:\AI\Ollama\models'
New-Item -ItemType Directory -Path $models -Force | Out-Null
[Environment]::SetEnvironmentVariable('OLLAMA_MODELS', $models, 'User')
$env:OLLAMA_MODELS = $models
```

从 [Ollama 官方 Windows 下载页](https://ollama.com/download/windows) 获取并运行 `OllamaSetup.exe`。安装后若程序已在后台运行，先从系统托盘退出 Ollama，再从开始菜单启动，让它读取新目录。重新打开 PowerShell，逐行执行。

```powershell
ollama --version
ollama pull bge-m3
ollama list
Get-ChildItem -LiteralPath 'D:\AI\Ollama\models' -Name
```

模型列表应有 `bge-m3:latest`，D 盘模型目录应有 `blobs` 和 `manifests`。本机使用默认端口 11434，无需为它配置公网或局域网访问。安装与加速方式可查 [Windows 安装说明](https://docs.ollama.com/windows) 和 [硬件支持](https://docs.ollama.com/gpu)。

## 2. 先验证模型能否响应

在项目根目录执行以下命令。后面步骤都使用这个目录和项目自带的 Python 环境。[配套工具](examples/bge_m3_check.py) 的 `probe` 只把两句中英文样例发送到本机 `http://127.0.0.1:11434/v1/embeddings`，使用和邮件系统相同的客户端。

```powershell
Set-Location -LiteralPath 'D:\email-ai-agent'
.\.venv\Scripts\python.exe -X utf8 -B .\docs\examples\bge_m3_check.py probe
ollama ps
```

- 两次均输出 `dimensions=1024`，最后看到 `PASS probe` 再继续。首次请求可能包含加载时间，`seconds` 是每次实际耗时。
- 立即查看 `ollama ps` 的 `PROCESSOR` 列。显示 `100% CPU` 可以正常使用。若自动使用 GPU 或部分 GPU，先看响应和内存表现。详见 [Ollama FAQ](https://docs.ollama.com/faq)。
- 若连接失败，先从开始菜单启动 Ollama。桌面程序未运行时，也可在另一个 PowerShell 窗口执行 `ollama serve` 并保持该窗口打开。如果提示端口已占用，先检查现有服务。

## 3. 用本地知识库试建独立索引

保持工作台原配置，暂停编辑知识库。确认内存有余量后执行下方命令。工具会把知识片段逐条交给本机 Ollama，每次请求最多等待 120 秒，生成的向量写入 BGE-M3 专用索引。原 Qwen 索引、`.env` 和 `config.yaml` 都保留原状。

```powershell
.\.venv\Scripts\python.exe -X utf8 -B .\docs\examples\bge_m3_check.py prepare
```

首次要处理全部片段，窗口可能较长时间没有新输出。保持电脑唤醒，可在另一窗口运行 `ollama ps`。项目在一轮向量生成全部完成后才写入，若中途失败，本轮未落库的片段需要重新计算。

**放行条件**　最后一行是 `PASS prepare`，两条查询均为 `mode=hybrid  degraded=False`，且 `vectors` 等于 `chunks` 并大于 0。知识库未变时预计两者都是 968。`hits=0` 表示没有结果达到置信度门槛，需另查内容匹配度。若这里失败，保留目前配置，按文末排查。

## 4. 切换项目配置

先暂停邮件轮询，避免改到一半时新进程读到混合配置。将原有两份配置备份在本机用户目录，记下打印的路径。备份包含密钥，请勿上传、发送或提交到 Git。

```powershell
$backup = Join-Path $env:LOCALAPPDATA ('EmailAgent\before-bge-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
New-Item -ItemType Directory -Path $backup -ErrorAction Stop | Out-Null
Copy-Item -LiteralPath '.\.env', '.\config.yaml' -Destination $backup -ErrorAction Stop
Write-Output $backup
```

选择 `provider: "ollama"` 后，检索器只使用 YAML 中的本机地址和模型。已有的 `EMBEDDING_*` 环境变量会被忽略，无需修改系统变量或填写云端密钥。切回 `openai_compatible` 时才会重新读取它们。

在 `config.yaml` 现有的 `rag` 段内，按下方层级更新对应字段。保留未列出的分块、候选数量和置信度等字段。`api_base` 只写到 `/v1`，客户端会补上 `/embeddings`，对应 [Ollama 兼容接口](https://docs.ollama.com/api/openai-compatibility)。

```yaml
rag:
  mode: "hybrid"
  index_path: "./data/vector_store/bge-m3.sqlite"
  embedding:
    provider: "ollama"
    api_base: "http://127.0.0.1:11434/v1"
    model: "bge-m3"
    dimensions: 1024
    batch_size: 1
    timeout: 120
    retries: 1
  reranker:
    enabled: true
    provider: "local"
    top_n: 12
```

`local` 使用本地规则，无需下载重排模型。系统先完成型号筛选和置信度判断，再从达标候选中取前 12 条。对于同一来源、相同主题和相同型号匹配结果的片段，优先展示原因和处理方案，保留限制条件、规格和风险提示的原有位置。关闭重排只需将 `rag.reranker.enabled` 改为 `false` 并重启相关服务，无需重建向量库。

在项目根目录验证本机连接、索引和中英文查询。

```powershell
.\.venv\Scripts\python.exe -X utf8 -B main.py rag-health
.\.venv\Scripts\python.exe -X utf8 -B .\docs\examples\bge_m3_check.py verify
```

`prepare` 仅在建库进程中关闭重排。`verify` 支持关闭重排或显式使用 `local`。每条查询的 `reranker=applied` 表示已执行重排，`skipped` 表示达标候选不足两条，`disabled` 表示已关闭。向量服务或重排发生降级时验证会失败。

看到 `PASS verify` 后，再从通过验证的环境重启审核工作台和原来的轮询服务。若使用 Windows 计划任务，核对它的运行账号和环境，避免同时启动第二个轮询进程。`verify` 检查当前进程实际读取的配置，不能替代对已启动服务的验证。打开工作台的「系统设置 → 连接检测 → 检测向量服务」，核对实际模型、维度、匹配的片段数和耗时。重启电脑后，也要确认 Ollama 在轮询之前可用。

## 5. 灰度验收与回退

1. 先保持半自动审核。检查一封**新处理**邮件的知识检索记录，确认没有降级提示。旧邮件保留历史状态。
2. 选有标准答案的中英文问题，覆盖同义改写、相近型号、无关提问。用下面命令看前几条来源和内容，检查型号、故障与解决方案是否匹配。`rag-search` 能返回结果时仍可能只用 BM25，需要结合 `verify` 判断。
3. 如果内存仍充足且界面流畅，可把 `batch_size` 调到 2，再观察后续资料更新耗时。单封邮件通常只查询一个向量，调大批量对这种请求帮助有限。暂时保留 `min_confidence: 0.65`，抽查后再决定是否调整。

```powershell
.\.venv\Scripts\python.exe main.py rag-search "交换机重启后端口无法恢复连接"
.\.venv\Scripts\python.exe main.py rag-search "Switch port link stays down after reboot"
```

| 现象 | 处理 |
| --- | --- |
| `probe` 连接失败或模型不存在 | 确认 Ollama 正在运行，执行 `ollama list`，核对是否已下载 `bge-m3` |
| 建库时内存紧张、窗口卡顿 | 保持每批 1 条，关闭其他模型和闲置虚拟机，低峰时重试。需要释放模型内存时，在无请求时运行 `ollama stop bge-m3` |
| `verify` 提示旧变量，或新邮件仍出现原百炼 403 | 检查 YAML 里是否选择了 `ollama` 并确认服务已重启。云端模式会读取旧变量 |
| `vectors` 与 `chunks` 不一致 | 核对知识库是否变化、文件解析是否成功，重新执行 `prepare` 和 `verify` |
| 检索正常但答案不准 | 对照来源、型号和置信度，保留人工审核。服务可用和业务答案正确需分开检验 |

**回退**　暂停轮询和工作台。若还在原 PowerShell 窗口，可使用上面的 `$backup`。若已重新打开窗口，先将它设为第 4 步记下的本地备份目录。核对两份文件后再执行恢复。若之后还改过其他配置，只手工还原 Embedding 字段和旧索引路径，避免覆盖后续修改。

```powershell
if (-not $backup) { throw 'Set the backup folder first.' }
Get-ChildItem -LiteralPath $backup -Force -Name
```

确认目录里有 `.env` 和 `config.yaml`，再执行以下两行。

```powershell
Copy-Item -LiteralPath (Join-Path $backup '.env') -Destination '.\.env' -Force -ErrorAction Stop
Copy-Item -LiteralPath (Join-Path $backup 'config.yaml') -Destination '.\config.yaml' -Force -ErrorAction Stop
```

从原启动环境重启两项服务。保留两份 SQLite 文件，回退无需重新计算原索引。若原百炼访问权限仍未恢复，系统仍可能降级到 BM25。

> **本地处理范围**　以上步骤只把知识库向量化和查询向量计算迁到本机。邮件分类、翻译和草稿生成仍按现有 DeepSeek 配置运行。
