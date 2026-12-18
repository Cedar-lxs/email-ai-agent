@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul

if /i not "%~1"=="setup" if /i not "%~1"=="build" (
    echo 用法: %~nx0 setup ^| build
    exit /b 2
)

node.exe -e "const major = Number(process.versions.node.split('.')[0]); process.exit(major === 18 || major >= 20 ? 0 : 1)" 2>nul
if errorlevel 1 (
    echo [错误] 请安装 Node.js 18 或 20 及以上版本。
    exit /b 1
)
where.exe npm.cmd >nul 2>nul
if errorlevel 1 (
    echo [错误] 找不到 npm，请检查 Node.js 安装和 PATH 配置。
    exit /b 1
)

pushd "%~dp0..\frontend" || exit /b 1
if not exist "package.json" (
    echo [错误] 未找到 frontend\package.json。
    popd
    exit /b 1
)

rem setup 每次安装依赖，build 在本地 Vite 可用时直接构建。
if /i "%~1"=="build" if exist "node_modules\.bin\vite.cmd" goto :build
echo 正在安装前端依赖...
call npm.cmd install
set "result=%errorlevel%"
if not "%result%"=="0" goto :finish

:build
echo 正在构建前端...
call npm.cmd run build
set "result=%errorlevel%"
if "%result%"=="0" echo 构建完成，输出目录为 src\email_agent\web\dist。

:finish
popd
exit /b %result%
