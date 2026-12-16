"""ffmpeg 侧的能力：探测、抽帧、拼接、混音、字幕与导出。

这里的原则只有一条：**能不重编码就不重编码**。
模型出的片子已经是成品，再压一遍就是白丢画质，所以能在规格一致时走「流拷贝」拼接——
视频码流原样搬过去，只重新封装音频。只有必须改变画面的操作（烧字幕、烧 AI 标识、
淡入淡出、按旁白补时长）才会整片编码一次，且用 crf 16 的近透明档。
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path

import imageio_ffmpeg

logger = logging.getLogger("media")

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()

# 目标画幅（1080p 时等比放大到 1920x1080 / 1080x1920）
TARGET = {
    "16:9": (1280, 720),
    "9:16": (720, 1280),
    "1:1": (720, 720),
    "4:3": (960, 720),
    "3:4": (720, 960),
}


class MediaError(Exception):
    def __init__(self, stage: str, message: str) -> None:
        self.stage = stage
        super().__init__(message)


# 全局串行闸门：同一进程里同时拉起多个 ffmpeg 容易撞编码器/句柄，统一排队更稳
FFMPEG_LOCK = threading.Lock()


def _run(cmd: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    with FFMPEG_LOCK:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                              encoding="utf-8", errors="replace")


# ---------------------------------------------------------------- 探测
_PROBE_CACHE: dict[str, tuple[float, int, dict]] = {}


def probe(path: Path) -> dict:
    """返回 {duration,width,height,fps,vcodec,acodec,has_audio}。

    沙箱里不一定有 ffprobe，所以先用 ffprobe，失败就解析 `ffmpeg -i` 的 stderr。
    """
    p = str(path)
    try:
        st = path.stat()
    except OSError:
        raise MediaError("PROBE", f"文件不存在：{path.name}")
    cached = _PROBE_CACHE.get(p)
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return dict(cached[2])

    info = {"duration": 0.0, "width": 0, "height": 0, "fps": 0.0,
            "vcodec": "", "acodec": "", "has_audio": False, "size": st.st_size}

    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            r = _run([ffprobe, "-v", "error", "-print_format", "json",
                      "-show_format", "-show_streams", p], timeout=30)
            if r.returncode == 0:
                j = json.loads(r.stdout or "{}")
                info["duration"] = float((j.get("format") or {}).get("duration") or 0)
                for s in j.get("streams") or []:
                    if s.get("codec_type") == "video" and not info["vcodec"]:
                        info["vcodec"] = str(s.get("codec_name") or "")
                        info["width"] = int(s.get("width") or 0)
                        info["height"] = int(s.get("height") or 0)
                        info["fps"] = _fps(s.get("avg_frame_rate") or s.get("r_frame_rate"))
                    elif s.get("codec_type") == "audio":
                        info["has_audio"] = True
                        info["acodec"] = str(s.get("codec_name") or "")
        except Exception:
            pass

    if info["duration"] <= 0 or not info["width"]:
        try:
            err = _run([FFMPEG, "-nostdin", "-hide_banner", "-i", p], timeout=30).stderr or ""
            m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.?\d*)", err)
            if m and info["duration"] <= 0:
                h, mm, ss = m.groups()
                info["duration"] = int(h) * 3600 + int(mm) * 60 + float(ss)
            vs = re.search(r"Stream #\d+:\d+.*?: Video: (\w+)[^\n]*?(\d{2,5})x(\d{2,5})[^\n]*?([\d.]+)\s*fps", err)
            if vs and not info["width"]:
                info["vcodec"] = vs.group(1)
                info["width"] = int(vs.group(2))
                info["height"] = int(vs.group(3))
                info["fps"] = float(vs.group(4))
            if re.search(r"Stream #\d+:\d+.*?: Audio:", err):
                info["has_audio"] = True
        except Exception:
            pass

    _PROBE_CACHE[p] = (st.st_mtime, st.st_size, dict(info))
    return info


def prune_probe_cache(max_entries: int = 600) -> None:
    """清掉已不存在文件的探针缓存，并限制总条数，避免长跑服务内存缓慢增长。"""
    try:
        dead = [k for k in list(_PROBE_CACHE) if not Path(k).is_file()]
    except RuntimeError:
        dead = []
    for k in dead:
        _PROBE_CACHE.pop(k, None)
    try:
        while len(_PROBE_CACHE) > max_entries:
            k = next(iter(_PROBE_CACHE), None)
            if k is None:
                break
            _PROBE_CACHE.pop(k, None)
    except RuntimeError:
        pass


def _fps(raw) -> float:
    raw = str(raw or "")
    if "/" in raw:
        a, b = raw.split("/", 1)
        try:
            return round(float(a) / float(b), 3) if float(b) else 0.0
        except (ValueError, ZeroDivisionError):
            return 0.0
    try:
        return round(float(raw), 3)
    except ValueError:
        return 0.0


def duration_of(path: Path | None, fallback: float = 5.0) -> float:
    if not path:
        return fallback
    try:
        d = probe(path)["duration"]
    except MediaError:
        return fallback
    return d if d > 0 else fallback


def join_audio(parts: list[Path], dest: Path, gap: float = 0.16) -> Path:
    """把多段配音按顺序拼成一条音轨（段间留 gap 秒停顿），统一成 44.1k 立体声。

    多角色对白按角色音色分别合成后，用这里接成这一幕的整轨配音；各段可能来自不同
    编码参数（免费引擎 / 厂商），所以统一重采样并重编码为 mp3，时长精确可控。
    """
    files = [Path(p) for p in parts if Path(p).is_file()]
    if not files:
        raise MediaError("GENERATING_AUDIO", "没有可拼接的配音片段")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if len(files) == 1:
        shutil.copyfile(files[0], dest)
        return dest
    durs = [max(0.05, float(probe(f).get("duration") or 0.0)) for f in files]
    total = sum(durs) + gap * (len(files) - 1)
    cmd = [FFMPEG, "-nostdin", "-y", "-hide_banner"]
    for f in files:
        cmd += ["-i", str(f)]
    fc, labels = [], []
    for i in range(len(files)):
        fc.append(f"[{i}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                  f"apad=pad_dur={gap:.3f}[a{i}]")
        labels.append(f"[a{i}]")
    fc.append(f"{''.join(labels)}concat=n={len(files)}:v=0:a=1,"
              f"atrim=0:{total:.3f},asetpts=PTS-STARTPTS[aout]")
    cmd += ["-filter_complex", ";".join(fc), "-map", "[aout]",
            "-c:a", "libmp3lame", "-b:a", "128k", "-ar", "44100", "-ac", "2", str(dest)]
    r = _run(cmd, timeout=180)
    if r.returncode != 0 or not dest.is_file():
        tail = " | ".join([ln for ln in (r.stderr or "").strip().splitlines() if ln.strip()][-2:])
        raise MediaError("GENERATING_AUDIO", "多角色配音拼接失败" + (f"：{tail}" if tail else ""))
    return dest


# ---------------------------------------------------------------- 抽帧 / 缩略图
def last_frame(video: Path, out: Path) -> Path:
    """抽最后一帧：用于「视频延长」时接上前一段的收尾画面。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    r = _run([FFMPEG, "-nostdin", "-y", "-hide_banner", "-sseof", "-0.5", "-i", str(video),
              "-frames:v", "1", "-q:v", "2", str(out)], timeout=90)
    if r.returncode != 0 or not out.is_file():
        r2 = _run([FFMPEG, "-nostdin", "-y", "-hide_banner", "-i", str(video),
                   "-update", "1", "-q:v", "2", str(out)], timeout=180)
        if r2.returncode != 0 or not out.is_file():
            tail = [ln for ln in (r2.stderr or "").strip().splitlines() if ln.strip()][-4:]
            raise MediaError("EXTRACT", "抽取末帧失败" + ("：" + " | ".join(tail) if tail else ""))
    return out


