@echo off
chcp 65001 >nul
cd /d %~dp0
echo ============================================
echo   智护安康 · 本地预览
echo ============================================
if not exist node_modules (
  echo 正在安装依赖...
  call npm.cmd install --no-audit --no-fund
)
echo 正在构建...
call npm.cmd run build:demo
echo.
echo 启动中，浏览器打开下面任一地址即可：
echo   本机:   http://127.0.0.1:4173
echo   局域网: 用 ipconfig 查看 IPv4 地址后访问 http://你的IP:4173
echo.
call npm.cmd run preview
pause
