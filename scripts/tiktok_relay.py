#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TikTok LIVE  ->  RTMP restream  (crop المتحدث الرئيسي + 4K60 + لوجو)  على GitHub Actions
===========================================================================================
"""
import argparse
import collections
import fcntl
import math
import os
import shlex
import signal
import subprocess
import sys
import threading
import time

import streamlink

# ───────────────────────────── ثوابت ─────────────────────────────
FPS = 60
AUDIO_RATE = 44100
SAMPLES_PER_TICK = AUDIO_RATE // FPS            # 735 عينة لكل فريم فيديو (44100/60 صحيح بالظبط)
AUDIO_TICK_BYTES = SAMPLES_PER_TICK * 2 * 2     # s16le ستيريو = 4 بايت/عينة → 2940
SILENCE = bytes(AUDIO_TICK_BYTES)
F_SETPIPE_SZ = 1031
WORKDIR = os.environ.get("RELAY_WORKDIR", "/tmp/relay")
SESSION_TTL_SEC = 600

FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE", "ffprobe")

PROFILES = {
    #            عرض   ارتفاع  bitrate(kbps)  level
    "4k60":    {"w": 3840, "h": 2160, "vb": 36000, "level": "5.2"},
    "1440p60": {"w": 2560, "h": 1440, "vb": 18000, "level": "5.1"},
    "1080p60": {"w": 1920, "h": 1080, "vb": 9000,  "level": "4.2"},
    "720p60":  {"w": 1280, "h": 720,  "vb": 5000,  "level": "4.2"},
}

QUALITY_PRIORITY = (
    "h265_uhd_60",
    "h265_origin",
    "h264_uhd",
    "h265_hd_60",
    "h265_hd",
    "h264_hd",
    "1080p60",
    "1080p",
    "720p60",
    "720p",
    "uhd",
    "hd",
    "h265_sd",
    "h264_sd",
    "sd",
    "origin",
    "best",
)

# قص دقيق لمربع المتحدث الرئيسي بنسبة 16:9 بدون أي شريط أسود سفلي أو جيست:
# - المصدر العرضي (1920x1080 أو 1280x720): يقص من y=0 حتى 52.6% من الارتفاع ويضبط العرض تلقائياً لنسبة 16:9 في المنتصف
# - المصدر الطولي (1080x1920 أو 720x1280): يقص مربع المتحدث العلوي (y=14.8%..44.3%) بنسبة 16:9
DEFAULT_CROP = {
    "x": "if(gt(ih,iw),trunc((iw-ih*0.295*16/9)/2/2)*2,trunc((iw-ih*0.526*16/9)/2/2)*2)",
    "y": "if(gt(ih,iw),trunc(ih*0.148/2)*2,0)",
    "w": "if(gt(ih,iw),trunc(ih*0.295*16/9/2)*2,trunc(ih*0.526*16/9/2)*2)",
    "h": "if(gt(ih,iw),trunc(ih*0.295/2)*2,trunc(ih*0.526/2)*2)",
}

REDACT = []
_log_lock = threading.Lock()


def log(tag, msg):
    line = f"[{time.strftime('%H:%M:%S')}] [{tag}] {msg}"
    for r in REDACT:
        if r:
            line = line.replace(r, "***")
    with _log_lock:
        print(line, flush=True)


def env(name, default=""):
    v = os.environ.get(name)
    return v.strip() if v and v.strip() else default


# ───────────────────────────── أدوات عامة ─────────────────────────────
def bigger_pipe(fd, size=1 << 20):
    try:
        fcntl.fcntl(fd, F_SETPIPE_SZ, size)
    except OSError:
        pass


def write_all(fd, data):
    mv = memoryview(data)
    while len(mv):
        n = os.write(fd, mv)
        mv = mv[n:]


def close_fd(fd):
    try:
        os.close(fd)
    except OSError:
        pass


def kill_proc(p, sig=signal.SIGKILL):
    if p is None:
        return
    try:
        os.killpg(p.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        p.wait(timeout=5)
    except Exception:
        pass


def terminate_proc(p):
    if p is None or p.poll() is not None:
        return
    try:
        os.killpg(p.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        p.wait(timeout=4)
    except Exception:
        kill_proc(p)


def pump_lines(stream, tag, max_per_sec=15):
    def run():
        window, count = int(time.time()), 0
        try:
            for raw in iter(stream.readline, b""):
                now = int(time.time())
                if now != window:
                    window, count = now, 0
                count += 1
                if count > max_per_sec:
                    continue
                line = raw.decode("utf-8", "replace").rstrip()
                if line:
                    log(tag, line)
        except Exception:
            pass
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def set_output(key, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")


def _esc_ff(expr):
    return expr.replace("\\,", ",").replace(",", "\\,")


def eval_expr(expr, iw, ih):
    clean = expr.replace("\\,", ",")
    ns = {
        "iw": iw, "ih": ih, "in_w": iw, "in_h": ih,
        "trunc": math.trunc, "floor": math.floor, "ceil": math.ceil, "round": round,
        "min": min, "max": max, "abs": abs,
        "gt": lambda a, b: 1 if a > b else 0,
        "gte": lambda a, b: 1 if a >= b else 0,
        "lt": lambda a, b: 1 if a < b else 0,
        "lte": lambda a, b: 1 if a <= b else 0,
        "if": lambda cond, a, b=0: a if cond else b,
    }
    try:
        return int(eval(clean, {"__builtins__": {}}, ns))
    except Exception:
        return None


# ───────────────────────────── محوّل ByteDance FLV HEVC -> Enhanced FLV ─────────────────────────────
class FlvHevcAdapter:
    """يحول ترويسة الفيديو HEVC (codec_id=12) في تيك توك إلى Enhanced FLV (hvc1) ليقرأها FFmpeg بأعلى جودة."""

    def __init__(self):
        self.buf = bytearray()
        self.header_done = False
        self.passthrough = False

    def feed(self, chunk: bytes) -> bytes:
        if self.passthrough:
            return chunk
        self.buf.extend(chunk)
        out = bytearray()

        if not self.header_done:
            if len(self.buf) < 9:
                return b""
            if self.buf[:3] != b"FLV":
                self.passthrough = True
                res = bytes(self.buf)
                self.buf.clear()
                return res
            hdr_len = int.from_bytes(self.buf[5:9], "big")
            if len(self.buf) < hdr_len + 4:
                return b""
            out.extend(self.buf[:hdr_len + 4])
            del self.buf[:hdr_len + 4]
            self.header_done = True

        pos = 0
        total = len(self.buf)
        while pos + 11 <= total:
            tag_type = self.buf[pos]
            data_size = int.from_bytes(self.buf[pos + 1:pos + 4], "big")
            tag_end = pos + 11 + data_size + 4
            if tag_end > total:
                break

            if tag_type == 9 and data_size >= 5:
                b0 = self.buf[pos + 11]
                codec_id = b0 & 0x0F
                if codec_id == 12:
                    frame_type = (b0 >> 4) & 0x07
                    pkt_type = self.buf[pos + 12]
                    ex_b0 = 0x80 | (frame_type << 4) | (pkt_type & 0x0F)
                    payload_rest = self.buf[pos + 16:pos + 11 + data_size]
                    if pkt_type == 1:
                        cts = self.buf[pos + 13:pos + 16]
                        new_payload = bytes([ex_b0]) + b"hvc1" + bytes(cts) + bytes(payload_rest)
                    else:
                        new_payload = bytes([ex_b0]) + b"hvc1" + bytes(payload_rest)
                    new_size = len(new_payload)
                    out.append(9)
                    out.extend(new_size.to_bytes(3, "big"))
                    out.extend(self.buf[pos + 4:pos + 11])
                    out.extend(new_payload)
                    out.extend((11 + new_size).to_bytes(4, "big"))
                    pos = tag_end
                    continue

            out.extend(self.buf[pos:tag_end])
            pos = tag_end

        if pos > 0:
            del self.buf[:pos]
        return bytes(out)


def pipe_streamlink_to_ffmpeg(sl_fd, ff_stdin, stop_evt, closed_evt):
    adapter = FlvHevcAdapter()
    try:
        while not closed_evt.is_set() and not stop_evt.is_set():
            chunk = sl_fd.read(65536)
            if not chunk:
                break
            adapted = adapter.feed(chunk)
            if adapted:
                ff_stdin.write(adapted)
                ff_stdin.flush()
    except Exception:
        pass
    finally:
        try:
            ff_stdin.close()
        except Exception:
            pass


# ───────────────────────────── Streamlink Session ─────────────────────────────
def make_sl_session(extra_args=""):
    session = streamlink.Streamlink()
    try:
        session.set_option("stream-timeout", 15)
        session.set_option("http-timeout", 10)
        session.set_option(
            "http-headers",
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
                "Referer": "https://www.tiktok.com/",
            },
        )
        if extra_args:
            tokens = shlex.split(extra_args)
            i = 0
            while i < len(tokens):
                tok = tokens[i]
                if tok == "--http-proxy" and i + 1 < len(tokens):
                    session.set_option("http-proxy", tokens[i + 1])
                    i += 2
                elif tok.startswith("--http-proxy="):
                    session.set_option("http-proxy", tok.split("=", 1)[1])
                    i += 1
                elif tok == "--http-cookie" and i + 1 < len(tokens):
                    k, _, v = tokens[i + 1].partition("=")
                    if k:
                        session.http.cookies.set(k, v)
                    i += 2
                elif tok.startswith("--http-cookie="):
                    k, _, v = tok.split("=", 1)[1].partition("=")
                    if k:
                        session.http.cookies.set(k, v)
                    i += 1
                else:
                    i += 1
    except Exception as exc:
        log("streamlink", f"تحذير إعدادات الجلسة: {exc}")
    return session


def select_tiktok_stream(streams, bad_qualities, preferred=""):
    if not streams:
        return None, None
    candidates = []
    if preferred and preferred not in ("auto", "best"):
        candidates.append(preferred)
    for q in QUALITY_PRIORITY:
        if q not in candidates:
            candidates.append(q)
    for q in streams.keys():
        if q not in candidates and q not in ("worst", "h264_ao"):
            candidates.append(q)

    for q in candidates:
        if q in streams and q not in bad_qualities:
            return q, streams[q]
    for q in candidates:
        if q in streams:
            return q, streams[q]
    return None, None


# ───────────────────────────── الإعدادات ─────────────────────────────
def parse_args():
    ap = argparse.ArgumentParser(description="TikTok LIVE -> RTMP relay (crop + 4K60 + logo)")
    ap.add_argument("--mode", default=env("MODE", "stream"), choices=["stream", "preview", "benchmark"])
    ap.add_argument("--tiktok-username", default=env("TIKTOK_USERNAME"))
    ap.add_argument("--tiktok-url", default=env("TIKTOK_URL"))
    ap.add_argument("--rtmp-url", default=env("RTMP_URL", "rtmp://a.rtmp.youtube.com/live2"))
    ap.add_argument("--stream-key", default=env("STREAM_KEY"))
    ap.add_argument("--profile", default=env("PROFILE", "4k60"), choices=list(PROFILES))
    ap.add_argument("--quality", default=env("QUALITY", "auto"))
    ap.add_argument("--bitrate-k", type=int, default=int(env("VIDEO_BITRATE_K", "0") or 0))
    ap.add_argument("--crop", default=env("CROP"))
    ap.add_argument("--logo", default=env("LOGO_PATH", "assets/logo.png"))
    ap.add_argument("--logo-pct", type=float, default=float(env("LOGO_WIDTH_PCT", "12")))
    ap.add_argument("--logo-margin-pct", type=float, default=float(env("LOGO_MARGIN_PCT", "1.5")))
    ap.add_argument("--intermediate", default=env("INTERMEDIATE", "960x540"))
    ap.add_argument("--preset", default=env("X264_PRESET", "ultrafast"))
    ap.add_argument("--tune", default=env("X264_TUNE", "zerolatency"))
    ap.add_argument("--scale-flags", default=env("SCALE_FLAGS", "bilinear"))
    ap.add_argument("--av-offset-ms", type=int, default=int(env("AV_OFFSET_MS", "0") or 0),
                    help="إزاحة الصوت بالمللي ثانية (+ لتأخير الصوت، - لتقديم الصوت)")
    ap.add_argument("--max-runtime-min", type=float, default=float(env("MAX_RUNTIME_MIN", "345")))
    ap.add_argument("--prebuffer-sec", type=float, default=float(env("PREBUFFER_SEC", "1.0")))
    ap.add_argument("--max-buffer-sec", type=float, default=float(env("MAX_BUFFER_SEC", "2.5")))
    ap.add_argument("--stall-timeout", type=float, default=float(env("STALL_TIMEOUT", "10")))
    ap.add_argument("--start-timeout", type=float, default=float(env("START_TIMEOUT", "45")))
    ap.add_argument("--write-stall", type=float, default=float(env("WRITE_STALL_SEC", "20")))
    ap.add_argument("--offline-exit-min", type=float, default=float(env("OFFLINE_EXIT_MIN", "0")))
    ap.add_argument("--no-wait-source", action="store_true", default=env("WAIT_FOR_SOURCE", "1") == "0")
    ap.add_argument("--no-ytdlp-fallback", action="store_true", default=env("YTDLP_FALLBACK", "1") == "0")
    ap.add_argument("--streamlink-args", default=env("STREAMLINK_EXTRA_ARGS"))
    ap.add_argument("--test-source", default=env("TEST_SOURCE"))
    ap.add_argument("--bench-sec", type=int, default=int(env("BENCH_SEC", "45")))
    a = ap.parse_args()

    a.P = dict(PROFILES[a.profile])
    if a.bitrate_k > 0:
        a.P["vb"] = a.bitrate_k
    try:
        a.iw, a.ih = [int(v) for v in a.intermediate.lower().split("x")]
        assert a.iw % 2 == 0 and a.ih % 2 == 0
    except Exception:
        sys.exit("INTERMEDIATE لازم يكون بالشكل 960x540 (أرقام زوجية)")
    a.vsize = a.iw * a.ih * 3 // 2

    crop = dict(DEFAULT_CROP)
    for k in "xywh":
        v = env(f"CROP_{k.upper()}")
        if v:
            crop[k] = v
    if a.crop:
        parts = a.crop.split(":")
        if len(parts) != 4:
            sys.exit("CROP لازم يكون x:y:w:h (4 قيم بينهم :)")
        crop = {"x": parts[0].strip(), "y": parts[1].strip(), "w": parts[2].strip(), "h": parts[3].strip()}
    a.crop_d = crop

    if not a.tiktok_url and a.tiktok_username:
        u = a.tiktok_username.strip().split("?")[0].rstrip("/")
        if u.lower().endswith("/live"):
            u = u[:-5]
        u = u.split("@")[-1].split("/")[-1]
        a.tiktok_url = f"https://www.tiktok.com/@{u}/live"

    key = a.stream_key
    url = a.rtmp_url
    a.dest = url if (not key or url.endswith(key)) else url.rstrip("/") + "/" + key
    REDACT.extend([key, a.dest] if key else [])
    return a


# ───────────────────────────── Stage B: الـ Pusher ─────────────────────────────
def prepare_logo(cfg):
    if not cfg.logo:
        return None
    if not os.path.isfile(cfg.logo):
        log("logo", f"الملف {cfg.logo} مش موجود — هكمل بدون لوجو")
        return None
    os.makedirs(WORKDIR, exist_ok=True)
    out = os.path.join(WORKDIR, "logo_scaled.png")
    lw = int(round(cfg.P["w"] * cfg.logo_pct / 100.0 / 2.0)) * 2
    r = subprocess.run([FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", cfg.logo,
                        "-vf", f"scale={lw}:-2:flags=lanczos,format=rgba",
                        "-frames:v", "1", "-update", "1", out],
                       capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"فشل تجهيز اللوجو: {r.stderr[-400:]}")
    log("logo", f"اللوجو جاهز: عرض {lw}px")
    return out


def build_pusher_cmd(cfg, vin, ain, out_args, logo_png):
    P = cfg.P
    W, H, vb = P["w"], P["h"], P["vb"]
    min_vb = int(vb * 0.92)
    max_vb = int(vb * 1.12)
    margin = int(round(W * cfg.logo_margin_pct / 100.0))
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "warning", "-nostdin",
           "-nostats", "-progress", "pipe:1", "-stats_period", "2"]
    cmd += ["-thread_queue_size", "512"] + vin
    cmd += ["-thread_queue_size", "512"] + ain
    if logo_png:
        cmd += ["-loop", "1", "-framerate", str(FPS), "-i", logo_png]
        fg = (f"[0:v]scale={W}:{H}:flags={cfg.scale_flags},setsar=1[bg];"
              f"[2:v]format=yuva420p[lg];"
              f"[bg][lg]overlay=x=main_w-overlay_w-{margin}:y={margin}:"
              f"format=yuv420:eof_action=repeat,fps={FPS}[v]")
    else:
        fg = f"[0:v]scale={W}:{H}:flags={cfg.scale_flags},setsar=1,fps={FPS}[v]"
    cmd += ["-filter_complex", fg, "-map", "[v]", "-map", "1:a"]
    # نعتمد على preset=ultrafast و tune=zerolatency الأصليين بدون إبطاء subme للحفاظ على سرعة > 1.2x عند 4K60
    cmd += ["-c:v", "libx264", "-preset", cfg.preset, "-tune", cfg.tune,
            "-threads", "0",
            "-level:v", P["level"], "-pix_fmt", "yuv420p",
            "-r", str(FPS), "-g", "120", "-keyint_min", "120", "-sc_threshold", "0", "-bf", "0",
            "-b:v", f"{vb}k", "-minrate", f"{min_vb}k", "-maxrate", f"{max_vb}k", "-bufsize", f"{vb * 2}k"]
    cmd += ["-c:a", "aac", "-b:a", "160k", "-ar", str(AUDIO_RATE), "-ac", "2"]
    cmd += ["-max_muxing_queue_size", "4096"] + out_args
    return cmd


def parse_progress_line(line, store):
    line = line.strip()
    if line.startswith("speed="):
        v = line[6:].strip().rstrip("x").strip()
        try:
            store["speed"] = float(v)
        except ValueError:
            pass
    elif line.startswith("fps="):
        try:
            store["fps"] = float(line[4:])
        except ValueError:
            pass
    elif line.startswith("bitrate="):
        store["bitrate"] = line[8:].strip()


class Pusher(threading.Thread):
    def __init__(self, cfg, logo_png, stop):
        super().__init__(name="pusher", daemon=True)
        self.cfg, self.logo, self.stop_evt = cfg, logo_png, stop
        self.wlock = threading.Lock()
        self.vfd = self.afd = None
        self.write_started = None
        self.restarts = 0
        self.prog = {}

    def write_tick(self, frame, audio):
        with self.wlock:
            if self.vfd is None:
                return False
            self.write_started = time.monotonic()
            try:
                write_all(self.afd, audio)
                write_all(self.vfd, frame)
                return True
            except OSError:
                return False
            finally:
                self.write_started = None

    def run(self):
        fails = 0
        while not self.stop_evt.is_set():
            t0 = time.monotonic()
            try:
                self._once()
            except Exception as e:
                log("push", f"خطأ: {e!r}")
            up = time.monotonic() - t0
            if self.stop_evt.is_set():
                break
            self.restarts += 1
            fails = fails + 1 if up < 30 else 0
            wait = min(1 + 2 * fails, 15)
            log("push", f"الـ pusher وقف بعد {up:.0f}s — إعادة اتصال بالوجهة بعد {wait}s (مرة رقم {self.restarts})")
            if self.stop_evt.wait(wait):
                break

    def _once(self):
        cfg = self.cfg
        vr, vw = os.pipe()
        ar, aw = os.pipe()
        bigger_pipe(vw, 4 << 20)
        bigger_pipe(aw, 1 << 20)
        vin = ["-probesize", "32", "-analyzeduration", "0",
               "-f", "rawvideo", "-pix_fmt", "yuv420p", "-video_size", f"{cfg.iw}x{cfg.ih}",
               "-framerate", str(FPS), "-i", f"pipe:{vr}"]
        ain = ["-probesize", "32", "-analyzeduration", "0",
               "-f", "s16le", "-ar", str(AUDIO_RATE), "-ac", "2", "-i", f"pipe:{ar}"]
        out = ["-flvflags", "no_duration_filesize", "-f", "flv", cfg.dest]
        cmd = build_pusher_cmd(cfg, vin, ain, out, self.logo)
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, pass_fds=(vr, ar), start_new_session=True)
        except Exception:
            for fd in (vr, vw, ar, aw):
                close_fd(fd)
            raise
        close_fd(vr)
        close_fd(ar)
        with self.wlock:
            self.vfd, self.afd = vw, aw
        log("push", f"بدأ الإرسال → {cfg.P['w']}x{cfg.P['h']}@{FPS} {cfg.P['vb']}kbps ({cfg.preset}/{cfg.tune})")
        pump_lines(proc.stderr, "ffmpeg-push")

        def read_prog():
            for raw in iter(proc.stdout.readline, b""):
                parse_progress_line(raw.decode("utf-8", "replace"), self.prog)
        threading.Thread(target=read_prog, daemon=True).start()

        while proc.poll() is None:
            if self.stop_evt.is_set():
                terminate_proc(proc)
                break
            ws = self.write_started
            if ws is not None and time.monotonic() - ws > cfg.write_stall:
                log("push", f"الكتابة متعلقة أكتر من {cfg.write_stall:.0f}s (الوجهة مش بتستقبل) → إعادة تشغيل")
                kill_proc(proc)
                break
            self.stop_evt.wait(0.5)
        rc = proc.poll()
        kill_proc(proc)
        with self.wlock:
            close_fd(vw)
            close_fd(aw)
            self.vfd = self.afd = None
        self.prog.clear()
        log("push", f"ffmpeg خرج بكود {rc}")


# ───────────────────────────── الـ Buffer (تزامن 1:1 محكم بين الصوت والصورة) ─────────────────────────────
class Hub:
    def __init__(self, cfg):
        self.lock = threading.Lock()
        self.v_ticks = collections.deque()
        self.a_ticks = collections.deque()
        ysz = cfg.iw * cfg.ih
        self.black = bytes([16]) * ysz + bytes([128]) * (ysz // 2)
        self.last = self.black
        self.started = False
        self.prebuf = max(1, int(cfg.prebuffer_sec * FPS))
        self.max_frames = max(self.prebuf + 30, int(cfg.max_buffer_sec * FPS))
        self.offset_ticks = int(round(cfg.av_offset_ms * FPS / 1000.0))
        self.ready = threading.Event()
        self.frames_in = 0
        self.last_in = 0.0
        self.underruns = 0
        self.dropped = 0

    def reset_for_new_session(self):
        with self.lock:
            self.v_ticks.clear()
            self.a_ticks.clear()
            self.started = False

    def _trim_overflow_locked(self):
        while len(self.v_ticks) > self.max_frames and len(self.a_ticks) > self.max_frames:
            self.v_ticks.popleft()
            self.a_ticks.popleft()
            self.dropped += 1
        while len(self.v_ticks) > self.max_frames * 2:
            self.v_ticks.popleft()
            self.dropped += 1
        while len(self.a_ticks) > self.max_frames * 2:
            self.a_ticks.popleft()

    def push_video(self, fr):
        with self.lock:
            self.v_ticks.append(fr)
            self.frames_in += 1
            self.last_in = time.monotonic()
            self._trim_overflow_locked()
            if len(self.v_ticks) >= self.prebuf and len(self.a_ticks) >= self.prebuf:
                self.ready.set()

    def push_audio_tick(self, tick_bytes):
        with self.lock:
            self.a_ticks.append(tick_bytes)
            self._trim_overflow_locked()
            if len(self.v_ticks) >= self.prebuf and len(self.a_ticks) >= self.prebuf:
                self.ready.set()

    def pop_tick(self):
        with self.lock:
            if not self.started:
                need = self.prebuf + abs(self.offset_ticks)
                if len(self.v_ticks) >= need and len(self.a_ticks) >= need:
                    if self.offset_ticks > 0:
                        for _ in range(self.offset_ticks):
                            self.v_ticks.popleft()
                    elif self.offset_ticks < 0:
                        for _ in range(-self.offset_ticks):
                            self.a_ticks.popleft()
                    common = min(len(self.v_ticks), len(self.a_ticks))
                    while len(self.v_ticks) > common:
                        self.v_ticks.popleft()
                    while len(self.a_ticks) > common:
                        self.a_ticks.popleft()
                    self.started = True
                else:
                    return self.last, SILENCE, True

            if self.v_ticks and self.a_ticks:
                self.last = self.v_ticks.popleft()
                audio = self.a_ticks.popleft()
                return self.last, audio, False

            self.underruns += 1
            return self.last, SILENCE, True

    def level(self):
        with self.lock:
            return min(len(self.v_ticks), len(self.a_ticks)), not self.started


def read_video(fd, size, hub):
    with os.fdopen(fd, "rb", buffering=0) as f:
        while True:
            buf = bytearray(size)
            mv = memoryview(buf)
            pos = 0
            while pos < size:
                n = f.readinto(mv[pos:])
                if not n:
                    return
                pos += n
            hub.push_video(bytes(buf))


def read_audio(fd, hub):
    stash = bytearray()
    with os.fdopen(fd, "rb", buffering=0) as f:
        while True:
            data = f.read(65536)
            if not data:
                return
            stash.extend(data)
            pos = 0
            limit = len(stash) - AUDIO_TICK_BYTES
            while pos <= limit:
                hub.push_audio_tick(bytes(stash[pos:pos + AUDIO_TICK_BYTES]))
                pos += AUDIO_TICK_BYTES
            if pos > 0:
                del stash[:pos]


# ───────────────────────────── Stage A: مصدر TikTok ─────────────────────────────
def resolve_ytdlp_cmd(cfg):
    return [
        sys.executable, "-m", "yt_dlp",
        "--no-warnings", "--no-part",
        "--add-header", "Referer:https://www.tiktok.com/",
        "--user-agent", (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "-f", "b/best",
        "-o", "-",
        cfg.tiktok_url,
    ]


def source_filtergraph(cfg, a_idx):
    c = cfg.crop_d
    # توحيد نقطة البداية PTS-STARTPTS بين الصوت والصورة لمنع أي تأخير في التزامن
    v = (f"[0:v:0]crop=w={_esc_ff(c['w'])}:h={_esc_ff(c['h'])}:x={_esc_ff(c['x'])}:y={_esc_ff(c['y'])},"
         f"scale={cfg.iw}:{cfg.ih}:flags=lanczos,unsharp=3:3:0.35:3:3:0.0,setsar=1,"
         f"fps={FPS},setpts=PTS-STARTPTS,format=yuv420p[v]")
    a = (f"[{a_idx}:a:0]asetpts=PTS-STARTPTS,aresample={AUDIO_RATE}:async=1:first_pts=0,"
         f"aformat=sample_fmts=s16:channel_layouts=stereo[a]")
    return v + ";" + a


class SourceFeeder(threading.Thread):
    def __init__(self, cfg, hub, stop):
        super().__init__(name="source", daemon=True)
        self.cfg, self.hub, self.stop_evt = cfg, hub, stop
        self.state = "starting"
        self.attempts = 0
        self.bad_qualities = set()
        self._fast_retry = False
        self.sl_session = make_sl_session(cfg.streamlink_args)
        self.sl_created_at = time.monotonic()

    def _get_session(self):
        if time.monotonic() - self.sl_created_at >= SESSION_TTL_SEC:
            try:
                self.sl_session.http.close()
            except Exception:
                pass
            self.sl_session = make_sl_session(self.cfg.streamlink_args)
            self.sl_created_at = time.monotonic()
        return self.sl_session

    def pick_mode(self, fails):
        if self.cfg.test_source:
            return "test"
        if not self.cfg.no_ytdlp_fallback and fails >= 4 and (fails // 4) % 2 == 1:
            return "ytdlp"
        return "streamlink"

    def run(self):
        fails = 0
        while not self.stop_evt.is_set():
            mode = self.pick_mode(fails)
            self.attempts += 1
            self.state = f"connecting({mode})"
            self._fast_retry = False
            t0 = time.monotonic()
            got = 0
            try:
                got = self.run_once(mode)
            except Exception as e:
                log("source", f"خطأ: {e!r}")
            lived = time.monotonic() - t0
            self.state = "reconnecting"
            if self._fast_retry:
                delay = 0.3
            else:
                fails = 0 if (got > 0 and lived > 20) else fails + 1
                delay = 1.0 if fails == 0 else min(1.0 + fails, 8.0)
            log("source", f"المصدر وقف ({mode}) بعد {lived:.0f}s وفريمات={got} → إعادة اتصال بعد {delay:.1f}s")
            if self.stop_evt.wait(delay):
                break

    def run_once(self, mode):
        cfg, hub = self.cfg, self.hub
        hub.reset_for_new_session()
        vr, vw = os.pipe()
        ar, aw = os.pipe()
        bigger_pipe(vr, 4 << 20)
        bigger_pipe(ar, 1 << 20)
        pull_proc = ff = None
        sl_fd = None
        chosen_q = None
        unsupported_codec = threading.Event()
        session_closed = threading.Event()

        try:
            pre = []
            stdin = subprocess.DEVNULL
            if mode == "test":
                pre = ["-re", "-stream_loop", "-1", "-i", cfg.test_source]
            elif mode == "streamlink":
                sess = self._get_session()
                streams = sess.streams(cfg.tiktok_url)
                if not streams:
                    log("source", "البث غير متاح حالياً على TikTok (offline أو جاري الانتظار)")
                    close_fd(vr)
                    close_fd(ar)
                    return 0
                log("source", f"الجودات المتاحة: {', '.join(sorted(streams.keys()))}")
                chosen_q, stream_obj = select_tiktok_stream(streams, self.bad_qualities, cfg.quality)
                if stream_obj is None:
                    log("source", "لم يتم العثور على جودة مناسبة")
                    close_fd(vr)
                    close_fd(ar)
                    return 0
                log("source", f"فتح جودة: {chosen_q}")
                sl_fd = stream_obj.open()
                pre = ["-i", "pipe:0"]
                stdin = subprocess.PIPE
            else:  # ytdlp
                yt_cmd = resolve_ytdlp_cmd(cfg)
                pull_proc = subprocess.Popen(yt_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                             start_new_session=True)
                pump_lines(pull_proc.stderr, "yt-dlp")
                pre = ["-i", "pipe:0"]
                stdin = pull_proc.stdout

            cmd = [FFMPEG, "-hide_banner", "-loglevel", "warning", "-nostdin",
                   "-fflags", "+genpts+discardcorrupt",
                   "-analyzeduration", "5000000", "-probesize", "5000000"] + pre
            cmd += ["-filter_complex", source_filtergraph(cfg, 0),
                    "-map", "[v]", "-fps_mode", "cfr", "-c:v", "rawvideo", "-pix_fmt", "yuv420p",
                    "-flush_packets", "1", "-f", "rawvideo", f"pipe:{vw}",
                    "-map", "[a]", "-c:a", "pcm_s16le", "-ar", str(AUDIO_RATE), "-ac", "2",
                    "-flush_packets", "1", "-f", "s16le", f"pipe:{aw}"]
            ff = subprocess.Popen(cmd, stdin=stdin, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                  pass_fds=(vw, aw), start_new_session=True)
        except Exception:
            if sl_fd is not None:
                try:
                    sl_fd.close()
                except Exception:
                    pass
            kill_proc(pull_proc)
            close_fd(vr)
            close_fd(ar)
            raise
        finally:
            close_fd(vw)
            close_fd(aw)
            if pull_proc is not None and pull_proc.stdout is not None:
                pull_proc.stdout.close()

        if sl_fd is not None and ff.stdin is not None:
            threading.Thread(
                target=pipe_streamlink_to_ffmpeg,
                args=(sl_fd, ff.stdin, self.stop_evt, session_closed),
                daemon=True,
            ).start()

        def pump_ff_err():
            window, count = int(time.time()), 0
            try:
                for raw in iter(ff.stderr.readline, b""):
                    line = raw.decode("utf-8", "replace").rstrip()
                    if "Video codec (c) is not implemented" in line:
                        unsupported_codec.set()
                    now = int(time.time())
                    if now != window:
                        window, count = now, 0
                    count += 1
                    if count <= 15 and line:
                        log("src-ffmpeg", line)
            except Exception:
                pass
        threading.Thread(target=pump_ff_err, daemon=True).start()

        tv = threading.Thread(target=read_video, args=(vr, cfg.vsize, hub), daemon=True)
        ta = threading.Thread(target=read_audio, args=(ar, hub), daemon=True)
        tv.start()
        ta.start()

        frames0 = hub.frames_in
        t0 = time.monotonic()
        reason = "stop"
        while not self.stop_evt.is_set():
            if ff.poll() is not None:
                reason = f"ffmpeg خرج (rc={ff.returncode})"
                break
            n = hub.frames_in - frames0
            now = time.monotonic()
            if n == 0 and now - t0 > cfg.start_timeout:
                reason = f"مفيش فريمات بعد {cfg.start_timeout:.0f}s"
                break
            if n > 0:
                if self.state != "live":
                    self.state = "live"
                    log("source", f"المصدر شغال ✔ ({chosen_q or mode} — فريمات داخلة)")
                if now - hub.last_in > cfg.stall_timeout:
                    reason = f"المصدر هنج {cfg.stall_timeout:.0f}s"
                    break
            self.stop_evt.wait(0.5)

        session_closed.set()
        if unsupported_codec.is_set() and chosen_q:
            self.bad_qualities.add(chosen_q)
            self._fast_retry = True
            log("source", f"⚠ الجودة {chosen_q} غير مدعومة — التبديل فوراً للجودة التالية")

        if sl_fd is not None:
            try:
                sl_fd.close()
            except Exception:
                pass
        kill_proc(ff)
        kill_proc(pull_proc)
        tv.join(5)
        ta.join(5)
        log("source", f"انتهت الجلسة: {reason}")
        return hub.frames_in - frames0


# ───────────────────────────── أوضاع التشغيل ─────────────────────────────
def run_stream(cfg):
    if not cfg.dest:
        sys.exit("لازم STREAM_KEY (مفتاح بث يوتيوب) — من الـ Inputs أو الـ Secrets")
    if not cfg.tiktok_url and not cfg.test_source:
        sys.exit("لازم TIKTOK_USERNAME (يوزر نيم تيك توك)")
    logo = prepare_logo(cfg)
    stop = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stop.set())

    hub = Hub(cfg)
    src = SourceFeeder(cfg, hub, stop)
    push = Pusher(cfg, logo, stop)
    t_start = time.monotonic()
    deadline = t_start + cfg.max_runtime_min * 60
    log("main", f"بدء — profile={cfg.profile} crop={cfg.crop_d} intermediate={cfg.iw}x{cfg.ih}")
    src.start()

    if not cfg.no_wait_source:
        log("main", "مستني تزامن أول فريمات الصوت والصورة من TikTok قبل ما أفتح الوجهة...")
        while not stop.is_set() and not hub.ready.is_set() and time.monotonic() < deadline:
            stop.wait(0.2)
    push.start()

    skipped = 0

    def stats():
        while not stop.wait(30):
            lvl, frozen = hub.level()
            sp = push.prog.get("speed")
            log("stat", f"src={src.state} buf={lvl}f frozen={frozen} underruns={hub.underruns} "
                        f"dropped={hub.dropped} enc_speed={sp} enc_fps={push.prog.get('fps')} "
                        f"bitrate={push.prog.get('bitrate')} push_restarts={push.restarts} "
                        f"src_attempts={src.attempts} skipped_ticks={skipped}")
            if sp is not None and sp < 0.95:
                log("stat", "⚠ المعالج مش لاحق (speed < 1.0) — قلّل الـ profile لـ 1440p60")
    threading.Thread(target=stats, daemon=True).start()

    tick = 1.0 / FPS
    next_t = time.monotonic()
    restart_needed = False
    while not stop.is_set():
        now = time.monotonic()
        if now >= deadline:
            log("main", "وصلنا للحد الأقصى للتشغيل (MAX_RUNTIME_MIN) — إنهاء منظم")
            restart_needed = True
            break
        if cfg.offline_exit_min > 0 and hub.frames_in > 0 and hub.last_in and \
                now - hub.last_in > cfg.offline_exit_min * 60:
            log("main", f"المصدر فصل أكتر من {cfg.offline_exit_min:.0f} دقيقة — إنهاء")
            break
        if next_t > now:
            time.sleep(next_t - now)
        frame, audio, _ = hub.pop_tick()
        push.write_tick(frame, audio)
        next_t += tick
        lag = time.monotonic() - next_t
        if lag > 0.25:
            n = int(lag / tick)
            skipped += n
            next_t += n * tick

    stop.set()
    set_output("restart_needed", "true" if restart_needed else "false")
    src.join(10)
    push.join(10)
    log("main", "تم الإيقاف")


def run_benchmark(cfg):
    logo = prepare_logo(cfg)
    P = cfg.P
    out = ["-t", str(cfg.bench_sec), "-f", "null", "-"]
    cmd = build_pusher_cmd(
        cfg,
        ["-f", "lavfi", "-i", f"testsrc2=size={cfg.iw}x{cfg.ih}:rate={FPS}"],
        ["-f", "lavfi", "-i", f"anullsrc=r={AUDIO_RATE}:cl=stereo"],
        out, logo)
    log("bench", f"اختبار {cfg.bench_sec}s على {P['w']}x{P['h']}@{FPS} {P['vb']}kbps — شغال بأقصى سرعة (من غير -re)")
    speeds = []
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, start_new_session=True)
    pump_lines(proc.stderr, "ffmpeg-bench")
    prog = {}
    for raw in iter(proc.stdout.readline, b""):
        parse_progress_line(raw.decode("utf-8", "replace"), prog)
        if raw.startswith(b"speed=") and prog.get("speed"):
            speeds.append(prog["speed"])
            log("bench", f"speed={prog['speed']:.2f}x fps={prog.get('fps')}")
    proc.wait()
    tail = speeds[len(speeds) // 3:] or speeds
    if not tail:
        sys.exit("البنشمارك فشل (مفيش أرقام speed)")
    tail.sort()
    med = tail[len(tail) // 2]
    log("bench", "─" * 50)
    log("bench", f"الـ speed المتوسط = {med:.2f}x   (أصغر قيمة {tail[0]:.2f}x)")
    if med >= 1.3:
        log("bench", "✔ ممتاز: فيه هامش كفاية لـ Stage A (decode/crop) والبث الحقيقي")
    elif med >= 1.0:
        log("bench", "⚠ حدّي: هيشتغل بس ممكن يتقطع لما المصدر يعمل reconnect — يفضل profile أقل")
    else:
        log("bench", "✘ مش هيلحق real-time: استخدم PROFILE=1440p60 أو 1080p60")
    ghs = os.environ.get("GITHUB_STEP_SUMMARY")
    if ghs:
        with open(ghs, "a", encoding="utf-8") as f:
            f.write(f"### Benchmark `{cfg.profile}`\n\nمتوسط speed: **{med:.2f}x** (min {tail[0]:.2f}x)\n")


def run_preview(cfg):
    if not cfg.tiktok_url and not cfg.test_source:
        sys.exit("لازم TIKTOK_USERNAME")
    out = "preview"
    os.makedirs(out, exist_ok=True)
    c = cfg.crop_d
    cx, cy, cw, ch = _esc_ff(c["x"]), _esc_ff(c["y"]), _esc_ff(c["w"]), _esc_ff(c["h"])
    fg = (f"[0:v:0]split=3[f][b][c];"
          f"[b]drawbox=x={cx}:y={cy}:w={cw}:h={ch}:color=red@0.95:t=5[bx];"
          f"[c]crop=w={cw}:h={ch}:x={cx}:y={cy}[cr]")
    outs = ["-map", "[f]", "-frames:v", "1", "-update", "1", f"{out}/1_source_full.png",
            "-map", "[bx]", "-frames:v", "1", "-update", "1", f"{out}/2_source_with_crop_box.png",
            "-map", "[cr]", "-frames:v", "1", "-update", "1", f"{out}/3_cropped_result.png"]
    base = [FFMPEG, "-y", "-hide_banner", "-loglevel", "warning", "-nostdin"]
    err = ""
    if cfg.test_source:
        cmd = base + ["-ss", "1", "-i", cfg.test_source, "-filter_complex", fg] + outs
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        err = r.stderr
    else:
        sess = make_sl_session(cfg.streamlink_args)
        streams = sess.streams(cfg.tiktok_url)
        if not streams:
            sys.exit("البث غير متاح حالياً على TikTok")
        log("preview", f"الجودات المتاحة: {', '.join(sorted(streams.keys()))}")
        bad = set()
        while True:
            chosen_q, stream_obj = select_tiktok_stream(streams, bad, cfg.quality)
            if stream_obj is None:
                break
            log("preview", f"تجربة جودة: {chosen_q}")
            sl_fd = stream_obj.open()
            cmd = base + ["-ss", "2", "-i", "pipe:0", "-filter_complex", fg] + outs
            ff = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  start_new_session=True)
            closed = threading.Event()
            threading.Thread(
                target=pipe_streamlink_to_ffmpeg,
                args=(sl_fd, ff.stdin, closed, closed),
                daemon=True,
            ).start()
            try:
                _, e = ff.communicate(timeout=60)
                err = e.decode("utf-8", "replace")
            except subprocess.TimeoutExpired:
                kill_proc(ff)
                err = "timeout"
            closed.set()
            try:
                sl_fd.close()
            except Exception:
                pass
            if os.path.isfile(f"{out}/1_source_full.png"):
                break
            bad.add(chosen_q)
            if len(bad) >= len(streams):
                break

    if not os.path.isfile(f"{out}/1_source_full.png"):
        sys.exit(f"معرفتش أسحب فريم من المصدر: {err[-500:]}")

    pr = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries",
                         "stream=width,height", "-of", "csv=s=x:p=0", f"{out}/1_source_full.png"],
                        capture_output=True, text=True)
    iw, ih = [int(v) for v in pr.stdout.strip().split("x")]
    x, y = eval_expr(c["x"], iw, ih), eval_expr(c["y"], iw, ih)
    w, h = eval_expr(c["w"], iw, ih), eval_expr(c["h"], iw, ih)
    log("preview", f"أبعاد فريم المصدر الحقيقية: {iw}x{ih}")
    log("preview", f"الـ crop الفعلي بالبكسل: x={x} y={y} w={w} h={h}  (النسبة {w / h:.4f} — 16:9 = 1.7778)"
        if None not in (x, y, w, h) else "الـ crop مكتوب بمعادلة معقدة — شوف الصور")
    logo = prepare_logo(cfg)
    W, H = cfg.P["w"], cfg.P["h"]
    margin = int(round(W * cfg.logo_margin_pct / 100.0))
    if logo:
        fg2 = (f"[0:v]scale={W}:{H}:flags={cfg.scale_flags},format=rgba[bg];[1:v]format=rgba[lg];"
               f"[bg][lg]overlay=x=main_w-overlay_w-{margin}:y={margin}")
        cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", f"{out}/3_cropped_result.png",
               "-i", logo, "-filter_complex", fg2, "-frames:v", "1", "-update", "1", "-q:v", "3",
               f"{out}/4_final_with_logo.jpg"]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            log("preview", f"فشل صورة اللوجو: {r.stderr[-300:]}")
    log("preview", f"الصور في ./{out}/  (هتتحمل كـ Artifact من الـ workflow)")


def main():
    cfg = parse_args()
    if cfg.tiktok_url and "tiktok.com" in cfg.tiktok_url and "/live" not in cfg.tiktok_url:
        log("main", "⚠ الرابط مفيهوش /live — الشكل الصح: https://www.tiktok.com/@username/live")
    {"stream": run_stream, "preview": run_preview, "benchmark": run_benchmark}[cfg.mode](cfg)


if __name__ == "__main__":
    main()
