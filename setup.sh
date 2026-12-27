#!/bin/bash
# ⚜️YTB下载器 - 一键安装脚本 (全新系统跑一遍, 之后 ./start.sh 直接启动)
#
# 自动安装运行所需的全部依赖: Python3 / yt-dlp / ffmpeg / curl
# 所有下载均走中国大陆可直接访问的镜像源, 全程无需访问 GitHub:
#   - yt-dlp : pip 清华 TUNA → 阿里 → 中科大 镜像, 装进项目内 .venv/ 虚拟环境
#   - ffmpeg : npmmirror 静态构建(免 sudo) / Homebrew 清华瓶镜像 / 系统包管理器
#   - curl   : 系统包管理器
# 幂等设计: 重复执行安全, 已安装的组件自动跳过。支持 macOS 与主流 Linux 发行版。
#
# 用法: ./setup.sh

set -u
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR" || exit 1

BIN_DIR="$DIR/bin"          # 项目内二进制目录 (ffmpeg 静态构建)
VENV_DIR="$DIR/.venv"       # Python 虚拟环境 (yt-dlp)
FFMPEG_VER="${FFMPEG_VER:-b6.1.1}"   # npmmirror 上的 ffmpeg-static 版本, 可用环境变量覆盖

# ---------- 国内镜像源(按顺序尝试, 失败自动切换) ----------
PIP_MIRRORS=(
  "https://pypi.tuna.tsinghua.edu.cn/simple"    # 清华 TUNA
  "https://mirrors.aliyun.com/pypi/simple/"     # 阿里云
  "https://mirrors.ustc.edu.cn/pypi/simple"     # 中科大 USTC
)
NPMMIRROR_BASES=(   # ffmpeg 静态构建 (npmmirror, npm 二进制镜像同源, 大陆直连)
  "https://registry.npmmirror.com/-/binary/ffmpeg-static/$FFMPEG_VER"
  "https://registry.npmmirror.com/-/binary/ffmpeg-static/b6.0"
  "https://registry.npmmirror.com/-/binary/ffmpeg-static/b5.0.1"
)
BREW_BOTTLE_DOMAIN="https://mirrors.tuna.tsinghua.edu.cn/homebrew-bottles"       # Homebrew 清华瓶镜像
BREW_API_DOMAIN="https://mirrors.tuna.tsinghua.edu.cn/homebrew-bottles/api"

info() { printf '\033[1;34m[setup]\033[0m %s\n' "$*"; }
ok()   { printf '\033[1;32m[ ok ]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[warn]\033[0m %s\n' "$*"; }
err()  { printf '\033[1;31m[fail]\033[0m %s\n' "$*" >&2; }

OS="$(uname -s | tr '[:upper:]' '[:lower:]')"
ARCH="$(uname -m)"
FAIL=0

have() { command -v "$1" >/dev/null 2>&1; }

# Linux 下非 root 时借助 sudo 装系统包
SUDO=""
if [ "$(id -u)" != "0" ] && have sudo; then SUDO="sudo"; fi

# 用系统包管理器安装软件包(自动识别发行版)
pkg_install() {
  local what="$1"; shift
  if   have apt-get; then $SUDO apt-get install -y "$@" \
    || { err "apt-get 安装 $what 失败"; return 1; }
  elif have dnf;     then $SUDO dnf install -y "$@" \
    || { err "dnf 安装 $what 失败"; return 1; }
  elif have yum;     then $SUDO yum install -y "$@" \
    || { err "yum 安装 $what 失败"; return 1; }
  elif have pacman;  then $SUDO pacman -S --noconfirm --needed "$@" \
    || { err "pacman 安装 $what 失败"; return 1; }
  elif have zypper;  then $SUDO zypper --non-interactive install "$@" \
    || { err "zypper 安装 $what 失败"; return 1; }
  elif have apk;     then $SUDO apk add --no-cache "$@" \
    || { err "apk 安装 $what 失败"; return 1; }
  else
    warn "无法识别系统包管理器, 未能自动安装 $what (可尝试: $* )"
    return 1
  fi
}

echo "==============================================="
echo " ⚜️ YTB下载器 依赖安装 (macOS / Linux)"
echo " 镜像源: TUNA · 阿里云 · npmmirror (大陆直连)"
echo "==============================================="

# ---------------- [1/4] Python 3 ----------------
info "[1/4] 检查 Python 3…"
PY="$(command -v python3 || command -v python || true)"