def thumbnail(image: Path, out: Path, width: int = 640) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    r = _run([FFMPEG, "-nostdin", "-y", "-hide_banner", "-i", str(image), "-vf", f"scale={width}:-2",
              "-q:v", "3", str(out)], timeout=60)
    if r.returncode != 0 or not out.is_file():
        raise MediaError("THUMB", "生成缩略图失败")
    return out


# ---------------------------------------------------------------- 片头/片尾标题卡
def title_card(out: Path, title: str, subtitle: str = "", width: int = 1280, height: int = 720,
               duration: float = 2.2, font: Path | None = None, bg: str = "0x0F1729") -> Path:
    """生成片头/片尾标题卡视频：深色底 + 居中标题/副标题 + 淡入淡出，规格与成片一致。"""
    _clean = lambda x: str(x or "").strip().replace("'", "’").replace("%", "％").replace("\r", " ").replace("\n", " ")
    title, subtitle = _clean(title), _clean(subtitle)
    if not title and not subtitle:
        raise MediaError("COMPOSING", "标题卡缺少文案")
    if not title:
        title, subtitle = subtitle, ""
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    dur = max(0.8, float(duration or 2.2))
    w, h = int(width), int(height)
    base = min(w, h)
    fs_t = int(base * (0.105 if len(title) <= 8 else 0.085 if len(title) <= 14 else 0.066 if len(title) <= 22 else 0.052))
    fs_s = max(13, int(base * 0.036))
    fade = min(0.35, dur / 4.0)
    filters: list[str] = []
    if font:
        ff = Path(font)
        ff_esc = _esc(ff)
    else:
        ff_esc = ""

    def _dt(text: str, size: int, y: str, color: str, alpha: str = "") -> str:
        f = f"drawtext=fontfile='{ff_esc}':text='{_graph_safe(text)}':fontsize={size}:fontcolor={color}"
        if alpha:
            f += f":alpha='{alpha}'"
        return f + f":x=(w-text_w)/2:y={y}"

    if subtitle:
        filters.append(_dt(title, fs_t, f"(h/2)-text_h/2-{int(h * 0.045)}", "white"))
        filters.append(_dt(subtitle, fs_s, f"(h/2)+{int(h * 0.045)}", "white@0.82"))
    else:
        filters.append(_dt(title, fs_t, "(h-text_h)/2", "white"))
    filters.append(f"fade=t=in:st=0:d={fade:.2f}")
    filters.append(f"fade=t=out:st={max(0.0, dur - fade):.2f}:d={fade:.2f}")
    filters.append("format=yuv420p")
    cmd = [FFMPEG, "-nostdin", "-y", "-hide_banner", "-f", "lavfi",
           "-i", f"color=c={bg}:s={w}x{h}:r=24:d={dur:.3f}",
           "-vf", ",".join(filters), "-t", f"{dur:.3f}",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", "-an",
           str(out)]
    r = _run(cmd, timeout=180)
    if r.returncode != 0 or not out.is_file():
        tail = " | ".join([ln for ln in (r.stderr or "").strip().splitlines() if ln.strip()][-3:])
        raise MediaError("COMPOSING", "标题卡生成失败" + (f"：{tail}" if tail else ""))
    return out


# ---------------------------------------------------------------- SRT
def _srt_time(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}".replace(".", ",")


def _ass_time(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h:d}:{m:02d}:{s:05.2f}"


