#!/bin/bash
# ⚜️YTB下载器 - 启动脚本 (依赖缺失时先运行 ./setup.sh)
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR" || exit 1

URL="http://127.0.0.1:8420"

# 优先使用 setup.sh 安装的项目内依赖(.venv 里的 yt-dlp、bin 里的 ffmpeg), 再找系统 Homebrew
export PATH="$DIR/.venv/bin:$DIR/bin:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

PY="$DIR/.venv/bin/python3"
[ -x "$PY" ] || PY="$(command -v python3 || true)"

# 匹配「python* … server.py」(命令行以 server.py 结尾; macOS 下 python3 可能被解析为
# 大写 P 的框架路径, 故兼容大小写), 避免误伤恰好打开过该文件的编辑器等进程
is_running() {
  if [ -f "$DIR/.server.pid" ]; then
    local pid; pid=$(cat "$DIR/.server.pid" 2>/dev/null)
    [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && return 0
  fi
  pgrep -f "[pP]ython[0-9.]* .*server\.py$" >/dev/null 2>&1 && return 0
  lsof -ti tcp:8420 >/dev/null 2>&1 && return 0   # 端口被占也视为已运行
  return 1
}

open_page() {
  if command -v open >/dev/null 2>&1; then open "$URL"
  elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$URL" >/dev/null 2>&1 &
  fi
}

# 已在运行则直接打开页面
if is_running; then
  echo "服务已在运行，直接打开页面…"
  open_page
  exit 0
fi

[ -n "$PY" ] || { echo "❌ 未找到 Python3, 请先运行 ./setup.sh"; exit 1; }
command -v yt-dlp >/dev/null 2>&1 \
  || echo "⚠️  未检测到 yt-dlp, 下载任务会失败; 请先运行 ./setup.sh"

# 后台启动(绝对路径, 便于 stop.sh 识别), 日志写入 server.log
nohup "$PY" "$DIR/server.py" > server.log 2>&1 &
echo $! > .server.pid

sleep 1
PID=$(cat .server.pid)
if kill -0 "$PID" 2>/dev/null; then
  echo "✅ 已启动 (PID $PID)"
  echo "   yt-dlp: $(command -v yt-dlp >/dev/null 2>&1 && yt-dlp --version || echo '未安装 ⚠️')"
  echo "   ffmpeg : $(ffmpeg -version 2>/dev/null | head -1 | awk '{print $3}' || echo '未安装 ⚠️')"
  echo "   页面: $URL"
  echo "   日志: $DIR/server.log"
  open_page
else
  echo "❌ 启动失败, server.log 末尾内容:"
  tail -5 server.log
  rm -f .server.pid
  exit 1
fi