if [ -z "$PY" ]; then
  if [ "$OS" = "darwin" ] && have brew; then
    info "未找到 Python, 通过 Homebrew(清华镜像) 安装…"
    export HOMEBREW_BOTTLE_DOMAIN="$BREW_BOTTLE_DOMAIN" HOMEBREW_API_DOMAIN="$BREW_API_DOMAIN"
    brew install python3 && PY="$(command -v python3 || true)"
  elif [ "$OS" = "darwin" ]; then
    info "未找到 Python, 唤起 Xcode 命令行工具安装器(苹果国内 CDN, 可直连)…"
    xcode-select --install >/dev/null 2>&1 || true
    err "请在弹窗完成安装后, 重新运行 ./setup.sh"
    exit 1
  else
    info "未找到 Python, 通过系统包管理器安装…"
    if have apt-get; then pkg_install "Python3" python3 python3-venv || true
    else pkg_install "Python3" python3 || true; fi
    PY="$(command -v python3 || command -v python || true)"
  fi
fi

if [ -z "$PY" ]; then
  err "无法获得 Python 3, 安装中止。请手动安装后重试: sudo apt install python3 / brew install python3"
  exit 1
fi

PYVER="$("$PY" -c 'import sys; print("%d%02d" % sys.version_info[:2])' 2>/dev/null || echo 0)"
if [ "$PYVER" -lt 309 ]; then
  warn "Python 版本偏低 ($("$PY" --version 2>&1)), yt-dlp 只会安装较旧兼容版, 建议 ≥3.9"
fi
ok "Python: $("$PY" --version 2>&1) ($PY)"

# ---------------- [2/4] yt-dlp ----------------
info "[2/4] 安装 yt-dlp…"
YTDBIN=""
if have yt-dlp; then
  YTDBIN="$(command -v yt-dlp)"
  ok "系统已存在, 直接复用: $YTDBIN ($(yt-dlp --version 2>/dev/null))"
else
  VENV_PY="$VENV_DIR/bin/python3"

  # 优先建项目内虚拟环境(不污染系统、无需 sudo)
  if [ ! -x "$VENV_PY" ]; then
    info "创建虚拟环境 .venv …"
    if ! "$PY" -m venv "$VENV_DIR"; then
      # Debian/Ubuntu 常需单独安装 python3-venv
      if have apt-get; then
        warn "创建失败, 尝试安装 python3-venv 后重试…"
        pkg_install "python3-venv" python3-venv && "$PY" -m venv "$VENV_DIR"
      fi
    fi
  fi

  installed=0
  if [ -x "$VENV_PY" ]; then
    for m in "${PIP_MIRRORS[@]}"; do
      info "从镜像安装 yt-dlp: $m"
      "$VENV_PY" -m pip install --upgrade -q pip >/dev/null 2>&1 || true   # 顺手升级 pip(尽力而为)
      if "$VENV_PY" -m pip install -U --disable-pip-version-check \
            --retries 3 --timeout 30 -i "$m" yt-dlp; then installed=1; break; fi
      warn "镜像 $m 安装失败, 切换下一个…"
    done
  else
    warn "无法创建虚拟环境, 退回用户目录安装 (pip install --user)…"
    for m in "${PIP_MIRRORS[@]}"; do
      if "$PY" -m pip install --user -U --disable-pip-version-check \
            --retries 3 --timeout 30 -i "$m" yt-dlp; then installed=1; break; fi
      warn "镜像 $m 安装失败, 切换下一个…"
    done
  fi

  if [ "$installed" = 1 ]; then
    YTDBIN="$VENV_DIR/bin/yt-dlp"; [ -x "$YTDBIN" ] || YTDBIN="$(command -v yt-dlp || true)"
    ok "yt-dlp 安装完成: ${YTDBIN:-未知} ($("$YTDBIN" --version 2>/dev/null))"
  else
    err "yt-dlp 安装失败。可手动执行(任选镜像):"
    err "  $PY -m pip install yt-dlp -i https://pypi.tuna.tsinghua.edu.cn/simple"
    FAIL=1
  fi
fi

# ---------------- [3/4] ffmpeg ----------------
info "[3/4] 安装 ffmpeg…"
FFDBIN=""
if have ffmpeg; then
  FFDBIN="$(command -v ffmpeg)"
  ok "系统已存在, 直接复用: $FFDBIN ($(ffmpeg -version 2>/dev/null | head -1 | awk '{print $3}'))"
