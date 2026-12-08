#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TikTok LIVE -> RTMP restream (دمج كامل: قص كادر الكاميرا 16:9 + بث عرضي/جولة + 4K60 + لوجو + إغلاق تلقائي)
=============================================================================================================
- يدعم تلقائياً 3 أوضاع للمصدر بدون تعديل يدوي:
  1) بث طولي 9:16 مع شريط أسود علوي ومربعات جيست سفلية (مثل CapCut Scale 184% / Y -913): يقص كادر الكاميرا 16:9 من y=22%.
  2) بث طولي بدون شريط علوي (ih <= iw*1.5): يقص كادر الكاميرا 16:9 من y=4.4%.
  3) بث عرضي 16:9 (LIVE Studio فردي أو جولة بكادرين جنب بعض): يأخذ الكادر العرضي 16:9 كاملاً.
- معمارية Zero Audio Drop على 60fps ثابتة مع إخراج 4K60 (3840x2160) وجلب البث بدون كوكيز.
"""
import argparse
import collections
import fcntl
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time

import streamlink

# ───────────────────────────── ثوابت ─────────────────────────────
FPS = 60                                        # إيقاع المصدر والإخراج — ثابت 60fps دائماً
AUDIO_RATE = 44100
SPT = AUDIO_RATE // FPS                         # 735 عينة لكل فريم (44100/60 صحيح بالظبط)
BPS = 4                                         # s16le ستيريو = 4 بايت/عينة
AUDIO_TICK_BYTES = SPT * BPS                    # 2940
SILENCE = bytes(AUDIO_TICK_BYTES)
F_SETPIPE_SZ = 1031
WORKDIR = os.environ.get("RELAY_WORKDIR", "/tmp/relay")
SESSION_TTL_SEC = 600

FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE", "ffprobe")
NICE = shutil.which("nice")

# جميع البروفايلات 60 فريم/ثانية دائماً
PROFILES = {
    #            عرض   ارتفاع  fps  bitrate(kbps)  level
    "4k60":    {"w": 3840, "h": 2160, "fps": 60, "vb": 38000, "level": "5.2"},
    "1440p60": {"w": 2560, "h": 1440, "fps": 60, "vb": 20000, "level": "5.1"},
    "1080p60": {"w": 1920, "h": 1080, "fps": 60, "vb": 10000, "level": "4.2"},
    "720p60":  {"w": 1280, "h": 720,  "fps": 60, "vb": 5500,  "level": "4.2"},
}
PROFILE_ORDER = ["4k60", "1440p60", "1080p60", "720p60"]
DOWNSHIFT = {"4k60": "1440p60", "1440p60": "1080p60", "1080p60": "720p60"}

# سحب أعلى جودة أصلية من تيك توك بأعلى بت ريت أولاً
QUALITY_PRIORITY = (
    "h265_origin",
    "h265_uhd_60",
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

# معادلة القص المدمجة (16:9 حقيقية دائماً):
# - إذا كان البث عرضياً (iw >= ih): يأخذ الكادر العرضي 16:9 كاملاً (فردي أو جولة بكادرين).
# - إذا كان البث طولياً 9:16 (ih > iw * 1.5): يتخطى الشريط الأسود العلوي (y = 22%) ويقص كادر الكاميرا 16:9 بعرض iw بدون مربعات الجيست السفلية.
# - إذا كان البث طولياً قصيراً (ih <= iw * 1.5): يقص كادر الكاميرا 16:9 من y = 4.4%.
DEFAULT_CROP = {
    "x": "if(gte(iw,ih),trunc((iw-min(iw,ih*16/9))/2/2)*2,0)",
    "y": "if(gte(iw,ih),trunc((ih-min(ih,iw*9/16))/2/2)*2,if(gt(ih,iw*1.5),trunc(ih*0.22/2)*2,trunc(ih*0.044/2)*2))",
    "w": "if(gte(iw,ih),trunc(min(iw,ih*16/9)/2)*2,trunc(iw/2)*2)",
    "h": "if(gte(iw,ih),trunc(min(ih,iw*9/16)/2)*2,trunc((iw*9/16+1)/2)*2)",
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
def _pipe_max():
    try:
        with open("/proc/sys/fs/pipe-max-size") as f:
            return int(f.read().strip())
    except Exception:
        return 1 << 20


def bigger_pipe(fd, size=1 << 20):
    """F_SETPIPE_SZ: الحد الأقصى للمستخدم العادي = pipe-max-size (1MB افتراضياً)."""
    size = min(size, _pipe_max())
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


def pump_lines(stream, tag, max_per_sec=15, ignore=()):
    def run():
        window, count = int(time.time()), 0
        try:
            for raw in iter(stream.readline, b""):
                now = int(time.time())
                if now != window:
                    window, count = now, 0
                line = raw.decode("utf-8", "replace").rstrip()
                if not line or any(s in line for s in ignore):
                    continue
                count += 1
                if count > max_per_sec:
                    continue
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
            chunk = sl_fd.read(131072)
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


# ───────────────────────────── Streamlink Session + سحب مباشر بدون كوكيز ─────────────────────────────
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
                "Origin": "https://www.tiktok.com",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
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


def _extract_username(tiktok_url):
    u = (tiktok_url or "").strip().split("?")[0].rstrip("/")
    if u.lower().endswith("/live"):
        u = u[:-5]
    return u.split("@")[-1].split("/")[-1].strip()


def _parse_stream_data_urls(stream_data_raw):
    if not stream_data_raw:
        return {}
    sd = json.loads(stream_data_raw) if isinstance(stream_data_raw, str) else stream_data_raw
    qualities = sd.get("data") or {}
    out = {}
    for q_name, q_obj in qualities.items():
        main = (q_obj or {}).get("main") or {}
        flv_url = main.get("flv")
        hls_url = main.get("hls")
        if flv_url:
            out[q_name] = flv_url
        elif hls_url:
            out[q_name] = hls_url
    return out


def _find_stream_urls_in_obj(obj):
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            if cur.get("status") == 4:
                continue
            if "stream_data" in cur and cur["stream_data"]:
                urls = _parse_stream_data_urls(cur["stream_data"])
                if urls:
                    return urls
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return {}


def fetch_tiktok_direct_streams(session, tiktok_url):
    """
    يسحب روابط البث المباشر من TikTok بدون كوكيز تسجيل دخول عبر 3 مسارات:
      1. تهيئة كوكي ttwid العام من الصفحة الرئيسية.
      2. Webcast Room API (/api-live/user/room/) عبر www و webcast.
      3. استخراج JSON المدمج في صفحة /@username/live.
    """
    username = _extract_username(tiktok_url)
    if not username:
        return {}

    try:
        if not session.http.cookies.get("ttwid"):
            session.http.get("https://www.tiktok.com/", timeout=8)
    except Exception:
        pass

    for host in ("https://www.tiktok.com", "https://webcast.tiktok.com"):
        try:
            api_url = f"{host}/api-live/user/room/?aid=1988&uniqueId={username}&sourceType=54"
            r = session.http.get(api_url, timeout=8)
            if r.status_code == 200 and r.text.strip().startswith("{"):
                data = r.json()
                live_room = (data.get("data") or {}).get("liveRoom") or {}
                if live_room.get("status") == 2:
                    raw = ((live_room.get("streamData") or {}).get("pull_data") or {}).get("stream_data")
                    urls = _parse_stream_data_urls(raw)
                    if urls:
                        return urls
        except Exception:
            pass

    try:
        live_page = f"https://www.tiktok.com/@{username}/live"
        r = session.http.get(live_page, timeout=10)
        if r.status_code == 200:
            html = r.text
            for m in re.finditer(
                r'<script[^>]+id="(?:__UNIVERSAL_DATA_FOR_REHYDRATION__|SIGI_STATE)"[^>]*>(.*?)</script>',
                html,
                re.DOTALL,
            ):
                try:
                    blob = json.loads(m.group(1))
                    urls = _find_stream_urls_in_obj(blob)
                    if urls:
                        return urls
                except Exception:
                    pass
    except Exception:
        pass

    return {}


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
def profile_params(cfg, name):
    P = dict(PROFILES[name])
    P["name"] = name
    if cfg.bitrate_k > 0 and name == cfg.profile_req:
        P["vb"] = cfg.bitrate_k
    return P


def parse_args():
    ap = argparse.ArgumentParser(description="TikTok LIVE -> RTMP relay (crop + 4K60 + logo)")
    ap.add_argument("--mode", default=env("MODE", "stream"), choices=["stream", "preview", "benchmark"])
    ap.add_argument("--tiktok-username", default=env("TIKTOK_USERNAME"))
    ap.add_argument("--tiktok-url", default=env("TIKTOK_URL"))
    ap.add_argument("--rtmp-url", default=env("RTMP_URL", "rtmp://a.rtmp.youtube.com/live2"))
    ap.add_argument("--stream-key", default=env("STREAM_KEY"))
    ap.add_argument("--profile", default=env("PROFILE", "4k60"), choices=["auto"] + PROFILE_ORDER)
    ap.add_argument("--quality", default=env("QUALITY", "auto"))
    ap.add_argument("--bitrate-k", type=int, default=int(env("VIDEO_BITRATE_K", "0") or 0))
    ap.add_argument("--crop", default=env("CROP"))
    ap.add_argument("--logo", default=env("LOGO_PATH", "assets/logo.png"))
    ap.add_argument("--logo-pct", type=float, default=float(env("LOGO_WIDTH_PCT", "12")))
    ap.add_argument("--logo-margin-pct", type=float, default=float(env("LOGO_MARGIN_PCT", "1.5")))
    ap.add_argument("--intermediate", default=env("INTERMEDIATE", "1280x720"))
    ap.add_argument("--preset", default=env("X264_PRESET", "ultrafast"))
    ap.add_argument("--tune", default=env("X264_TUNE", ""),
                    help="فاضي افتراضياً: zerolatency بيفرض sliced-threads (أقل كفاءة على الأنوية المتعددة)")
    ap.add_argument("--x264-sliced", action="store_true", default=env("X264_SLICED", "0") == "1")
    ap.add_argument("--x264-threads", type=int, default=int(env("X264_THREADS", "0") or 0))
    ap.add_argument("--x264-extra", default=env("X264_EXTRA"))
    ap.add_argument("--filter-threads", type=int,
                    default=int(env("FILTER_THREADS", str(max(1, min(4, os.cpu_count() or 4))))))
    ap.add_argument("--src-threads", type=int, default=int(env("SRC_THREADS", "2")))
    ap.add_argument("--push-nice", type=int, default=int(env("PUSH_NICE", "5")),
                    help="أولوية الـ pusher أقل من المصدر/الصوت: لو المعالج زحمة يتأخر الفيديو الأول مش الصوت")
    ap.add_argument("--scale-flags", default=env("SCALE_FLAGS", "bicubic"))
    ap.add_argument("--av-offset-ms", type=int, default=int(env("AV_OFFSET_MS", "0") or 0),
                    help="إزاحة الصوت بالمللي ثانية (+ لتأخير الصوت، - لتقديم الصوت)")
    ap.add_argument("--max-runtime-min", type=float, default=float(env("MAX_RUNTIME_MIN", "345")))
    ap.add_argument("--prebuffer-sec", type=float, default=float(env("PREBUFFER_SEC", "1.2")))
    ap.add_argument("--max-buffer-sec", type=float, default=float(env("MAX_BUFFER_SEC", "6.0")))
    ap.add_argument("--stall-timeout", type=float, default=float(env("STALL_TIMEOUT", "10")))
    ap.add_argument("--start-timeout", type=float, default=float(env("START_TIMEOUT", "45")))
    ap.add_argument("--write-stall", type=float, default=float(env("WRITE_STALL_SEC", "20")))
    ap.add_argument("--offline-exit-min", type=float, default=float(env("OFFLINE_EXIT_MIN", "2")))
    ap.add_argument("--no-wait-source", action="store_true", default=env("WAIT_FOR_SOURCE", "1") == "0")
    ap.add_argument("--no-ytdlp-fallback", action="store_true", default=env("YTDLP_FALLBACK", "1") == "0")
    ap.add_argument("--streamlink-args", default=env("STREAMLINK_EXTRA_ARGS"))
    ap.add_argument("--test-source", default=env("TEST_SOURCE"))
    # Adaptive Downshift (بين بروفايلات 60fps فقط)
    ap.add_argument("--no-adaptive", action="store_true",
                    default=env("ADAPTIVE_DOWNSHIFT", "1").lower() in ("0", "false", "off", "no"))
    ap.add_argument("--downshift-speed", type=float, default=float(env("DOWNSHIFT_SPEED", "0.96")))
    ap.add_argument("--downshift-sec", type=float, default=float(env("DOWNSHIFT_SEC", "15")))
    ap.add_argument("--downshift-grace", type=float, default=float(env("DOWNSHIFT_GRACE_SEC", "12")))
    # اختيار البروفايل التلقائي + البنشمارك
    ap.add_argument("--auto-min-speed", type=float, default=float(env("AUTO_MIN_SPEED", "1.2")))
    ap.add_argument("--auto-bench-sec", type=int, default=int(env("AUTO_BENCH_SEC", "8")))
    ap.add_argument("--bench-sec", type=int, default=int(env("BENCH_SEC", "45")))
    a = ap.parse_args()

    a.profile_req = a.profile
    a.P = profile_params(a, "4k60" if a.profile == "auto" else a.profile)
    try:
        a.iw, a.ih = [int(v) for v in a.intermediate.lower().split("x")]
        assert a.iw % 2 == 0 and a.ih % 2 == 0
    except Exception:
        sys.exit("INTERMEDIATE لازم يكون بالشكل 1280x720 (أرقام زوجية)")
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
        u = _extract_username(a.tiktok_username)
        a.tiktok_url = f"https://www.tiktok.com/@{u}/live"

    key = a.stream_key
    url = a.rtmp_url
    a.dest = url if (not key or url.endswith(key)) else url.rstrip("/") + "/" + key
    REDACT.extend([key, a.dest] if key else [])
    return a


# ───────────────────────────── Stage B: الـ Pusher ─────────────────────────────
def prepare_logo(cfg, P):
    if not cfg.logo:
        return None
    if not os.path.isfile(cfg.logo):
        log("logo", f"الملف {cfg.logo} مش موجود — هكمل بدون لوجو")
        return None
    os.makedirs(WORKDIR, exist_ok=True)
    out = os.path.join(WORKDIR, f"logo_{P['w']}.png")
    lw = int(round(P["w"] * cfg.logo_pct / 100.0 / 2.0)) * 2
    r = subprocess.run([FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", cfg.logo,
                        "-vf", f"scale={lw}:-2:flags=lanczos,format=rgba",
                        "-frames:v", "1", "-update", "1", out],
                       capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"فشل تجهيز اللوجو: {r.stderr[-400:]}")
    log("logo", f"اللوجو جاهز: عرض {lw}px (بروفايل {P['name']})")
    return out


def x264_params(cfg):
    p = ["rc-lookahead=0", "sync-lookahead=0", "bframes=0", "scenecut=0", "aq-mode=0",
         "me=dia", "subme=0", "trellis=0", "mbtree=0", "weightp=0", "ref=1",
         f"sliced-threads={1 if cfg.x264_sliced else 0}"]
    if cfg.x264_extra:
        p.append(cfg.x264_extra)
    return ":".join(p)


def build_pusher_cmd(cfg, P, vin, ain, out_args, logo_png):
    W, H, vb, fps = P["w"], P["h"], P["vb"], P["fps"]
    min_vb = int(vb * 0.90)
    max_vb = int(vb * 1.12)
    margin = int(round(W * cfg.logo_margin_pct / 100.0))
    ft = str(cfg.filter_threads)
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "warning", "-nostdin",
           "-nostats", "-progress", "pipe:1", "-stats_period", "2",
           "-filter_threads", ft, "-filter_complex_threads", ft,
           "-sws_flags", cfg.scale_flags]
    cmd += vin + ain
    scale = f"setpts=PTS-STARTPTS,scale={W}:{H}:flags={cfg.scale_flags},setsar=1"
    if logo_png:
        cmd += ["-i", logo_png]
        fg = (f"[0:v]{scale}[bg];"
              f"[2:v]format=yuva420p[lg];"
              f"[bg][lg]overlay=x=main_w-overlay_w-{margin}:y={margin}:"
              f"format=yuv420:eof_action=repeat:repeatlast=1[v]")
        cmd += ["-filter_complex", fg, "-map", "[v]", "-map", "1:a"]
    else:
        cmd += ["-vf", scale, "-map", "0:v", "-map", "1:a"]

    cmd += ["-c:v", "libx264", "-preset", cfg.preset]
    if cfg.tune:
        cmd += ["-tune", cfg.tune]
    if cfg.x264_threads > 0:
        cmd += ["-threads", str(cfg.x264_threads)]
    cmd += ["-x264-params", x264_params(cfg),
            "-level:v", P["level"], "-pix_fmt", "yuv420p",
            # cfr + r=60: يضمن إرسال 60.00fps منتظمة ليوتيوب لتفعيل 2160p60 دائماً
            "-fps_mode:v", "cfr", "-r", str(fps),
            "-g", str(fps * 2), "-keyint_min", str(fps * 2), "-sc_threshold", "0", "-bf", "0",
            "-force_key_frames", "expr:gte(t,n_forced*2)",
            "-b:v", f"{vb}k", "-minrate", f"{min_vb}k", "-maxrate", f"{max_vb}k", "-bufsize", f"{vb * 2}k"]
    cmd += ["-c:a", "aac", "-b:a", "192k", "-ar", str(AUDIO_RATE), "-ac", "2"]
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
    """ffmpeg الدفع. الكتابة بتتم من AudioWriter و VideoWriter (خيطين منفصلين) عبر write_audio/write_video."""

    def __init__(self, cfg, stop, profile):
        super().__init__(name="pusher", daemon=True)
        self.cfg, self.stop_evt = cfg, stop
        self.profile = profile
        self.P = profile_params(cfg, profile)
        self.fps = self.P["fps"]
        self.next_profile = None
        self.vlock = threading.Lock()
        self.alock = threading.Lock()
        self.vfd = self.afd = None
        self.vw_started = self.aw_started = None
        self.gate = threading.Event()   # يتفتح لما أول فريم فيديو يتقبل: ساعتا الصوت والفيديو بيبدأوا معاً
        self.restarts = 0
        self.downshifts = 0
        self.v_sent = 0
        self.v_miss = 0
        self.eff = None
        self.prog = {}

    def write_video(self, frame):
        with self.vlock:
            fd = self.vfd
            if fd is None:
                return False
            self.vw_started = time.monotonic()
            try:
                write_all(fd, frame)
                ok = True
            except OSError:
                ok = False
            finally:
                self.vw_started = None
        if ok:
            self.v_sent += 1
            if not self.gate.is_set():
                self.gate.set()
        return ok

    def write_audio(self, chunk):
        with self.alock:
            fd = self.afd
            if fd is None or not self.gate.is_set():
                return False
            self.aw_started = time.monotonic()
            try:
                write_all(fd, chunk)
                return True
            except OSError:
                return False
            finally:
                self.aw_started = None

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
            if self.next_profile:
                old = self.profile
                self.profile = self.next_profile
                self.next_profile = None
                self.P = profile_params(self.cfg, self.profile)
                self.fps = self.P["fps"]
                self.downshifts += 1
                fails = 0
                wait = 0.5
                log("push", f"⬇ Adaptive Downshift: {old} -> {self.profile} "
                            f"({self.P['w']}x{self.P['h']}@{self.fps} {self.P['vb']}kbps)")
            else:
                self.restarts += 1
                fails = fails + 1 if up < 30 else 0
                wait = min(1 + 2 * fails, 15)
                log("push", f"الـ pusher وقف بعد {up:.0f}s — إعادة اتصال بالوجهة بعد {wait}s (مرة رقم {self.restarts})")
            if self.stop_evt.wait(wait):
                break

    def _once(self):
        cfg, P = self.cfg, self.P
        logo = prepare_logo(cfg, P)
        vr, vw = os.pipe()
        ar, aw = os.pipe()
        bigger_pipe(vr, 1 << 20)
        bigger_pipe(aw, 1 << 20)
        vin = ["-thread_queue_size", "120", "-probesize", "32", "-analyzeduration", "0",
               "-f", "rawvideo", "-pix_fmt", "yuv420p", "-video_size", f"{cfg.iw}x{cfg.ih}",
               "-framerate", str(P["fps"]), "-i", f"pipe:{vr}"]
        ain = ["-thread_queue_size", "1024", "-probesize", "32", "-analyzeduration", "0",
               "-f", "s16le", "-ar", str(AUDIO_RATE), "-ac", "2", "-i", f"pipe:{ar}"]
        out = ["-flvflags", "no_duration_filesize"]
        if cfg.dest.startswith("rtmp"):
            out += ["-rtmp_buffer", "1000"]
        else:
            out += ["-y"]
        out += ["-f", "flv", cfg.dest]
        cmd = build_pusher_cmd(cfg, P, vin, ain, out, logo)
        if NICE and cfg.push_nice > 0:
            cmd = [NICE, "-n", str(cfg.push_nice)] + cmd
        self.gate.clear()
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, pass_fds=(vr, ar), start_new_session=True)
        except Exception:
            for fd in (vr, vw, ar, aw):
                close_fd(fd)
            raise
        close_fd(vr)
        close_fd(ar)
        started = time.monotonic()
        with self.vlock:
            self.vfd = vw
        with self.alock:
            self.afd = aw
        log("push", f"بدأ الإرسال → {P['name']} {P['w']}x{P['h']}@{P['fps']} {P['vb']}kbps "
                    f"({cfg.preset}{'/' + cfg.tune if cfg.tune else ''}, "
                    f"{'sliced' if cfg.x264_sliced else 'frame'}-threads)")
        pump_lines(proc.stderr, "ffmpeg-push",
                   ignore=("Thread message queue blocking",))

        def read_prog():
            for raw in iter(proc.stdout.readline, b""):
                parse_progress_line(raw.decode("utf-8", "replace"), self.prog)
        threading.Thread(target=read_prog, daemon=True).start()

        samples = collections.deque()
        low_since = None
        warned_floor = False
        self.eff = None
        while proc.poll() is None:
            if self.stop_evt.is_set():
                terminate_proc(proc)
                break
            now = time.monotonic()
            for started_at in (self.vw_started, self.aw_started):
                if started_at is not None and now - started_at > cfg.write_stall:
                    log("push", f"الكتابة متعلقة أكتر من {cfg.write_stall:.0f}s (الوجهة مش بتستقبل) → إعادة تشغيل")
                    kill_proc(proc)
                    break
            if proc.poll() is not None:
                break

            samples.append((now, self.v_sent))
            while samples and now - samples[0][0] > 4.0:
                samples.popleft()
            if now - started >= cfg.downshift_grace and len(samples) >= 2 and \
                    samples[-1][0] - samples[0][0] >= 3.0:
                dt = samples[-1][0] - samples[0][0]
                dn = samples[-1][1] - samples[0][1]
                self.eff = dn / (self.fps * dt)
                if not cfg.no_adaptive and self.eff < cfg.downshift_speed:
                    if low_since is None:
                        low_since = now
                    elif now - low_since >= cfg.downshift_sec:
                        nxt = DOWNSHIFT.get(self.profile)
                        if nxt:
                            log("push", f"⚠ eff_speed={self.eff:.2f} < {cfg.downshift_speed} لمدة "
                                        f"{cfg.downshift_sec:.0f}s متواصلة → تحويل تلقائي إلى {nxt}")
                            self.next_profile = nxt
                            terminate_proc(proc)
                            break
                        elif not warned_floor:
                            warned_floor = True
                            log("push", f"⚠ المعالج مش لاحق حتى على أقل بروفايل ({self.profile})")
                else:
                    low_since = None
            self.stop_evt.wait(0.5)

        rc = proc.poll()
        kill_proc(proc)
        with self.vlock:
            close_fd(vw)
            self.vfd = None
        with self.alock:
            close_fd(aw)
            self.afd = None
        self.prog.clear()
        log("push", f"ffmpeg خرج بكود {rc}")


# ───────────────────────────── الـ Hub: الصوت = ساعة المزامنة، الفيديو يتبعه ─────────────────────────────
class Hub:
    """
    الصوت: bytearray مستمر (FIFO) — الاستهلاك الوحيد منه هو AudioWriter بإيقاع real-time، ومفيش أي مسار بيحذف
           منه بسبب بطء الفيديو.
    الفيديو: كل فريم له موقع = موقع عيّنة الصوت المقابلة له؛ الفريم المعروض = أحدث فريم موقعه <= موقع التشغيل الحالي.
    """

    def __init__(self, cfg):
        self.lock = threading.Lock()
        ysz = cfg.iw * cfg.ih
        self.black = bytes([16]) * ysz + bytes([128]) * (ysz // 2)
        self.last = self.black
        self.abuf = bytearray()
        self.a_in = 0
        self.a_play = 0
        self.a_started = False
        self.prebuf = max(SPT * 3, int(cfg.prebuffer_sec * AUDIO_RATE))
        self.lo = max(SPT * 4, int(self.prebuf * 0.4))
        self.hi = self.prebuf + int(0.6 * AUDIO_RATE)
        self.max_samples = max(self.hi + AUDIO_RATE, int(cfg.max_buffer_sec * AUDIO_RATE))
        self.offset_samples = int(round(cfg.av_offset_ms * AUDIO_RATE / 1000.0))
        self.vring = collections.deque(maxlen=int(self.max_samples / SPT) + 2 * FPS)
        self.v_base = 0
        self.v_n = 0
        self.ready = threading.Event()
        self.frames_in = 0
        self.last_in = 0.0
        self.underruns = 0
        self.slips = 0
        self.resyncs = 0
        self.resync_samples = 0

    def reset_for_new_session(self):
        with self.lock:
            self.v_base = self.a_in
            self.v_n = 0

    def _check_ready_locked(self):
        if len(self.abuf) // BPS >= self.prebuf and self.vring:
            self.ready.set()

    def push_video(self, fr):
        with self.lock:
            self.vring.append((self.v_base + self.v_n * SPT, fr))
            self.v_n += 1
            self.frames_in += 1
            self.last_in = time.monotonic()
            self._check_ready_locked()

    def push_audio(self, tick_bytes):
        with self.lock:
            self.abuf.extend(tick_bytes)
            self.a_in += len(tick_bytes) // BPS
            n = len(self.abuf) // BPS
            if n > self.max_samples:
                drop = n - self.prebuf
                del self.abuf[:drop * BPS]
                self.a_play += drop
                self.resyncs += 1
                self.resync_samples += drop
            self._check_ready_locked()

    def next_audio(self):
        with self.lock:
            depth = len(self.abuf) // BPS
            if not self.a_started:
                if depth >= self.prebuf:
                    self.a_started = True
                else:
                    return SILENCE, False
            elif depth < SPT + 1:
                self.a_started = False
                self.underruns += 1
                return SILENCE, False
            n_in = SPT
            if depth > self.hi:
                n_in = SPT + 1
                self.slips += 1
            elif depth < self.lo:
                n_in = SPT - 1
                self.slips += 1
            raw = bytes(self.abuf[:n_in * BPS])
            del self.abuf[:n_in * BPS]
            self.a_play += n_in
        if n_in > SPT:
            raw = raw[:AUDIO_TICK_BYTES]
        elif n_in < SPT:
            raw = raw + raw[-BPS:]
        return raw, True

    def pick_frame(self):
        with self.lock:
            target = self.a_play + self.offset_samples
            for pos, fr in reversed(self.vring):
                if pos <= target:
                    self.last = fr
                    break
            return self.last

    def level(self):
        with self.lock:
            return len(self.abuf) / BPS / AUDIO_RATE, not self.a_started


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
            hub.push_video(buf)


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
                hub.push_audio(bytes(stash[pos:pos + AUDIO_TICK_BYTES]))
                pos += AUDIO_TICK_BYTES
            if pos > 0:
                del stash[:pos]


class AudioWriter(threading.Thread):
    """يكتب الصوت بإيقاع real-time ثابت (60 tick/s)."""

    def __init__(self, hub, pusher, stop):
        super().__init__(name="audio-writer", daemon=True)
        self.hub, self.pusher, self.stop_evt = hub, pusher, stop

    def run(self):
        tick = 1.0 / FPS
        next_t = time.monotonic()
        while not self.stop_evt.is_set():
            now = time.monotonic()
            if next_t > now:
                time.sleep(next_t - now)
            chunk, _real = self.hub.next_audio()
            self.pusher.write_audio(chunk)
            next_t += tick
            if time.monotonic() - next_t > 3.0:
                next_t = time.monotonic()


class VideoWriter(threading.Thread):
    """يكتب الفيديو بإيقاع 60fps ثابت دائماً."""

    def __init__(self, hub, pusher, stop):
        super().__init__(name="video-writer", daemon=True)
        self.hub, self.pusher, self.stop_evt = hub, pusher, stop

    def run(self):
        next_t = time.monotonic()
        while not self.stop_evt.is_set():
            tick = 1.0 / self.pusher.fps
            now = time.monotonic()
            if next_t > now:
                time.sleep(next_t - now)
            self.pusher.write_video(self.hub.pick_frame())
            next_t += tick
            lag = time.monotonic() - next_t
            if lag > tick:
                n = int(lag / tick)
                self.pusher.v_miss += n
                next_t += n * tick


# ───────────────────────────── Stage A: مصدر TikTok ─────────────────────────────
def resolve_ytdlp_cmd(cfg):
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-warnings", "--no-part",
        "--add-header", "Referer:https://www.tiktok.com/",
        "--user-agent", (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
    ]
    if cfg.streamlink_args:
        tokens = shlex.split(cfg.streamlink_args)
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok == "--http-proxy" and i + 1 < len(tokens):
                cmd += ["--proxy", tokens[i + 1]]
                i += 2
            elif tok.startswith("--http-proxy="):
                cmd += ["--proxy", tok.split("=", 1)[1]]
                i += 1
            else:
                i += 1
    cmd += ["-f", "b/best", "-o", "-", cfg.tiktok_url]
    return cmd


def source_filtergraph(cfg, a_idx):
    c = cfg.crop_d
    v = (f"[0:v:0]crop=w={_esc_ff(c['w'])}:h={_esc_ff(c['h'])}:x={_esc_ff(c['x'])}:y={_esc_ff(c['y'])},"
         f"scale={cfg.iw}:{cfg.ih}:flags=lanczos,setsar=1,"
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
        bigger_pipe(vr, 1 << 20)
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
                if streams:
                    log("source", f"الجودات المتاحة: {', '.join(sorted(streams.keys()))}")
                    chosen_q, stream_obj = select_tiktok_stream(streams, self.bad_qualities, cfg.quality)
                    if stream_obj is None:
                        log("source", "لم يتم العثور على جودة مناسبة")
                        close_fd(vr)
                        close_fd(ar)
                        return 0
                    log("source", f"فتح جودة: {chosen_q}")
                    sl_fd = stream_obj.open()
                else:
                    direct_map = fetch_tiktok_direct_streams(sess, cfg.tiktok_url)
                    if not direct_map:
                        log("source", "البث غير متاح حالياً على TikTok (offline أو جاري الانتظار)")
                        close_fd(vr)
                        close_fd(ar)
                        return 0
                    log("source", f"الجودات المتاحة (Web API): {', '.join(sorted(direct_map.keys()))}")
                    chosen_q, direct_url = select_tiktok_stream(direct_map, self.bad_qualities, cfg.quality)
                    if not direct_url:
                        close_fd(vr)
                        close_fd(ar)
                        return 0
                    log("source", f"فتح جودة مباشرة: {chosen_q}")
                    resp = sess.http.get(direct_url, stream=True, timeout=15)
                    resp.raise_for_status()
                    resp.raw.decode_content = True
                    sl_fd = resp.raw
                pre = ["-threads", str(cfg.src_threads), "-i", "pipe:0"]
                stdin = subprocess.PIPE
            else:  # ytdlp
                yt_cmd = resolve_ytdlp_cmd(cfg)
                pull_proc = subprocess.Popen(yt_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                             start_new_session=True)
                pump_lines(pull_proc.stderr, "yt-dlp")
                sl_fd = pull_proc.stdout
                pre = ["-threads", str(cfg.src_threads), "-i", "pipe:0"]
                stdin = subprocess.PIPE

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


# ───────────────────────────── بنشمارك + اختيار البروفايل التلقائي ─────────────────────────────
def bench_profile(cfg, name, secs, tag="bench", verbose=False):
    P = dict(PROFILES[name])
    P["name"] = name
    logo = prepare_logo(cfg, P)
    out = ["-t", str(secs), "-f", "null", "-"]
    cmd = build_pusher_cmd(
        cfg, P,
        ["-f", "lavfi", "-i", f"testsrc2=size={cfg.iw}x{cfg.ih}:rate={P['fps']}"],
        ["-f", "lavfi", "-i", f"anullsrc=r={AUDIO_RATE}:cl=stereo"],
        out, logo)
    if NICE and cfg.push_nice > 0:
        cmd = [NICE, "-n", str(cfg.push_nice)] + cmd
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, start_new_session=True)
    pump_lines(proc.stderr, f"ffmpeg-{tag}")
    prog, speeds = {}, []
    for raw in iter(proc.stdout.readline, b""):
        parse_progress_line(raw.decode("utf-8", "replace"), prog)
        if raw.startswith(b"speed=") and prog.get("speed"):
            speeds.append(prog["speed"])
            if verbose:
                log(tag, f"[{name}] speed={prog['speed']:.2f}x fps={prog.get('fps')}")
    proc.wait()
    tail = speeds[len(speeds) // 3:] or speeds
    if not tail:
        return None, None
    tail = sorted(tail)
    return tail[len(tail) // 2], tail[0]


def auto_select_profile(cfg):
    log("auto", f"اختيار البروفايل تلقائياً: أعلى جودة 60fps يحقق speed >= {cfg.auto_min_speed}x "
                f"(كل اختبار {cfg.auto_bench_sec}s)")
    chosen = PROFILE_ORDER[-1]
    for name in PROFILE_ORDER:
        med, mn = bench_profile(cfg, name, cfg.auto_bench_sec, tag="auto")
        if med is None:
            log("auto", f"{name}: فشل الاختبار — تخطي")
            continue
        log("auto", f"{name}: speed وسيط = {med:.2f}x (أدنى {mn:.2f}x)")
        if med >= cfg.auto_min_speed:
            chosen = name
            break
    log("auto", f"✔ البروفايل المختار: {chosen}")
    return chosen


def run_benchmark(cfg):
    names = PROFILE_ORDER if cfg.profile == "auto" else [cfg.profile]
    log("bench", f"اختبار {cfg.bench_sec}s لكل بروفايل 60fps (من غير -re) — x264 "
                 f"{'sliced' if cfg.x264_sliced else 'frame'}-threads، filter_threads={cfg.filter_threads}")
    rows = []
    for name in names:
        P = PROFILES[name]
        log("bench", f"{name}: {P['w']}x{P['h']}@{P['fps']} {P['vb']}kbps")
        med, mn = bench_profile(cfg, name, cfg.bench_sec, tag="bench", verbose=True)
        if med is None:
            sys.exit("البنشمارك فشل (مفيش أرقام speed)")
        rows.append((name, med, mn))
        verdict = ("✔ ممتاز: فيه هامش كفاية لـ Stage A (decode/crop) والبث الحقيقي" if med >= 1.2 else
                   "⚠ حدّي: ممكن يتقطع لما المصدر يعمل reconnect" if med >= 1.0 else
                   "✘ مش هيلحق real-time")
        log("bench", f"{name}: speed المتوسط = {med:.2f}x (أصغر قيمة {mn:.2f}x) — {verdict}")
    ghs = os.environ.get("GITHUB_STEP_SUMMARY")
    if ghs:
        with open(ghs, "a", encoding="utf-8") as f:
            f.write("### Benchmark (60 FPS Profiles)\n\n| profile | median speed | min |\n|---|---|---|\n")
            for name, med, mn in rows:
                f.write(f"| `{name}` | **{med:.2f}x** | {mn:.2f}x |\n")


# ───────────────────────────── أوضاع التشغيل ─────────────────────────────
def run_stream(cfg):
    if not cfg.dest:
        sys.exit("لازم STREAM_KEY (مفتاح بث يوتيوب) — من الـ Inputs أو الـ Secrets")
    if not cfg.tiktok_url and not cfg.test_source:
        sys.exit("لازم TIKTOK_USERNAME (يوزر نيم تيك توك)")
    stop = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stop.set())

    if cfg.profile == "auto":
        cfg.profile = auto_select_profile(cfg)
        cfg.profile_req = cfg.profile
    else:
        cfg.profile_req = cfg.profile

    hub = Hub(cfg)
    src = SourceFeeder(cfg, hub, stop)
    push = Pusher(cfg, stop, cfg.profile)
    audio_w = AudioWriter(hub, push, stop)
    video_w = VideoWriter(hub, push, stop)
    t_start = time.monotonic()
    deadline = t_start + cfg.max_runtime_min * 60
    log("main", f"بدء — profile={push.profile} (3840x2160 60fps) crop={cfg.crop_d} intermediate={cfg.iw}x{cfg.ih} "
                f"adaptive={'off' if cfg.no_adaptive else 'on'} offline_exit={cfg.offline_exit_min}m")
    src.start()

    if not cfg.no_wait_source:
        log("main", "مستني تزامن أول فريمات الصوت والصورة من TikTok قبل ما أفتح الوجهة...")
        while not stop.is_set() and not hub.ready.is_set() and time.monotonic() < deadline:
            stop.wait(0.2)
    push.start()
    audio_w.start()
    video_w.start()

    def stats():
        last_miss = 0
        while not stop.wait(30):
            depth, rebuf = hub.level()
            miss = push.v_miss
            sp = push.prog.get("speed")
            eff = push.eff
            log("stat", f"profile={push.profile} src={src.state} abuf={depth:.2f}s rebuffering={rebuf} "
                        f"a_underruns={hub.underruns} a_slips={hub.slips} a_resyncs={hub.resyncs} "
                        f"v_sent={push.v_sent} v_skipped={miss}(+{miss - last_miss}) "
                        f"eff_speed={'%.2f' % eff if eff is not None else '-'} enc_fps={push.prog.get('fps')} "
                        f"ff_speed={sp} bitrate={push.prog.get('bitrate')} push_restarts={push.restarts} "
                        f"downshifts={push.downshifts} src_attempts={src.attempts}")
            last_miss = miss
    threading.Thread(target=stats, daemon=True).start()

    restart_needed = False
    while not stop.is_set():
        now = time.monotonic()
        if now >= deadline:
            log("main", "وصلنا للحد الأقصى للتشغيل (MAX_RUNTIME_MIN) — إنهاء منظم")
            restart_needed = True
            break
        if cfg.offline_exit_min > 0 and hub.frames_in > 0 and hub.last_in and \
                now - hub.last_in > cfg.offline_exit_min * 60:
            log("main", f"المصدر فصل أكتر من {cfg.offline_exit_min:.0f} دقيقة — إنهاء تلقائي لإغلاق يوتيوب")
            break
        stop.wait(0.5)

    stop.set()
    set_output("restart_needed", "true" if restart_needed else "false")
    set_output("final_profile", push.profile)
    src.join(10)
    push.join(10)
    audio_w.join(3)
    video_w.join(3)
    log("main", f"تم الإيقاف (آخر بروفايل: {push.profile})")


def run_preview(cfg):
    if not cfg.tiktok_url and not cfg.test_source:
        sys.exit("لازم TIKTOK_USERNAME (يوزر نيم تيك توك)")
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
        direct_map = {} if streams else fetch_tiktok_direct_streams(sess, cfg.tiktok_url)
        available = streams if streams else direct_map
        if not available:
            sys.exit("البث غير متاح حالياً على TikTok")
        log("preview", f"الجودات المتاحة: {', '.join(sorted(available.keys()))}")
        bad = set()
        while True:
            chosen_q, target = select_tiktok_stream(available, bad, cfg.quality)
            if target is None:
                break
            log("preview", f"تجربة جودة: {chosen_q}")
            if streams:
                sl_fd = target.open()
            else:
                resp = sess.http.get(target, stream=True, timeout=15)
                resp.raise_for_status()
                resp.raw.decode_content = True
                sl_fd = resp.raw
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
            if len(bad) >= len(available):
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
    P = cfg.P
    logo = prepare_logo(cfg, P)
    W, H = P["w"], P["h"]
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