def write_srt(items: list[tuple[float, float, str]], path: Path) -> Path:
    blocks, n = [], 0
    for start, end, text in items:
        text = (text or "").strip()
        if not text:
            continue
        n += 1
        blocks.append(f"{n}\n{_srt_time(start)} --> {_srt_time(max(start + 0.4, end))}\n{text}\n")
    path.write_text("\n".join(blocks), encoding="utf-8")
    return path


# 字幕主题：改的是 ASS 样式行（颜色 / 描边 / 底框），位置与字号仍由 pos/size 控制
# ASS 颜色是 &HAABBGGRR（AA=00 不透明，FF 全透明）
SUBTITLE_THEMES = {
    "classic": {"t": "经典白字", "primary": "&H00FFFFFF", "outline": "&H00101010",
                "back": "&H64000000", "bold": 0, "border": 1, "ow": 1.6, "shadow": 0.6, "pad": 0},
    "bar":     {"t": "电影底栏", "primary": "&H00FFFFFF", "outline": "&H66000000",
                "back": "&H66000000", "bold": 0, "border": 3, "ow": 12, "shadow": 0, "pad": -6},
    "yellow":  {"t": "醒目黄字", "primary": "&H0000E5FF", "outline": "&H00101010",
                "back": "&H96000000", "bold": -1, "border": 1, "ow": 2.8, "shadow": 1.2, "pad": 0},
    "card":    {"t": "白底黑字", "primary": "&H00101010", "outline": "&H00F4F4F4",
                "back": "&H00F4F4F4", "bold": 0, "border": 3, "ow": 11, "shadow": 0, "pad": -4},
    "neon":    {"t": "霓虹青字", "primary": "&H00FFF200", "outline": "&H00C040D0",
                "back": "&H66000000", "bold": -1, "border": 1, "ow": 3.2, "shadow": 1.5, "pad": 0},
    "outline": {"t": "粗描边白字", "primary": "&H00FFFFFF", "outline": "&H00000000",
                "back": "&H96000000", "bold": -1, "border": 1, "ow": 4.6, "shadow": 1.0, "pad": 2},
    "green":   {"t": "荧幕绿字", "primary": "&H0040FF8A", "outline": "&H00102010",
                "back": "&H66000000", "bold": -1, "border": 1, "ow": 2.4, "shadow": 0.8, "pad": 0},
}