else
  got=0

  # a) macOS + Homebrew → 清华瓶镜像
  if [ "$OS" = "darwin" ] && have brew; then
    info "通过 Homebrew(清华镜像) 安装 ffmpeg…"
    export HOMEBREW_BOTTLE_DOMAIN="$BREW_BOTTLE_DOMAIN" HOMEBREW_API_DOMAIN="$BREW_API_DOMAIN"
    if brew install ffmpeg && have ffmpeg; then got=1; FFDBIN="$(command -v ffmpeg)"; fi
  fi

  # b) npmmirror 静态构建(免 sudo, macOS/Linux 通用, 大陆直连)
  if [ "$got" != 1 ]; then
    FNAME=""
    case "$OS/$ARCH" in
      darwin/arm64|darwin/aarch64)        FNAME="darwin-arm64" ;;
      darwin/x86_64)                      FNAME="darwin-x64"   ;;
      linux/aarch64|linux/arm64)          FNAME="linux-arm64"  ;;
      linux/armv7*|linux/arm*)            FNAME="linux-arm"    ;;
      linux/i[3-6]86)                     FNAME="linux-ia32"   ;;
      linux/x86_64)                       FNAME="linux-x64"    ;;
    esac
    if [ -n "$FNAME" ] && have curl; then
      mkdir -p "$BIN_DIR"
      for base in "${NPMMIRROR_BASES[@]}"; do
        info "下载 ffmpeg 静态构建: $base/ffmpeg-$FNAME.gz (约 20~30 MB)"
        if curl -fL --connect-timeout 15 --retry 2 -o "$BIN_DIR/ffmpeg.gz" \
             "$base/ffmpeg-$FNAME.gz" && gunzip -f "$BIN_DIR/ffmpeg.gz"; then
          chmod +x "$BIN_DIR/ffmpeg"
          # macOS arm64 要求二进制至少做 ad-hoc 签名, 失败时补签一次
          if ! "$BIN_DIR/ffmpeg" -version >/dev/null 2>&1 && [ "$OS" = "darwin" ]; then
            codesign --force --sign - "$BIN_DIR/ffmpeg" >/dev/null 2>&1 || true
          fi
          if "$BIN_DIR/ffmpeg" -version >/dev/null 2>&1; then
            got=1; FFDBIN="$BIN_DIR/ffmpeg"
            ok "ffmpeg 安装完成: $FFDBIN ($("$FFDBIN" -version 2>/dev/null | head -1 | awk '{print $3}'))"
            break
          fi
          warn "下载的文件无法运行, 切换下一个源…"
        else
          warn "下载失败, 切换下一个源…"
        fi
      done
    fi
  fi

  # c) 系统包管理器兜底(Linux; 部分发行版仓库源本身即国内镜像)
  if [ "$got" != 1 ]; then
    info "尝试通过系统包管理器安装 ffmpeg…"
    pkg_install "ffmpeg" ffmpeg && have ffmpeg && { got=1; FFDBIN="$(command -v ffmpeg)"; }
  fi

  if [ "$got" != 1 ]; then
    err "ffmpeg 安装失败。可手动安装: brew install ffmpeg / sudo apt install ffmpeg"
    FAIL=1
  else
    ok "ffmpeg 就绪: $FFDBIN"
  fi
fi

# ---------------- [4/4] curl (抓封面用) ----------------
info "[4/4] 检查 curl…"
if have curl; then
  ok "curl 已存在: $(command -v curl)"
else
  warn "缺少 curl(用于抓取视频封面, 缺失不影响下载主流程), 尝试安装…"
  pkg_install "curl" curl || warn "curl 安装失败, 可稍后手动安装"
fi

# ---------------- 汇总 ----------------
echo
if [ "$FAIL" = 0 ]; then
  ok "全部依赖就绪 🎉"
  echo "  Python : $("$PY" --version 2>&1)"
  [ -n "$YTDBIN" ] && echo "  yt-dlp : $("$YTDBIN" --version 2>/dev/null)  ($YTDBIN)"
  [ -n "$FFDBIN" ] && echo "  ffmpeg  : $("$FFDBIN" -version 2>/dev/null | head -1 | awk '{print $3}')  ($FFDBIN)"
  echo
  echo "下一步: ./start.sh 启动服务 (页面 http://127.0.0.1:8420)"
  echo "提示:   下载代理默认 socks5://127.0.0.1:7897, 请在页面按需修改/关闭"
else
  err "部分依赖安装失败, 请查看上方日志; 问题解决后重新运行 ./setup.sh 即可(幂等)"
  exit 1
fi