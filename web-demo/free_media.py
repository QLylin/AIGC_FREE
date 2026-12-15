"""本地免费媒体引擎：不接任何厂商 API 时，用 ffmpeg 现场造出可用的图 / 音 / 视频。

定位是「最低档免费模型」——画质是演示级，但时长、画幅、首尾帧、字幕对齐这些
链路参数都是真的，便于无密钥时完整跑通流程、也便于回归测试。

所有 ffmpeg 调用都带 -nostdin（后台任务里 stdin 不可读），字体用项目自带的 simhei。
"""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import media

FF = media.FFMPEG
FONT = Path(__file__).parent / "assets" / "simhei.ttf"

# 分辨率 → 画幅 → 像素，和假厂商一致，保证合成阶段比例正确
SIZE = {
    "720p": {"16:9": (1280, 720), "9:16": (720, 1280), "1:1": (720, 720),
             "4:3": (960, 720), "3:4": (720, 960)},
    "1080p": {"16:9": (1920, 1080), "9:16": (1080, 1920), "1:1": (1080, 1080),
              "4:3": (1440, 1080), "3:4": (1080, 1440)},
}


def pixel_size(ratio: str, resolution: str) -> tuple[int, int]:
    table = SIZE.get("1080p" if str(resolution).lower() == "1080p" else "720p")
    return table.get(ratio, table["16:9"])


def _run(cmd: list[str], timeout: int = 180) -> subprocess.CompletedProcess:
    with media.FFMPEG_LOCK:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                              encoding="utf-8", errors="replace")


def _font() -> str:
    return media._esc(FONT) if FONT.is_file() else "Sans"


def _label(text: str) -> str:
    return media._graph_safe(str(text or ""))[:120]


def make_image(dest: Path, w: int, h: int, label: str, seed: str = "",
               ref: Path | None = None) -> Path:
    """渐变底 + 提示词/种子文字，作为这一幕的首帧。

    传了参考图 ref 时：用它铺底并保留主体，叠一层暗渐变与文字——本地免费引擎也能肉眼看出
    「参考图生效了」（角色/风格一致性在免费档的近似实现）。
    """
    seed = str(seed or hashlib.md5(str(label).encode("utf-8")).hexdigest()[:8])
    hue = int(hashlib.md5(seed.encode("utf-8")).hexdigest()[:2], 16) % 224
    draw = (f"drawtext=fontfile='{_font()}':text='{_label(label)}':fontsize={max(18, h // 14)}:"
            f"fontcolor=white@0.95:borderw=2:bordercolor=black@0.55:x=(w-tw)/2:y=(h-th)/2,"
            f"drawtext=fontfile='{_font()}':text='{_label(seed)}':fontsize={max(12, h // 30)}:"
            f"fontcolor=white@0.75:x=(w-tw)/2:y=h*0.72")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if ref and Path(ref).is_file():
        grad = f"gradients=s={w}x{h}:c0=0x{hue:02x}4020:c1=0x103060:x0=0:y0=0:x1={w}:y1={h}:d=1"
        vf = (f"[0:v]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
              f"eq=brightness=-0.06:saturation=1.04[bg];"
              f"[bg][1:v]blend=all_mode=screen:all_opacity=0.22[bl];"
              f"[bl]{draw}[v]")
        r = _run([FF, "-nostdin", "-y", "-hide_banner", "-i", str(ref),
                  "-f", "lavfi", "-i", grad, "-filter_complex", vf, "-map", "[v]",
                  "-frames:v", "1", str(dest)])
    else:
        src = f"gradients=s={w}x{h}:c0=0x{hue:02x}4020:c1=0x103060:x0=0:y0=0:x1={w}:y1={h}:d=1"
        r = _run([FF, "-nostdin", "-y", "-hide_banner", "-f", "lavfi", "-i", src,
                  "-vf", draw, "-frames:v", "1", str(dest)])
    if r.returncode != 0 or not dest.is_file():
        raise RuntimeError((r.stderr or "")[-400:])
    return dest


def make_voice(dest: Path, text: str, speed: float = 1.0) -> Path:
    """按字数造一段有时长的「语音」，让字幕与补末帧能按真实时长对齐。
    语速 speed（0.5–2.0）会按比例缩短/拉长配音时长。"""
    try:
        sp = max(0.5, min(2.0, float(speed or 1.0)))
    except (TypeError, ValueError):
        sp = 1.0
    dur = max(1.0, min(14.0, len(str(text or "")) * 0.16 / sp))
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        dest.unlink()
    except OSError:
        pass
    cmd = [FF, "-nostdin", "-y", "-hide_banner", "-f", "lavfi", "-i",
           f"sine=frequency=220:duration={dur:.2f}:sample_rate=44100",
           "-af", f"volume=0.18,afade=t=in:d=0.2,afade=t=out:st={max(0.1, dur - 0.3):.2f}:d=0.3,"
                  f"tremolo=f=4:d=0.3",
           "-c:a", "libmp3lame", "-b:a", "96k", str(dest)]
    r = _run(cmd, timeout=60)
    if r.returncode != 0 or not dest.is_file():
        raise RuntimeError(f"rc={r.returncode} file={dest.is_file()} err={(r.stderr or '')[-300:]}")
    return dest


