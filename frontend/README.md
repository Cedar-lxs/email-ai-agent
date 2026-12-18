# 邮件审核工作台前端

工作台使用 Vue 3、Vue Router、Pinia 和 Element Plus。日常使用见[快速启动](../docs/QUICKSTART.md)。下面的开发命令均从项目根目录执行。

## 本地开发

按快速启动说明配置 Python 和 `.env`。先启动后端，再在第二个终端启动 Vite。

```powershell
.\.venv\Scripts\python.exe web_app.py
```

```powershell
npm --prefix frontend ci
npm --prefix frontend run dev
```

打开 Vite 输出的地址，默认为 [http://localhost:5173](http://localhost:5173)。开发服务器将 `/api` 转发到 `http://127.0.0.1:8765`。如果后端改了端口，同步调整 [vite.config.js](vite.config.js) 中的代理目标。

## 源码入口

| 路径 | 用途 |
| --- | --- |
| [src/main.js](src/main.js) | 创建 Vue 应用，注册 Pinia、路由和 Element Plus |
| [src/router/index.js](src/router/index.js) | 页面路由、按需加载和登录跳转 |
| [src/views/](src/views/) | 登录、邮件、知识库、异常处理、监控和设置页面 |
| [src/api/](src/api/) | 按业务模块封装 HTTP 请求，对应[后端路由](../README.md#如何定位业务代码) |
| [src/store/auth.js](src/store/auth.js) | 保存显示用的用户名和登录状态 |
| [src/utils/request.js](src/utils/request.js) | 携带会话和 CSRF 令牌，统一处理错误 |
| [src/utils/mailDisplay.js](src/utils/mailDisplay.js) | 列表和详情共用的状态标签与时间格式 |

会话由后端验证，页面使用 HttpOnly Cookie。首次登录需要创建管理员。管理员在设置页修改密码后，所有设备都需要重新登录。图标由使用它们的页面或组件单独导入。

## 检查和构建

```powershell
npm --prefix frontend run format:check
npm --prefix frontend test
npm --prefix frontend run build
```

执行 `npm --prefix frontend run format` 可自动排版。构建会重写 `src/email_agent/web/dist/`，请将修改保存在 `frontend/src/`。发布到 Flask 工作台时应同时更新生成的 `index.html` 和对应的 `assets/`。

Windows 下也可以运行根目录的 `build-frontend.bat`。本地缺少 Vite 时它会先安装依赖。`setup-frontend.bat` 每次都先安装依赖。两者共用 [scripts/frontend.bat](../scripts/frontend.bat)。
