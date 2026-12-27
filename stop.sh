#!/bin/bash
# ⚜️YTB下载器 - 停止脚本
DIR="$(cd "$(dirname "$0")" && pwd)"
KILLED=0

# 1) pid 文件
if [ -f "$DIR/.server.pid" ]; then
  PID=$(cat "$DIR/.server.pid")
  if kill -0 "$PID" 2>/dev/null; then
    kill "$PID" 2>/dev/null && KILLED=1
  fi
  rm -f "$DIR/.server.pid"
fi

# 2) 按命令行匹配「python* … server.py」(任意目录部署均可; 兼容 macOS 大写 P 的框架路径,
#    以 server.py 结尾锚定, 不会误伤编辑器等无关进程)
if pkill -f "[pP]ython[0-9.]* .*server\.py$" 2>/dev/null; then
  KILLED=1
fi

sleep 0.5

# 3) 兜底: 若 8420 端口仍被 python 进程占用, 精确停掉它
for p in $(lsof -ti tcp:8420 2>/dev/null); do
  CMD=$(ps -p "$p" -o command= 2>/dev/null)
  case "$CMD" in
    *ython*) kill "$p" 2>/dev/null && KILLED=1 ;;
  esac
done

sleep 0.5
LEFT=$(lsof -ti tcp:8420 2>/dev/null)
if [ -n "$LEFT" ]; then
  for p in $LEFT; do kill -9 "$p" 2>/dev/null; done
fi

if [ "$KILLED" = "1" ]; then
  echo "✅ 服务已停止"
else
  echo "服务未在运行"
fi
