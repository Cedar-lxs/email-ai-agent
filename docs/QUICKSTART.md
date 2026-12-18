# 启动邮件审核工作台

以下步骤适用于 Windows。命令从含有 `main.py` 和 `web_app.py` 的项目根目录运行。已有环境和配置时，直接执行第 2 步。

## 1. 首次配置

安装 Python 3.10 或更高版本。需要构建前端时，还需安装 Node.js 18 或 20 及以上版本。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path -LiteralPath .env)) { Copy-Item .env.example .env }
```

在本机 `.env` 中配置 `MAIL_ACCOUNT`、`MAIL_PASSWORD` 和 `AI_API_KEY`。邮箱使用客户端专用密码。多模态、向量检索、网络搜索和告警的设置见[完整配置说明](../README.md#快速开始)。

## 2. 打开工作台

```powershell
.\start.bat
```

启动器会检查依赖、按需构建前端，并替换目标端口上的本项目旧服务。默认地址为 [http://127.0.0.1:8765](http://127.0.0.1:8765)。首次访问时在本机创建管理员。已有账号直接登录，改密入口在“设置”页。

Web 服务监听本机所有 IPv4 接口。开放局域网访问前请先阅读[局域网设备访问](../README.md#局域网设备访问)。

## 3. 检查运行模式

在“设置”页核对实际模式。首次使用建议选择“半自动”，由人工审核后批准发送。已保存的模式优先于 `config.yaml` 的初始值。

`start.bat` 负责启动审核工作台。需要收信时再单独启动轮询或计划任务，详见 [CLI 命令](../README.md#cli-命令)。直接运行 `python main.py` 会处理邮件。

## 常用入口

- [故障排查](../README.md#常见问题)
- [前端开发与构建](../frontend/README.md)
- [售后知识库模板](templates/售后问题问答知识库模板.md)
