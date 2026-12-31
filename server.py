#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
yt-dlp 下载助手 —— 零依赖后端(仅 Python 标准库), 无痕模式(任务只存内存)

用法:
    python3 server.py            # 监听 127.0.0.1:8420
浏览器打开 http://127.0.0.1:8420
"""

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

PORT = 8420
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
# PATH 优先查找 setup.sh 安装的本地依赖(.venv 里的 yt-dlp、bin 里的 ffmpeg), 再找系统 Homebrew
ENV = {**os.environ, "PATH": os.pathsep.join([
    os.path.join(BASE_DIR, ".venv", "bin"),
    os.path.join(BASE_DIR, "bin"),
    "/opt/homebrew/bin", "/usr/local/bin",
    os.environ.get("PATH", ""),
])}

# ---------------- 默认参数(前端未传时使用) ----------------
DEFAULTS = {
    "outdir": "~/Downloads",
    "mode": "audio",              # audio | video
    "resolution": "1080p",
    "audio_format": "mp3",
    "cookies": "chrome",          # ""|chrome|firefox
    "proxy": "socks5://127.0.0.1:7897",
    "no_playlist": False,
    "embed_cover": True,          # 音频嵌入压缩封面
}

COVER_MAX_SIDE = 500              # 嵌入封面的最大边长(px)
COVER_EXTS = ("mp3", "m4a", "flac", "opus", "ogg")   # 支持嵌封面的容器

# ---------------- 内存任务表(无痕: 不落盘) ----------------
jobs = OrderedDict()            # id -> job dict
jobs_lock = threading.Lock()

THUMBS = OrderedDict()          # id -> jpeg/png bytes (内存封面缓存)
THUMB_LIMIT = 60

JOB_FIELDS = (
    "id", "url", "title", "thumbnail", "duration", "uploader", "status",
    "mode", "resolution", "audio_format", "cookies", "proxy", "outdir",
    "write_subs", "sub_langs", "percent", "speed", "eta", "size_text",
    "status_text", "error", "created_at", "updated_at", "returncode",
)

BATCH_LIMIT = 500
MAX_CONCURRENT = 3               # 同时运行的下载任务上限, 超出排队等待(批量导入时防止进程爆炸)
_job_slots = threading.Semaphore(MAX_CONCURRENT)

# 内存容量控制(无痕模式下所有记录都在内存, 需要上限防止无限增长)
MAX_LOG_LINES = 3000             # 每个任务最多保留的日志行数, 超出裁剪最旧行(前端游标自动适配)
MAX_JOBS = 100                   # 内存中最多保留的任务数, 超出淘汰最早的已完成任务(页面轮询会自动移除卡片)


def new_job(p):
    job_id = uuid.uuid4().hex[:12]
    now = time.time()
    job = {
        "id": job_id,
        "url": p["url"],
        "title": None, "thumbnail": None, "duration": None, "uploader": None,
        "status": "running",     # running|done|error|stopped|interrupted
        "mode": p.get("mode") or DEFAULTS["mode"],
        "resolution": p.get("resolution") or DEFAULTS["resolution"],
        "audio_format": p.get("audio_format") or DEFAULTS["audio_format"],
        "cookies": p.get("cookies", DEFAULTS["cookies"]),
        "proxy": p.get("proxy", "") if "proxy" in p else DEFAULTS["proxy"],
        "outdir": p.get("outdir") or DEFAULTS["outdir"],
        "write_subs": bool(p.get("write_subs")),
        "sub_langs": (p.get("sub_langs") or "").strip(),
        "embed_cover": True if p.get("embed_cover") is None else bool(p["embed_cover"]),
        "thumb_url": None,         # 内部字段: 封面源地址
        "output_file": None,       # 内部字段: 下载产物最终路径
        "percent": 0.0, "speed": "", "eta": "", "size_text": "",
        "status_text": "排队中…", "error": None,
        "created_at": now, "updated_at": now, "returncode": None,
        "lines": [],             # 仅内存日志
        "log_dropped": 0,        # 已被裁剪的日志行数(用于适配前端增量游标)
        "proc": None,
    }
    with jobs_lock:
        jobs[job_id] = job
        _evict_finished_locked()   # 已持锁; 控制任务总数上限
    return job


def _evict_finished_locked():
    """淘汰最早的已完成任务, 使任务总数不超过 MAX_JOBS; 不动运行中的任务。需在 jobs_lock 内调用"""
    while len(jobs) > MAX_JOBS:
        victim = next((jid for jid, j in jobs.items() if j["status"] != "running"), None)
        if not victim:
            break                  # 全部在运行, 无法淘汰
        jobs.pop(victim, None)
        THUMBS.pop(victim, None)


def update_job(job_id, **kw):
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return
        job.update(kw)
        job["updated_at"] = time.time()


def append_line(job_id, text):
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return
        job["lines"].append(text)
        # 日志行数上限: 超出时裁剪最旧行, log_dropped 同步累计(前端增量游标据此适配)
        if len(job["lines"]) > MAX_LOG_LINES:
            drop = len(job["lines"]) - MAX_LOG_LINES
            del job["lines"][:drop]
            job["log_dropped"] += drop
        # 捕获 yt-dlp 的报错行, 展示在对应任务卡片上
        if text.startswith("ERROR"):
            job["error"] = text
        _parse_progress(job, text)


RE_PERCENT = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")
RE_SPEED_ETA = re.compile(
    r"at\s+([\d.]+[KM]i?B/s)(?:.*?\bETA\s+([0-9:]+|-))?", re.IGNORECASE)
RE_SIZE = re.compile(r"of\s*~?\s*([\d.]+\s*[KM]i?B)")


def _parse_progress(job, line):
    """从 yt-dlp 输出行解析进度/速度/ETA"""
    m = RE_PERCENT.search(line)
    if m:
        job["percent"] = float(m.group(1))
        job["status_text"] = f"下载中 {m.group(1)}%"
    ms = RE_SPEED_ETA.search(line)
    if ms:
        job["speed"] = ms.group(1)
        if ms.group(2):
            job["eta"] = "" if ms.group(2) == "-" else ms.group(2)
    msize = RE_SIZE.search(line)
    if msize:
        job["size_text"] = msize.group(1).replace(" ", "")

    low = line.lower()
    if "extracting url" in low or "downloading webpage" in low:
        job["status_text"] = "解析视频信息…"
    elif "merger" in low or "merging" in low:
        job["status_text"] = "ffmpeg 合并音视频…"
    elif "[ffmpeg" in low or "postprocess" in low or "extractaudio" in low:
        job["status_text"] = "后处理中(转码/封装)…"
    elif "has already been downloaded" in low:
        job["percent"] = 100.0
        job["status_text"] = "文件已存在,跳过下载"


def build_download_cmd(job):
    cmd = ["yt-dlp"]
    if job.get("cookies") in ("chrome", "firefox"):
        cmd += ["--cookies-from-browser", job["cookies"]]
    if job.get("proxy"):
        cmd += ["--proxy", job["proxy"]]

    outdir = os.path.expanduser(job.get("outdir") or DEFAULTS["outdir"])
    os.makedirs(outdir, exist_ok=True)
    job["outdir"] = outdir
    cmd += ["-P", outdir]

    if job.get("no_playlist"):
        cmd.append("--no-playlist")
    cmd += ["--concurrent-fragments", "4"]

    # 字幕: 下载并转为 srt; 视频模式额外内封进 mp4
    if job.get("write_subs"):
        langs = (job.get("sub_langs") or "").strip() or "zh,en"
        cmd += ["--write-subs", "--sub-langs", langs, "--convert-subs", "srt"]
        if job.get("mode") != "audio":
            cmd.append("--embed-subs")

    if job.get("mode") == "audio":
        afmt = (job.get("audio_format") or "mp3").lower()
        if afmt not in ("mp3", "m4a", "opus", "flac", "wav", "aac", "vorbis"):
            afmt = "mp3"
        cmd += ["-f", "bestaudio/best", "-x", "--audio-format", afmt]
        if afmt in ("mp3", "m4a", "opus"):
            cmd += ["--audio-quality", "0"]
        # 输出最终文件路径, 供封面嵌入使用
        if job.get("embed_cover"):
            cmd += ["--print", "after_move:filepath"]
    else:
        res = str(job.get("resolution") or "best").lower()
        if res == "best":
            fmtsel = "bv*+ba/b"
        else:
            h = int(re.sub(r"[^\d]", "", res) or 0)
            fmtsel = f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best"
        cmd += ["-f", fmtsel, "--merge-output-format", "mp4"]

    cmd.append(job["url"])
    return cmd


def fetch_metadata(job_id, url, cookies, proxy):
    """探测标题/封面等元数据(仅取首个视频), 失败不阻塞下载; 封面存内存"""
    cmd = ["yt-dlp", "-J", "--playlist-items", "1"]
    if cookies in ("chrome", "firefox"):
        cmd += ["--cookies-from-browser", cookies]
    if proxy:
        cmd += ["--proxy", proxy]
    cmd.append(url)
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=30, env=ENV, cwd=HOME)
        info = json.loads(proc.stdout or "{}")
    except Exception:
        return
    if not info:
        return

    is_playlist = info.get("_type") == "playlist"
    entries = info.get("entries") or []
    title = info.get("title") or ""
    thumb = info.get("thumbnail")
    if not thumb and entries:
        thumbs = entries[0].get("thumbnails") or []
        if thumbs:
            thumb = thumbs[-1].get("url")
    duration = info.get("duration") or (entries[0].get("duration") if entries else None)
    uploader = info.get("uploader") or info.get("channel") or ""

    total = info.get("playlist_count") or len(entries) or 1
    if is_playlist and total > 1:
        title = f"{title}(播放列表 · {total} 个视频)"

    update_job(job_id, title=title or None, duration=duration,
              uploader=uploader or None, thumb_url=thumb, status_text="获取信息完成")

    # 抓封面到内存缓存(经代理用 curl), 失败则跳过
    if thumb:
        try:
            cc = ["curl", "-sSL", "--max-time", "15"]
            if proxy:
                cc += ["--proxy", proxy]
            cc.append(thumb)
            r = subprocess.run(cc, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, timeout=20)
            data = r.stdout or b""
            if len(data) > 100:
                with jobs_lock:
                    THUMBS[job_id] = data
                    while len(THUMBS) > THUMB_LIMIT:
                        THUMBS.popitem(last=False)
                update_job(job_id, thumbnail=f"/thumbs/{job_id}")
        except Exception:
            pass


def _tail(text, n=3):
    """取 stderr 末尾若干行用于日志"""
    lines = [l for l in (text or "").splitlines() if l.strip()]
    return " | ".join(lines[-n:])[:300] if lines else "(无输出)"


def do_embed_cover(job_id):
    """把探测到的视频封面压缩后嵌入已下载的音频文件; 失败仅提示不影响任务"""
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return ""
        fpath, cover = job.get("output_file"), THUMBS.get(job_id)
        thumb_url, proxy = job.get("thumb_url"), job.get("proxy")

    ext = os.path.splitext(fpath or "")[1].lower().lstrip(".")
    if not fpath or not os.path.isfile(fpath):
        return ""
    if ext not in COVER_EXTS:
        append_line(job_id, f"[封面] {ext.upper()} 格式不支持嵌入, 已跳过")
        return " · 封面跳过"

    # 内存缓存没有则按源地址补抓一次
    if not cover and thumb_url:
        try:
            cc = ["curl", "-sSL", "--max-time", "15"]
            if proxy:
                cc += ["--proxy", proxy]
            cc.append(thumb_url)
            data = subprocess.run(cc, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, timeout=20).stdout or b""
            cover = data if len(data) > 100 else None
        except Exception:
            cover = None
    if not cover:
        append_line(job_id, "[封面] 未获取到封面图, 跳过嵌入")
        return " · 无封面"

    tmp = tempfile.mkdtemp(prefix="ytbcover_")
    try:
        src = os.path.join(tmp, "src.img")
        with open(src, "wb") as f:
            f.write(cover)
        small = os.path.join(tmp, "cover.jpg")
        r1 = subprocess.run(
            ["ffmpeg", "-y", "-i", src,
             "-vf", f"scale=w='min({COVER_MAX_SIDE},iw)':h=-2", "-q:v", "6", small],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, timeout=30, env=ENV)
        if r1.returncode != 0 or not os.path.isfile(small):
            append_line(job_id, "[封面] 封面压缩失败: " + _tail(r1.stderr))
            return ""

        out = fpath + ".cover-tmp." + ext
        cmd = ["ffmpeg", "-y", "-i", fpath, "-i", small,
               "-map", "0", "-map", "1", "-c", "copy",
               "-disposition:1", "attached_pic"]
        if ext == "mp3":
            cmd += ["-id3v2_version", "3"]
        elif ext in ("m4a", "flac"):
            cmd += ["-metadata:s:v", "title=Album cover",
                    "-metadata:s:v", "comment=Cover (front)"]
        cmd.append(out)
        r2 = subprocess.run(cmd, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, text=True, timeout=120, env=ENV)
        if r2.returncode == 0 and os.path.getsize(out) > 0:
            os.replace(out, fpath)
            append_line(job_id, f"[封面] 已嵌入音频 (≤{COVER_MAX_SIDE}px JPEG)")
            return " · 封面已嵌入"
        append_line(job_id, "[封面] 嵌入失败(主文件不受影响): " + _tail(r2.stderr))
        return ""
    except Exception as e:
        append_line(job_id, f"[封面] 处理异常, 跳过: {e}")
        return ""
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run_job(job_id):
    """入口: 受并发上限约束, 空闲槽位不足时排队等待"""
    with _job_slots:
        with jobs_lock:
            job = jobs.get(job_id)
            if not job or job.get("status") != "running":
                return                 # 排队期间被删除/停止
        _run_job(job_id)


def _run_job(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return
        url, cookies, proxy = job["url"], job["cookies"], job["proxy"]

    update_job(job_id, status_text="获取视频信息…")
    fetch_metadata(job_id, url, cookies, proxy)

    with jobs_lock:
        job = jobs.get(job_id)
        if not job or job.get("status") != "running":
            return                     # 已被删除/停止
        cmd = build_download_cmd(job)   # 锁内构建, 避免竞态访问
    update_job(job_id, status_text="启动 yt-dlp…")

    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, env=ENV, cwd=HOME, start_new_session=True)
    except FileNotFoundError:
        append_line(job_id, "错误: 找不到 yt-dlp, 请先在项目目录运行 ./setup.sh 完成安装")
        update_job(job_id, status="error", returncode=-1, status_text="yt-dlp 未安装(运行 ./setup.sh)")
        return

    with jobs_lock:
        if job_id not in jobs or jobs[job_id].get("status") != "running":
            try:                              # 启动瞬间被删除/停止
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            return
        jobs[job_id]["proc"] = proc
    append_line(job_id, "$ " + shlex.join(cmd))

    for line in proc.stdout:
        text = line.rstrip("\n")
        if not text.strip():
            continue
        # --print after_move:filepath 输出的是最终文件绝对路径(以保存目录开头)
        with jobs_lock:
            j = jobs.get(job_id)
            od = (j or {}).get("outdir") or ""
            rp = os.path.realpath(od) if od else ""
        s = text.strip()
        if (od and s.startswith(od + os.sep)) or (rp and s.startswith(rp + os.sep)):
            with jobs_lock:
                if job_id in jobs:
                    jobs[job_id]["output_file"] = s
        append_line(job_id, text)

    code = proc.wait()
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:                    # 已被删除
            return
        if job["status"] == "stopped":  # 用户主动停止, 保留该状态
            return
    ok = code == 0
    cover_note = ""
    if ok:
        with jobs_lock:
            j = jobs.get(job_id)
            want_cover = bool(j and j.get("mode") == "audio" and j.get("embed_cover"))
        if want_cover:
            cover_note = do_embed_cover(job_id)

    with jobs_lock:
        job = jobs.get(job_id)
        extra = {}
        if not ok and job and not job.get("error"):
            extra["error"] = f"yt-dlp 异常退出(退出码 {code}),展开日志查看详情"
        pct = 100.0 if ok else (job or {}).get("percent", 0)
    update_job(
        job_id,
        status="done" if ok else "error",
        returncode=code,
        percent=pct,
        speed="", eta="",
        status_text=("下载完成 ✅" if ok else f"失败(退出码 {code}) ❌") + cover_note,
        **extra,
    )


# ---------------- HTTP ----------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _origin_ok(self):
        """仅允许来自本页面(同源)的请求, 防止其他网站借浏览器打到本地服务"""
        origin = self.headers.get("Origin")
        if not origin:
            return True                      # 非浏览器请求(curl 等)放行
        return origin in (f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}")

    def _send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return None

    # ---------- GET ----------
    def do_GET(self):
        if not self._origin_ok():
            self.send_error(403)
            return
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            try:
                with open(os.path.join(BASE_DIR, "index.html"), "rb") as f:
                    body = f.read()
            except OSError:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        elif path == "/api/jobs":
            with jobs_lock:
                data = [{k: j.get(k) for k in JOB_FIELDS}
                        for j in sorted(jobs.values(), key=lambda x: -x["created_at"])]
            self._send_json({"jobs": data, "defaults": DEFAULTS})

        elif path == "/api/log":
            qs = parse_qs(parsed.query)
            job_id = (qs.get("id") or [""])[0]
            cursor = int((qs.get("cursor") or ["0"])[0])
            with jobs_lock:
                job = jobs.get(job_id)
                if not job:
                    self._send_json({"error": "任务不存在"}, 404)
                    return
                # 游标为绝对行号; 若头部已被裁剪(超出 MAX_LOG_LINES), 从最早可用行开始
                dropped = job.get("log_dropped", 0)
                if cursor < dropped:
                    cursor = dropped
                lines = job["lines"][cursor - dropped:]
                self._send_json({
                    "status": job["status"], "lines": lines,
                    "cursor": cursor + len(lines),
                })

        elif path.startswith("/thumbs/"):
            job_id = os.path.basename(path)
            with jobs_lock:
                data = THUMBS.get(job_id)
            if not data:
                self.send_error(404)
                return
            ctype = "application/octet-stream"
            if data[:3] == b"\xff\xd8\xff":
                ctype = "image/jpeg"
            elif data[:8] == b"\x89PNG\r\n\x1a\n":
                ctype = "image/png"
            elif data[8:12] == b"WEBP":
                ctype = "image/webp"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        elif path == "/api/info":
            self._send_json(VERSIONS)

        else:
            self.send_error(404)

    # ---------- POST ----------
    def do_POST(self):
        if not self._origin_ok():
            self.send_error(403)
            return
        parsed = urlparse(self.path)
        payload = self._read_body()
        if payload is None:
            self._send_json({"error": "请求格式错误"}, 400)
            return

        if parsed.path == "/api/start":
            url = (payload.get("url") or "").strip()
            if not url.startswith(("http://", "https://")):
                self._send_json({"error": "请输入以 http(s):// 开头的链接"}, 400)
                return
            job = new_job(payload | {"url": url})
            threading.Thread(target=run_job, args=(job["id"],), daemon=True).start()
            self._send_json({"id": job["id"]})

        elif parsed.path == "/api/retry":
            with jobs_lock:
                job = jobs.get(payload.get("id") or "")
                if not job:
                    self._send_json({"error": "任务不存在"}, 404)
                    return
                job_id = job["id"]
                job["status"] = "running"
                job["lines"] = []
                job["percent"] = 0.0
                job["speed"] = ""
                job["eta"] = ""
                job["size_text"] = ""
                job["returncode"] = None
                job["error"] = None
                job["status_text"] = "重新排队…"
            threading.Thread(target=run_job, args=(job_id,), daemon=True).start()
            self._send_json({"ok": True})

        elif parsed.path == "/api/stop":
            with jobs_lock:
                job = jobs.get(payload.get("id") or "")
                if not job:
                    self._send_json({"error": "任务不存在"}, 404)
                    return
                proc = job.get("proc")
                append_line(job["id"], "[用户中止]")
                update_job(job["id"], status="stopped", status_text="已停止",
                           speed="", eta="")
            if proc:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            self._send_json({"ok": True})

        elif parsed.path == "/api/delete":
            with jobs_lock:
                job = jobs.pop(payload.get("id") or "", None)
                if not job:
                    self._send_json({"error": "任务不存在"}, 404)
                    return
                proc = job.get("proc")
                THUMBS.pop(job["id"], None)
            if proc:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            self._send_json({"ok": True})

        elif parsed.path == "/api/clear-finished":
            with jobs_lock:
                ids = [jid for jid, j in jobs.items() if j["status"] != "running"]
                for jid in ids:
                    jobs.pop(jid, None)
                    THUMBS.pop(jid, None)
            self._send_json({"ok": True, "removed": len(ids)})

        elif parsed.path == "/api/start-batch":
            urls = payload.get("urls") or []
            valid = [u.strip() for u in urls
                     if isinstance(u, str) and u.strip().startswith(("http://", "https://"))]
            # 去重且保持顺序
            seen_u, uniq = set(), []
            for u in valid:
                if u not in seen_u:
                    seen_u.add(u)
                    uniq.append(u)
            if not uniq:
                self._send_json({"error": "没有有效的 http(s) 链接"}, 400)
                return
            truncated = len(uniq) > BATCH_LIMIT
            ids = []
            for u in uniq[:BATCH_LIMIT]:      # 同一批沿用相同参数
                job = new_job(payload | {"url": u})
                threading.Thread(target=run_job, args=(job["id"],), daemon=True).start()
                ids.append(job["id"])
            self._send_json({"ids": ids, "count": len(ids), "truncated": truncated})

        elif parsed.path == "/api/pick-folder":
            # 用 JXA + NSOpenPanel 而非 AppleScript 的 choose folder:
            # 后者依赖 StandardAdditions.osax 的术语表, 一旦系统里该 osax
            # 签名损坏(校验失败), choose folder/display dialog 会直接语法
            # 报错导致弹窗出不来; JXA 走 ObjC 桥不受影响, 弹的是同一个原生面板。
            # JXA 约定(踩坑记录): 无参 ObjC 方法必须裸属性访问(如 panel.runModal),
            # 加空括号会抛 TypeError(-2700); 带参方法才用普通调用。
            script = (
                'ObjC.import("Cocoa");'
                'var app = $.NSApplication.sharedApplication;'
                'try {'
                '  app.setActivationPolicy($.NSApplicationActivationPolicyAccessory);'
                '  app.activateIgnoringOtherApps(true);'
                '} catch (e) {}'                                   # 激活失败不影响选择
                'var panel = $.NSOpenPanel.openPanel;'
                'panel.setCanChooseFiles(false);'
                'panel.setCanChooseDirectories(true);'
                'panel.setAllowsMultipleSelection(false);'
                'panel.setMessage("选择下载位置");'
                'panel.setPrompt("选择");'
                'var out = "";'
                'if (Number(panel.runModal) === 1 && panel.URL) {'  # 1 = NSModalResponseOK
                '  var u = ObjC.unwrap(panel.URL.path);'
                '  if (u) out = u;'
                '}'
                'out;'
            )
            try:
                r = subprocess.run(["osascript", "-l", "JavaScript", "-e", script],
                                   capture_output=True, text=True, timeout=300)
                out = (r.stdout or "").strip()
                if out:
                    self._send_json({"path": out.rstrip("/") or "/"})
                elif r.returncode == 0:
                    self._send_json({"cancelled": True})   # 用户点了取消
                else:
                    self._send_json(
                        {"error": (r.stderr or "").strip() or "无法打开文件夹选择器"}, 500)
            except subprocess.TimeoutExpired:
                self._send_json({"cancelled": True})
            except FileNotFoundError:
                self._send_json(
                    {"error": "文件夹选择器仅 macOS 可用, 请手动输入路径"}, 500)

        elif parsed.path == "/api/open-folder":
            p = os.path.expanduser(payload.get("path") or "")
            if not (p and os.path.isdir(p)):
                self._send_json({"error": "目录不存在"}, 400)
                return
            opener = "open" if os.path.exists("/usr/bin/open") else "xdg-open"
            try:
                subprocess.Popen([opener, p])
            except FileNotFoundError:
                self._send_json({"error": "无法打开文件管理器(缺少 open/xdg-open)"}, 500)
                return
            self._send_json({"ok": True})

        elif parsed.path == "/api/shutdown":
            with jobs_lock:
                procs = [j.get("proc") for j in jobs.values() if j.get("proc")]
            # 1) 先停掉所有正在运行的下载子进程(等同 stop.sh 杀服务前的清理)
            for proc in procs:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass
            # 2) 删除 pid 文件(与 stop.sh 一致)
            try:
                os.remove(os.path.join(BASE_DIR, ".server.pid"))
            except OSError:
                pass
            self._send_json({"ok": True})
            # 3) 响应发出后结束服务进程本身(等同 pkill server.py)
            threading.Timer(0.4, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()

        else:
            self.send_error(404)


def detect_versions():
    info = {"ytdlp": "未安装", "ffmpeg": "未安装"}
    try:
        r = subprocess.run(["yt-dlp", "--version"], capture_output=True, text=True, timeout=10, env=ENV)
        if r.returncode == 0:
            info["ytdlp"] = r.stdout.strip()
    except Exception:
        pass
    try:
        r = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, timeout=10, env=ENV)
        m = re.search(r"version\s+([\d.]+)", r.stdout or "")
        if m:
            info["ffmpeg"] = m.group(1)
    except Exception:
        pass
    return info


VERSIONS = {}


def main():
    global VERSIONS
    VERSIONS = detect_versions()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"yt-dlp 下载助手已启动: http://127.0.0.1:{PORT}")
    print(f"yt-dlp {VERSIONS['ytdlp']} | ffmpeg {VERSIONS['ffmpeg']}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