def make_bgm(dest: Path, style: str = "calm", dur: float = 12.0) -> Path:
    """内置免版权 BGM 素材：几组正弦和弦叠成循环底乐，本地免费生成不花额度。"""
    tones = {
        "calm": [(220, 0.15), (330, 0.11), (440, 0.07)],
        "upbeat": [(262, 0.15), (330, 0.12), (392, 0.11), (523, 0.07)],
        "ambient": [(196, 0.14), (294, 0.10), (392, 0.06)],
        "warm": [(247, 0.14), (311, 0.10), (370, 0.08), (494, 0.05)],
    }.get(style, [(220, 0.15), (330, 0.11), (440, 0.07)])
    dest.parent.mkdir(parents=True, exist_ok=True)
    d = max(4.0, min(30.0, float(dur or 12.0)))
    cmd = [FF, "-nostdin", "-y", "-hide_banner"]
    parts = []
    for i, (freq, vol) in enumerate(tones):
        cmd += ["-f", "lavfi", "-i", f"sine=frequency={freq}:duration={d:.2f}:sample_rate=44100"]
        parts.append(f"[{i}:a]volume={vol}[t{i}]")
    mix = "".join(f"[t{i}]" for i in range(len(tones)))
    filt = ";".join(parts) + f";{mix}amix=inputs={len(tones)}:normalize=0," \
           f"tremolo=f=1.5:d=0.25,afade=t=in:d=0.5,afade=t=out:st={max(0.5, d - 0.8):.2f}:d=0.8,volume=0.9[a]"
    cmd += ["-filter_complex", filt, "-map", "[a]", "-c:a", "libmp3lame", "-b:a", "128k", str(dest)]
    r = _run(cmd, timeout=120)
    if r.returncode != 0 or not dest.is_file():
        raise RuntimeError((r.stderr or "")[-400:])
    return dest


def make_sfx(dest: Path, kind: str = "ding") -> Path:
    """内置音效素材：提示音 / 转场嗖声 / 弹跳声（合成的演示音效）。"""
    freq, dur, extra = {
        "ding": (880, 0.8, "volume=0.25"),
        "pop": (420, 0.35, "volume=0.3"),
        "whoosh": (260, 1.0, "volume=0.28,highpass=f=200"),
        "boom": (110, 1.2, "volume=0.35"),
    }.get(kind, (880, 0.8, "volume=0.25"))
    dest.parent.mkdir(parents=True, exist_ok=True)
    fade = f"afade=t=in:d=0.05,afade=t=out:st={max(0.05, dur - min(0.4, dur * 0.5)):.2f}:d={min(0.4, dur * 0.5):.2f}"
    r = _run([FF, "-nostdin", "-y", "-hide_banner", "-f", "lavfi", "-i",
              f"sine=frequency={freq}:duration={dur:.2f}:sample_rate=44100",
              "-af", f"{extra},{fade}", "-c:a", "libmp3lame", "-b:a", "128k", str(dest)])
    if r.returncode != 0 or not dest.is_file():
        raise RuntimeError((r.stderr or "")[-400:])
    return dest


def make_video(dest: Path, w: int, h: int, dur: float, tag: str,
               first: Path | None = None, last: Path | None = None) -> Path:
    """有首帧就推镜，有尾帧就交叉淡化——参数透传肉眼可验。"""
    dur = max(1.0, float(dur))
    head = [FF, "-nostdin", "-y", "-hide_banner"]
    outopts = ["-r", "24", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast",
               "-crf", "28", "-movflags", "+faststart", "-t", f"{dur:.2f}"]
    draw = (f"drawtext=fontfile='{_font()}':text='{_label(tag)}':"
            f"fontsize={max(16, h // 22)}:fontcolor=white@0.9:box=1:boxcolor=black@0.35:"
            f"boxborderw=8:x=24:y=24")
    dest.parent.mkdir(parents=True, exist_ok=True)

    if first and last and first.is_file() and last.is_file():
        frames = []
        for i, p in enumerate((first, last)):
            frames.append(f"[{i}:v]scale={w}:{h}:force_original_aspect_ratio=increase,"
                          f"crop={w}:{h},setsar=1,fps=24[f{i}]")
        fc = ";".join(frames + [
            f"[f0][f1]xfade=transition=fade:duration={max(0.8, dur * 0.5):.2f}:"
            f"offset={max(0.1, dur * 0.45):.2f},{draw}[v]"])
        cmd = head + ["-loop", "1", "-t", f"{dur:.2f}", "-i", str(first),
                      "-loop", "1", "-t", f"{dur:.2f}", "-i", str(last),
                      "-filter_complex", fc, "-map", "[v]"] + outopts + [str(dest)]
    elif first and first.is_file():
        cmd = head + ["-loop", "1", "-t", f"{dur:.2f}", "-i", str(first),
                      "-vf", f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
                             f"zoompan=z='min(zoom+0.0007,1.12)':d={int(dur * 24)}:s={w}x{h},"
                             f"setsar=1,{draw}"] + outopts + [str(dest)]
    else:
        cmd = head + ["-f", "lavfi", "-i", f"color=c=0x14203a:s={w}x{h}:d={dur:.2f}",
                      "-vf", f"setsar=1,{draw}"] + outopts + [str(dest)]

    r = _run(cmd, timeout=300)
    if r.returncode != 0 or not dest.is_file():
        raise RuntimeError((r.stderr or "")[-500:])
    return dest