def write_ass(items: list[tuple[float, float, str]], path: Path, tw: int, th: int,
              font_size: float, pos: str = "bottom", font_name: str = "SimHei",
              theme: str = "classic") -> Path:
    """烧进画面用的 ASS：显式写死 PlayRes，字号才是「像素」，不会被 libass 按 288 行再放大。"""
    st = SUBTITLE_THEMES.get(theme or "classic") or SUBTITLE_THEMES["classic"]
    margin_v = max(18, int(th * 0.045) + int(st["pad"]))
    align = 2 if pos == "bottom" else (8 if pos == "top" else 5)
    head = (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {tw}\nPlayResY: {th}\n"
        "WrapStyle: 0\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour,"
        " Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline,"
        " Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,{font_name},{font_size:.1f},{st['primary']},&H00FFFFFF,{st['outline']},"
        f"{st['back']},{st['bold']},0,0,0,100,100,0.6,0,{st['border']},{st['ow']},{st['shadow']},"
        f"{align},60,60,{margin_v},1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines, n = [], 0
    for start, end, text in items:
        text = (text or "").strip()
        if not text:
            continue
        n += 1
        lines.append("Dialogue: 0," + _ass_time(start) + "," + _ass_time(max(start + 0.4, end)) +
                     ",Default,,0,0,0,," + text.replace("\n", "\\N"))
    path.write_text(head + "\n".join(lines) + "\n", encoding="utf-8")
    return path


def _esc(path: Path) -> str:
    return str(path).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")

def _concat_entry(path: Path) -> str:
    return "file '" + str(path.resolve()).replace("\\", "/").replace("'", "'\\''") + "'"


def _graph_safe(text: str) -> str:
    return text.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'").replace("%", "\\%")


# ---------------------------------------------------------------- 合成
@dataclass
class Clip:
    video: Path
    audio: Path | None = None
    narration: str = ""
    duration: float = 5.0        # 成片里这一段占多长（补过后的目标时长）
    source_duration: float = 0.0  # 原始视频长度（裁剪后可用长度）
    index: int = 0
    trim_start: float = 0.0      # 从原片第几秒开始取（时间线精剪）
    trim_end: float = 0.0        # 取到原片第几秒（0 = 到结尾）
    width: int = 0
    height: int = 0
    fps: float = 0.0
    vcodec: str = ""


@dataclass
class ComposeOptions:
    ratio: str = "16:9"
    resolution: str = "720p"      # 1080p 时按目标尺寸放大（源片不够则保持源尺寸）
    subtitle: str = "zh"          # zh / none
    subtitle_size: float = 1.0    # 字号倍率
    subtitle_pos: str = "bottom"  # bottom / middle
    subtitle_style: str = "classic"  # classic / bar / yellow / card
    label: bool = True            # 烧「AI生成」标识
    transition: str = "cut"       # cut / fade
    fit_audio: bool = True        # 旁白比镜头长时，用末帧补足画面
    bgm: Path | None = None
    bgm_volume: float = 0.22
    crf: int = 16
    preset: str = "medium"
    clean_export: bool = False    # 另出一份不烧字幕/标识的流拷贝无损版
    subtitle_items: list | None = None  # 自定义字幕时间轴 [(start, end, text)]，None 时按旁白自动生成
    subtitle_bi: bool = False     # 中英双语字幕：每句下方自动附英文译文
    duck: bool = True             # 有旁白时自动压低 BGM（sidechaincompress 闪避）
    voice_volume: float = 0.0     # 旁白统一音量倍率（0 = 不调整）
    bgm_fade: bool = True         # BGM 淡入淡出（0.8s 进 / 结尾渐弱）


def _target_size(ratio: str, resolution: str) -> tuple[int, int]:
    w, h = TARGET.get(ratio, (1280, 720))
    if resolution == "1080p":
        w, h = int(w * 1.5), int(h * 1.5)
    return w - w % 2, h - h % 2


def compose(clips: list[Clip], opts: ComposeOptions, workdir: Path, font: Path) -> dict:
    """把逐幕镜头拼成片，返回 {path, mode, note, duration, size, srt, clean}。"""
    if not clips:
        raise MediaError("COMPOSING", "没有可合成的镜头")
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    tw, th = _target_size(opts.ratio, opts.resolution)

    # 1) 探规格与真实时长：音频/字幕偏移必须按「片子实际多长」算，否则旁白会一幕幕往前漂
    had_trim = False
    for c in clips:
        info = probe(c.video)
        c.source_duration = info["duration"] or c.duration
        c.width, c.height, c.fps, c.vcodec = info["width"], info["height"], info["fps"], info["vcodec"]
        if c.source_duration <= 0:
            raise MediaError("COMPOSING", f"第 {c.index} 幕视频无法解析")
        # 时间线裁剪：从 trim_start 开始取，到 trim_end 结束（0=到结尾），可用长度相应减少
        orig_dur = c.source_duration
        ts = max(0.0, min(float(c.trim_start or 0.0), max(0.0, orig_dur - 0.15)))
        if c.trim_end and c.trim_end > 0:
            te = max(ts + 0.15, min(float(c.trim_end), orig_dur))
        else:
            te = orig_dur
        c.trim_start = round(ts, 3) if ts > 0.001 else 0.0
        c.source_duration = round(max(0.15, te - ts), 3)
        if ts > 0.001 or te < orig_dur - 0.05:
            had_trim = True

    # 2) 每一幕在成片里占多长
    for c in clips:
        adur = duration_of(c.audio, 0) if (c.audio and c.audio.is_file()) else 0.0
        pad = 0.0
        if opts.fit_audio and adur > c.source_duration + 0.12:
            pad = adur - c.source_duration
        c.duration = round(c.source_duration + pad, 3)

    offsets, cursor = [], 0.0
    for c in clips:
        offsets.append(round(cursor, 3))
        cursor += c.duration
    total = round(cursor, 3)

    # 3) 编码策略
    spec = {(c.width, c.height, round(c.fps, 2), c.vcodec) for c in clips}
    uniform = len(spec) == 1
    codec_ok = all(c.vcodec in ("h264", "avc1", "") for c in clips)
    fits = uniform and all((c.width, c.height) == (tw, th) for c in clips)
    padded = any(abs(c.duration - c.source_duration) > 0.05 for c in clips)
    trimmed = had_trim
    must_encode = (opts.subtitle != "none" or opts.label or opts.transition == "fade"
                   or padded or trimmed or not codec_ok or not uniform)
    copy_mode = not must_encode and fits
    # 记下「为什么要编码」，成片说明里直接告诉用户，别把画幅对齐说成烧字幕
    reasons: list[str] = []
    if opts.subtitle != "none":
        reasons.append("烧字幕")
    if opts.label:
        reasons.append("AI 标识")
    if opts.transition == "fade":
        reasons.append("淡入淡出")
    if padded:
        reasons.append("补足时长")
    if trimmed:
        reasons.append("裁剪镜头")
    if not uniform:
        reasons.append("统一规格")
    elif not fits:
        reasons.append("对齐画幅")
    if not codec_ok:
        reasons.append("统一编码")
    logger.info("合成策略 %s：规格一致=%s 目标=%dx%d 改画面=%s 补时长=%s 原因=%s",
                "copy" if copy_mode else "encode", uniform, tw, th, must_encode, padded,
                "/".join(reasons) or "-")

    # 4) 字幕与字体：时间线面板给了自定义字幕行就用它，否则按每幕旁白自动生成
    if opts.subtitle_items is not None:
        timeline = []
        for it in opts.subtitle_items:
            try:
                s0, e0, t0 = float(it[0]), float(it[1]), str(it[2] if len(it) > 2 else "")
            except Exception:  # noqa: BLE001
                continue
            s0 = max(0.0, s0)
            e0 = min(total, e0)
            if t0.strip() and e0 - s0 >= 0.15:
                timeline.append((s0, max(s0 + 0.4, e0), t0.strip()))
    else:
        timeline = [(offsets[i], offsets[i] + clips[i].duration, clips[i].narration)
                    for i in range(len(clips))]
        # 有配音的片段：按配音真实时长 + 静音检测切字幕时间轴，避免字幕和声音对不上
        refined: list[tuple[float, float, str]] = []
        for i, c in enumerate(clips):
            txt = str(c.narration or "").strip()
            if c.audio and c.audio.is_file() and txt:
                try:
                    tl = speech_timeline(c.audio, txt)
                    for it in tl.get("items") or []:
                        s0 = offsets[i] + float(it.get("start") or 0)
                        e0 = offsets[i] + float(it.get("end") or 0)
                        if e0 > offsets[i] + 0.05:
                            refined.append((s0, min(offsets[i] + c.duration, max(s0 + 0.35, e0)), it.get("text") or ""))
                    continue
                except Exception:  # noqa: BLE001
                    logger.warning("配音字幕识别失败，退回按幕时长", exc_info=True)
            refined.append((offsets[i], offsets[i] + c.duration, txt))
        timeline = refined
    if opts.subtitle_bi and opts.subtitle != "none":
        timeline = [(s, e, (t + "\n" + translate_text(t, "en")) if t.strip() else t)
                    for s, e, t in timeline]
    srt = write_srt(timeline, workdir / "subs.srt")
    fontdir = workdir / "fonts"
    fontdir.mkdir(parents=True, exist_ok=True)
    clean_font = fontdir / font.name
    if font.is_file() and not clean_font.is_file():
        shutil.copy2(font, clean_font)

    # 5) 输入：编码模式逐段进 filter 便于按段补帧；拷贝模式走 concat 清单
    concat_txt = workdir / "concat.txt"
    concat_txt.write_text("\n".join(_concat_entry(c.video) for c in clips) + "\n", encoding="utf-8")

    cmd = [FFMPEG, "-nostdin", "-y", "-hide_banner"]
    if copy_mode:
        cmd += ["-f", "concat", "-safe", "0", "-i", str(concat_txt)]
        base = 1
    else:
        for c in clips:
            cmd += ["-i", str(c.video)]
        base = len(clips)

    audio_in: list[tuple[int, float, float]] = []
    pos = base
    for i, c in enumerate(clips):
        if c.audio and c.audio.is_file():
            cmd += ["-i", str(c.audio)]
            audio_in.append((pos, offsets[i], duration_of(c.audio, c.duration)))
            pos += 1
    bgm_pos = None
    if opts.bgm and Path(opts.bgm).is_file():
        cmd += ["-stream_loop", "-1", "-i", str(Path(opts.bgm))]
        bgm_pos = pos
        pos += 1

    # 6) 视频滤镜
    graph: list[str] = []
    vmap = "0:v:0"
    if not copy_mode:
        seg = []
        for i, c in enumerate(clips):
            pad = max(0.0, c.duration - c.source_duration)
            chain = [
                f"fps=24",
                f"scale={tw}:{th}:force_original_aspect_ratio=increase",
                f"crop={tw}:{th}",
                "setsar=1",
                f"trim=start={c.trim_start:.3f}:duration={c.duration:.3f}",
                "setpts=PTS-STARTPTS",
            ]
            if pad > 0.02:
                chain.append(f"tpad=stop_mode=clone:stop_duration={pad:.3f}")
                chain.append("setpts=PTS-STARTPTS")
            chain.append("format=yuv420p")
            graph.append(f"[{i}:v]" + ",".join(chain) + f"[v{i}]")
            seg.append(f"[v{i}]")
        graph.append("".join(seg) + f"concat=n={len(clips)}:v=1:a=0[vcat]")
        vlabel = "vcat"

        if opts.transition == "fade":
            fade = 0.22
            fx = []
            for i, off in enumerate(offsets):
                if i > 0:
                    fx.append(f"fade=t=in:st={off:.3f}:d={fade}")
                if i < len(clips) - 1:
                    fx.append(f"fade=t=out:st={max(0.0, off + clips[i].duration - fade):.3f}:d={fade}")
            if fx:
                graph.append(f"[{vlabel}]" + ",".join(fx) + "[vfade]")
                vlabel = "vfade"

        if opts.label:
            fs = max(16, int(th * 0.030))
            m = max(12, th // 48)
            graph.append(
                f"[{vlabel}]drawtext=fontfile='{_esc(clean_font)}':text='{_graph_safe('AI生成')}':"
                f"fontsize={fs}:fontcolor=white@0.8:box=1:boxcolor=black@0.38:boxborderw=8:"
                f"x=w-tw-{m}:y=h-th-{m}[vlabel]")
            vlabel = "vlabel"

        if opts.subtitle != "none" and srt.stat().st_size > 0:
            size = max(14, int(th * 0.042 * opts.subtitle_size))
            ass = write_ass(timeline, workdir / "subs.ass", tw, th, size, opts.subtitle_pos,
                            theme=opts.subtitle_style)
            graph.append(f"[{vlabel}]ass=filename='{_esc(ass)}':fontsdir='{_esc(fontdir)}'[vout]")
            vlabel = "vout"
        vmap = f"[{vlabel}]"

    # 7) 音频：旁白按幕起点铺开，BGM 压低并在有旁白时自动闪避（可关闭 ducking）
    labels = []
    vv = max(0.0, min(3.0, float(opts.voice_volume or 0.0)))
    vvol = f",volume={vv:.3f}" if vv > 0 else ""
    for n, (ain, start, dur) in enumerate(audio_in):
        ms = int(round(start * 1000))
        graph.append(f"[{ain}:a]atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,aresample=48000{vvol},"
                     f"adelay={ms}|{ms}[a{n}]")
        labels.append(f"[a{n}]")
    voice = None
    has_bgm = opts.bgm is not None and Path(opts.bgm).is_file()
    has_duck = has_bgm and bool(opts.duck)
    if labels:
        # 有 BGM 且开启闪避时旁白要拆两路：一路做侧链，一路进最终混音（一路流不能被两个滤镜同时消费）
        tail = ",asplit=2[voice][vsc]" if has_duck else "[voice]"
        graph.append(f"{''.join(labels)}amix=inputs={len(labels)}:normalize=0,alimiter=limit=0.95{tail}")
        voice = "[voice]"

    amap = None
    if bgm_pos is not None:
        vol = max(0.0, min(1.0, float(opts.bgm_volume)))
        bg_chain = f"aresample=48000,atrim=0:{total:.3f},asetpts=PTS-STARTPTS,volume={vol:.3f}"
        if opts.bgm_fade:
            fo = min(1.2, max(0.0, total * 0.2))
            bg_chain += ",afade=t=in:st=0:d=0.8"
            if total > 0.9:
                bg_chain += f",afade=t=out:st={max(0.0, total - fo):.3f}:d={fo:.3f}"
        graph.append(f"[{bgm_pos}:a]{bg_chain}[bg0]")
        if voice and has_duck:
            graph.append("[bg0][vsc]sidechaincompress=threshold=0.035:ratio=8:attack=8:release=320[bg]")
            graph.append("[voice][bg]amix=inputs=2:normalize=0,alimiter=limit=0.95[aout]")
        elif voice:
            graph.append("[voice][bg0]amix=inputs=2:normalize=0,alimiter=limit=0.95[aout]")
        else:
            graph.append("[bg0]alimiter=limit=0.95[aout]")
        amap = "[aout]"
    elif voice:
        amap = voice

    if graph:
        cmd += ["-filter_complex", ";".join(graph)]

    cmd += ["-map", vmap]
    if amap:
        cmd += ["-map", amap]
    else:
        cmd += ["-an"]

    if copy_mode:
        cmd += ["-c:v", "copy"]
    else:
        cmd += ["-c:v", "libx264", "-preset", opts.preset, "-crf", str(opts.crf),
                "-pix_fmt", "yuv420p", "-r", "24"]
    if amap:
        cmd += ["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]
    cmd += ["-t", f"{total:.3f}", "-movflags", "+faststart",
            "-metadata", "comment=AIGC/1; provider=AIGC_FREE; label=AI generated",
            "-metadata", "description=AI生成合成内容"]

    out = workdir / "final.mp4"
    cmd += [str(out)]
    r = _run(cmd, timeout=1800)
    if r.returncode != 0 or not out.is_file():
        tail = [ln for ln in (r.stderr or "").strip().splitlines() if ln.strip()][-8:]
        reason = " | ".join(tail) or f"ffmpeg 退出码 {r.returncode}，未给出原因"
        raise MediaError("COMPOSING", "合成失败：" + reason)

    if copy_mode:
        note = "流拷贝直出：画面未经二次编码，模型原片什么样，成片就什么样"
    else:
        why = "/".join(reasons) or "统一规格"
        note = f"为{why}整体编码一次（crf {opts.crf}，近透明画质）"
    # 素材分辨率低于目标时把话说清楚，用户才知道画质是被谁动的
    sized = [c for c in clips if c.width and c.height]
    if sized and any(c.width * c.height < tw * th for c in sized):
        note += "；素材分辨率低于目标，已等比放大"
    result = {
        "path": out,
        "mode": "copy" if copy_mode else "encode",
        "note": note,
        "duration": total,
        "size": out.stat().st_size,
        "srt": str(srt),
        "clean": None,
        "width": tw,
        "height": th,
        "padded": padded,
    }

    # 8) 无损版：不烧字幕 / 标识 / 转场，保留旁白与 BGM，给二次剪辑用
    #    规格一致、没裁剪/补帧时可纯流拷贝画面（只重编码音轨）；裁剪过或补过时长的必须重编码，否则时长对不上
    if opts.clean_export:
        clean_copy = uniform and fits and codec_ok and not trimmed and not padded
        if clean_copy:
            clean_out = workdir / "final-clean.mp4"
            cc = [FFMPEG, "-nostdin", "-y", "-hide_banner", "-f", "concat", "-safe", "0", "-i", str(concat_txt)]
            cpos, cidx = 1, []
            for i, c in enumerate(clips):
                if c.audio and c.audio.is_file():
                    cc += ["-i", str(c.audio)]
                    cidx.append((cpos, offsets[i], duration_of(c.audio, c.duration)))
                    cpos += 1
            cbgm = None
            if opts.bgm is not None and Path(opts.bgm).is_file():
                cc += ["-stream_loop", "-1", "-i", str(Path(opts.bgm))]
                cbgm = cpos
                cpos += 1
            cf, cl = [], []
            cduck = cbgm is not None and bool(opts.duck)
            for n, (ain, start, dur) in enumerate(cidx):
                ms = int(round(start * 1000))
                cf.append(f"[{ain}:a]atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,aresample=48000{vvol},adelay={ms}|{ms}[ca{n}]")
                cl.append(f"[ca{n}]")
            cvoice = None
            if cl:
                tail = ",asplit=2[cvoice][cvsc]" if cduck else "[cvoice]"
                cf.append(f"{''.join(cl)}amix=inputs={len(cl)}:normalize=0,alimiter=limit=0.95{tail}")
                cvoice = "[cvoice]"
            camap = None
            if cbgm is not None:
                vol = max(0.0, min(1.0, float(opts.bgm_volume)))
                cbg_chain = f"aresample=48000,atrim=0:{total:.3f},asetpts=PTS-STARTPTS,volume={vol:.3f}"
                if opts.bgm_fade:
                    cfo = min(1.2, max(0.0, total * 0.2))
                    cbg_chain += ",afade=t=in:st=0:d=0.8"
                    if total > 0.9:
                        cbg_chain += f",afade=t=out:st={max(0.0, total - cfo):.3f}:d={cfo:.3f}"
                cf.append(f"[{cbgm}:a]{cbg_chain}[cbg0]")
                if cvoice and cduck:
                    cf.append("[cbg0][cvsc]sidechaincompress=threshold=0.035:ratio=8:attack=8:release=320[cbg]")
                    cf.append("[cvoice][cbg]amix=inputs=2:normalize=0,alimiter=limit=0.95[caout]")
                elif cvoice:
                    cf.append("[cvoice][cbg0]amix=inputs=2:normalize=0,alimiter=limit=0.95[caout]")
                else:
                    cf.append("[cbg0]alimiter=limit=0.95[caout]")
                camap = "[caout]"
            elif cvoice:
                camap = cvoice
            cc += ["-c:v", "copy"]
            if cf:
                cc += ["-filter_complex", ";".join(cf), "-map", "0:v:0"]
                if camap:
                    cc += ["-map", camap, "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]
            else:
                cc += ["-map", "0:v:0", "-an"]
            cc += ["-t", f"{total:.3f}", "-movflags", "+faststart",
                   "-metadata", "comment=AIGC/1; provider=AIGC_FREE; label=AI generated",
                   "-metadata", "description=AI生成合成内容", str(clean_out)]
            rc = _run(cc, timeout=900)
            if rc.returncode == 0 and clean_out.is_file():
                result["clean"] = str(clean_out)
            else:
                tail = " | ".join([ln for ln in (rc.stderr or "").strip().splitlines() if ln.strip()][-3:])
                logger.warning("无损版流拷贝失败，已跳过：%s", tail)
        else:
            from dataclasses import replace as _dc_replace
            clean_opts = _dc_replace(opts, subtitle="none", label=False, transition="cut",
                                     clean_export=False, subtitle_items=None)
            try:
                r2 = compose(clips, clean_opts, workdir / "clean", font)
                src_clean = Path(r2["path"])
                if src_clean.is_file():
                    dst_clean = workdir / "final-clean.mp4"
                    shutil.copyfile(src_clean, dst_clean)
                    result["clean"] = str(dst_clean)
            except Exception:  # noqa: BLE001
                logger.warning("无损版补出失败，已跳过", exc_info=True)

    return result


# ---------------------------------------------------------------- 字幕时间轴自动识别
def split_subtitle_text(text: str, max_chars: int = 16) -> list[str]:
    """把一段旁白按标点拆成适合一屏一句的字幕；短句保持完整不拆。"""
    raw = str(text or "").replace("\r", "\n").strip()
    if not raw:
        return []
    pieces: list[str] = []
    buf = ""
    for ch in raw:
        if ch == "\n":
            if buf.strip():
                pieces.append(buf.strip())
            buf = ""
            continue
        buf += ch
        if ch in "。！？!?；;":
            if buf.strip():
                pieces.append(buf.strip())
            buf = ""
        elif ch in "，,、：" and len(buf) >= max_chars:
            pieces.append(buf.strip())
            buf = ""
        elif len(buf) >= max_chars:
            # 没有标点也按长度切，尽量在最近的自然断点切
            cut = max(buf.rfind(" "), buf.rfind("，"), buf.rfind(","))
            if cut < max_chars * 0.5:
                cut = len(buf) - 1
            pieces.append(buf[: cut + 1].strip())
            buf = buf[cut + 1:]
    if buf.strip():
        pieces.append(buf.strip())
    out: list[str] = []
    for p in pieces:
        p = p.strip()
        if not p:
            continue
        if len(p) > max_chars * 2:
            for i in range(0, len(p), max_chars):
                out.append(p[i:i + max_chars])
        else:
            out.append(p)
    return out


def detect_speech_spans(audio: Path, duration: float) -> list[tuple[float, float]]:
    """用 ffmpeg silencedetect 检测配音里的有声区间（无静音信息时返回整段）。"""
    dur = max(0.2, float(duration or 0))
    try:
        r = _run([FFMPEG, "-nostdin", "-hide_banner", "-i", str(audio),
                  "-af", "silencedetect=noise=-34dB:d=0.22", "-f", "null", "-"], timeout=90)
    except Exception:  # noqa: BLE001
        return [(0.0, dur)]
    log = (r.stderr or "") + "\n" + (r.stdout or "")
    starts = [float(x) for x in re.findall(r"silence_start:\s*([0-9.]+)", log)]
    ends = [float(x) for x in re.findall(r"silence_end:\s*([0-9.]+)", log)]
    if not starts:
        return [(0.0, dur)]
    silences: list[tuple[float, float]] = []
    for i, s in enumerate(starts):
        e = ends[i] if i < len(ends) else dur
        s, e = max(0.0, min(s, dur)), max(0.0, min(e, dur))
        if e > s + 0.05:
            silences.append((s, e))
    spans: list[tuple[float, float]] = []
    cur = 0.0
    for s, e in silences:
        if s > cur + 0.12:
            spans.append((cur, s))
        cur = max(cur, e)
    if cur < dur - 0.12:
        spans.append((cur, dur))
    spans = [(a, b) for a, b in spans if b - a >= 0.12]
    return spans or [(0.0, dur)]


def speech_timeline(audio: Path, text: str, offset: float = 0.0) -> dict:
    """根据配音真实时长 + 静音检测，把旁白拆成逐句字幕时间轴。"""
    rd = duration_of(audio, 0.0)
    if rd <= 0.1:
        rd = max(1.2, len(str(text or "")) * 0.16)
    chunks = split_subtitle_text(text)
    if not chunks:
        return {"items": [], "duration": round(rd, 3), "speech": 1, "method": "empty"}
    spans = detect_speech_spans(audio, rd)
    weighted = [max(1, len(c)) for c in chunks]
    total_w = sum(weighted)
    items: list[tuple[float, float, str]] = []
    if len(spans) >= 2 and len(chunks) <= len(spans):
        # 静音段数足够：把句子按顺序塞进有声段（按字数比例分配不够的段）
        idx = 0
        for si, (a, b) in enumerate(spans):
            remain_spans = len(spans) - si
            remain_chunks = len(chunks) - idx
            if remain_chunks <= 0:
                break
            take = max(1, round(remain_chunks / remain_spans)) if remain_spans > 1 else remain_chunks
            if remain_spans > 1 and remain_spans > remain_chunks:
                take = 0
            group = chunks[idx: idx + take]
            if not group:
                continue
            gw = sum(max(1, len(c)) for c in group)
            cur = a
            for c in group:
                cd = (b - a) * max(1, len(c)) / gw
                items.append((offset + cur, offset + min(b, cur + cd), c))
                cur += cd
            idx += len(group)
        if idx < len(chunks):
            # 剩余句子追加到最后一个有声段之后按字数均分
            last_end = spans[-1][1]
            rest = chunks[idx:]
            rw = sum(max(1, len(c)) for c in rest)
            cur = min(rd, last_end)
            for c in rest:
                cd = max(0.3, (rd - cur) * 0.99 * max(1, len(c)) / max(1, rw)) if rd > cur else 0.4
                cd = min(cd, rd - cur) if rd - cur > 0.2 else cd
                items.append((offset + cur, offset + cur + max(0.2, cd), c))
                cur += cd
        method = "silence"
    else:
        # 按字数比例在整段时长内切分
        cur = 0.0
        for c in chunks:
            cd = rd * max(1, len(c)) / total_w
            items.append((offset + cur, offset + cur + cd, c))
            cur += cd
        method = "proportional"
    # 规整：确保每句 end > start 且不超出音频尾部太多
    fixed = []
    for s, e, t in items:
        s = round(max(0.0, s), 2)
        e = round(max(s + 0.25, e), 2)
        fixed.append({"start": s, "end": e, "text": t})
    return {"items": fixed, "duration": round(rd, 3), "speech": len(spans), "method": method}


# ---------------------------------------------------------------- 轻量翻译（离线兜底，配置 LLM 时走模型）
_ZH_EN = {
    "你好": "Hello", "大家好": "Hello everyone", "欢迎来到": "Welcome to", "欢迎": "Welcome", "世界": "world",
    "今天": "today", "明天": "tomorrow", "早上": "morning", "晚上": "evening", "夜晚": "night",
    "我们": "we", "我": "I", "你": "you", "他": "he", "她": "she", "他们": "they",
    "一起": "together", "去": "go to", "来": "come", "到": "arrive", "看": "see",
    "散步": "take a walk", "公园": "the park", "咖啡": "coffee", "热": "hot",
    "买": "buy", "两杯": "two cups", "好": "good", "很": "very", "好主意": "Good idea",
    "马上": "right away", "楼下": "downstairs", "等": "wait for", "这是": "This is",
    "一个": "a", "一只": "a", "猫": "cat", "缓缓": "slowly", "走过": "walks past",
    "雨夜": "rainy night", "霓虹": "neon", "街道": "street", "湿润": "wet",
    "路面": "road", "映着": "reflecting", "灯光": "lights", "镜头": "shot",
    "故事": "story", "开始": "begins", "结束": "ends", "第一": "first", "第二": "second",
    "第三": "third", "幕": "scene", "的": " of ", "了": "", "吗": "", "呢": "",
    "，": ", ", "。": ". ", "！": "! ", "？": "? ", "：": ": ", "、": ", ",
}
_ZH_JA = {
    "你好": "こんにちは", "世界": "世界", "欢迎": "ようこそ", "今天": "今日",
    "我们": "私たち", "一起": "一緒に", "去": "行く", "公园": "公園", "散步": "散歩",
    "咖啡": "コーヒー", "买": "買う", "好": "いい", "故事": "物語", "开始": "始まり",
    "结束": "終わり", "镜头": "カメラ", "雨夜": "雨の夜", "街道": "街", "霓虹": "ネオン",
    "，": "、", "。": "。", "！": "！", "？": "？", "：": "：", "的": "の",
}
_EN_ZH = {}
for _k, _v in _ZH_EN.items():
    for _w in str(_v).split():
        _w = _w.strip(".,!?:;").lower()
        if len(_w) > 1 and _w not in _EN_ZH:
            _EN_ZH[_w] = _k


def _dict_translate(text: str, target: str) -> str:
    src = str(text or "")
    table = _ZH_JA if target in ("ja", "jp", "ja-JP", "日语") else _ZH_EN
    if target in ("zh", "zh-CN", "zh-Hans", "中文", "汉语"):
        # 英文 → 中文：按单词查反向词表
        def rep(m: re.Match) -> str:
            w = m.group(0)
            hit = _EN_ZH.get(w.lower())
            return hit or w
        return re.sub(r"[A-Za-z']+", rep, src)
    keys = sorted(table.keys(), key=len, reverse=True)
    out = src
    ja = target in ("ja", "jp", "ja-JP", "日语")
    for k in keys:
        if k in out:
            v = table[k]
            if not ja and v.strip():
                v = " " + v.strip() + " "
            out = out.replace(k, v)
    if not ja:
        out = re.sub(r"\s+([,.!?;:])", r"\1", out)
        out = re.sub(r"([,.!?;:])(?=[A-Za-z])", r"\1 ", out)
        out = re.sub(r"[ \t]{2,}", " ", out).strip()
    else:
        out = out.strip()
    return out or src


def translate_text(text: str, target: str = "en") -> str:
    """离线轻量翻译：中→英/日、英→中常用词替换；配置了 LLM 时由服务端调用模型覆盖。"""
    raw = str(text or "")
    if not raw.strip():
        return raw
    try:
        out = _dict_translate(raw, target or "en")
        return out if out.strip() else raw
    except Exception:  # noqa: BLE001
        return raw


def translate_lines(lines: list[str], target: str = "en") -> list[str]:
    return [translate_text(x, target) for x in (lines or [])]
