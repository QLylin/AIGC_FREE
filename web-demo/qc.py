"""成片质检（P14）：用 ffmpeg 客观分析每个镜头的黑屏 / 长时间静止 / 无声 / 音画时长，
再结合分镜信息给出可执行的修复建议。只读分析，不改动任何素材。"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import media

FF = media.FFMPEG
_ISSUE_LEVEL = {"error": 20, "warn": 8, "info": 0}


def _run(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    # 与 media/free_media 共用全局串行锁，避免并发 ffmpeg 抢句柄导致偶发 rc=5
    with media.FFMPEG_LOCK:
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout)


def analyze_video(path: Path) -> dict:
    """分析单个视频：分辨率/帧率/时长，黑屏区间，静止区间（freezedetect）。"""
    out = {"file": path.name, "duration": 0.0, "width": 0, "height": 0, "fps": 0.0,
           "black_seconds": 0.0, "freeze_seconds": 0.0, "issues": []}
    try:
        info = media.probe(path)
        out.update(duration=round(float(info.get("duration") or 0), 2),
                   width=int(info.get("width") or 0), height=int(info.get("height") or 0),
                   fps=round(float(info.get("fps") or 0), 1))
    except Exception as exc:  # noqa: BLE001
        out["issues"].append({"level": "error", "code": "probe_failed",
                              "message": f"视频无法读取：{exc}"})
        return out
    try:
        r = _run([FF, "-nostdin", "-hide_banner", "-i", str(path), "-an",
                  "-vf", "blackdetect=d=0.6:pix_th=0.12,freezedetect=n=-50dB:d=1.2",
                  "-f", "null", "-"], timeout=45)
        err = (r.stderr or "") + "\n" + (r.stdout or "")
        black = [float(x) for x in re.findall(r"black_duration:\s*([\d.]+)", err)]
        freeze = [float(x) for x in re.findall(r"freeze_duration:\s*([\d.]+)", err)]
        # freezedetect 在静止持续到片尾时只输出 freeze_start 不输出 freeze_end/duration，
        # 这类「整段静止」单独按剩余时长补算，否则会被漏掉。
        f_starts = [float(x) for x in re.findall(r"freeze_start:\s*([\d.]+)", err)]
        f_ends = [float(x) for x in re.findall(r"freeze_end:\s*([\d.]+)", err)]
        if f_starts:
            covered = []
            for s0 in f_starts:
                e0 = next((e for e in sorted(f_ends) if e > s0 + 0.01), None)
                if e0 is None:
                    total_d = float(out.get("duration") or 0) or 0.0
                    if total_d > s0 + 0.01:
                        covered.append(total_d - s0)
            if covered:
                freeze.append(max(covered))
        out["black_seconds"] = round(sum(black), 2)
        out["freeze_seconds"] = round(min(float(out.get("duration") or sum(freeze) or 0) or sum(freeze), sum(freeze)), 2)
    except Exception as exc:  # noqa: BLE001
        out["issues"].append({"level": "warn", "code": "detect_failed",
                              "message": f"画面检测未完成：{exc}"})
    dur = out["duration"] or 0.0
    is_black = out["black_seconds"] >= 0.8 or (dur > 0 and out["black_seconds"] / dur >= 0.35)
    if is_black:
        out["issues"].append({"level": "error", "code": "black_screen",
                              "message": f"检测到黑屏约 {out['black_seconds']:.1f}s"})
    if not is_black and (out["freeze_seconds"] >= 1.5 or (dur >= 2 and out["freeze_seconds"] / dur >= 0.6)):
        out["issues"].append({"level": "warn", "code": "frozen",
                              "message": f"画面长时间静止约 {out['freeze_seconds']:.1f}s，像一张静态图"})
    if out["width"] and out["width"] < 480:
        out["issues"].append({"level": "warn", "code": "low_res",
                              "message": f"分辨率偏低（{out['width']}×{out['height']}）"})
    if out["fps"] and out["fps"] < 12:
        out["issues"].append({"level": "warn", "code": "low_fps",
                              "message": f"帧率偏低（{out['fps']}fps）"})
    if dur and dur < 1.0:
        out["issues"].append({"level": "warn", "code": "too_short",
                              "message": f"镜头过短（{dur:.1f}s）"})
    return out


def analyze_audio(path: Path) -> dict:
    """分析配音/音轨：时长、平均/峰值音量（volumedetect）、静音占比。"""
    out = {"file": path.name, "duration": 0.0, "mean_volume": None, "max_volume": None,
           "silence_seconds": 0.0, "issues": []}
    try:
        info = media.probe(path)
        out["duration"] = round(float(info.get("duration") or 0), 2)
    except Exception:
        try:
            out["duration"] = round(media.duration_of(path, 0.0), 2)
        except Exception:  # noqa: BLE001
            pass
    try:
        r = _run([FF, "-nostdin", "-hide_banner", "-i", str(path), "-vn",
                  "-af", "volumedetect,silencedetect=n=-45dB:d=0.8", "-f", "null", "-"], timeout=45)
        err = (r.stderr or "") + "\n" + (r.stdout or "")
        m = re.search(r"mean_volume:\s*(-?[\d.]+)\s*dB", err)
        if m:
            out["mean_volume"] = round(float(m.group(1)), 1)
        m = re.search(r"max_volume:\s*(-?[\d.]+)\s*dB", err)
        if m:
            out["max_volume"] = round(float(m.group(1)), 1)
        sil = [float(x) for x in re.findall(r"silence_duration:\s*([\d.]+)", err)]
        out["silence_seconds"] = round(sum(sil), 2)
    except Exception as exc:  # noqa: BLE001
        out["issues"].append({"level": "warn", "code": "detect_failed",
                              "message": f"音频检测未完成：{exc}"})
    mean = out["mean_volume"]
    dur = out["duration"] or 0.0
    if mean is not None and mean < -42:
        out["issues"].append({"level": "error", "code": "audio_silent",
                              "message": f"配音几乎无声（平均 {mean} dB）"})
    elif dur > 1.5 and out["silence_seconds"] >= dur * 0.65:
        out["issues"].append({"level": "warn", "code": "audio_mostly_silent",
                              "message": f"配音大部分是静音（静音 {out['silence_seconds']:.1f}s / {dur:.1f}s）"})
    if out["max_volume"] is not None and out["max_volume"] >= -0.1:
        out["issues"].append({"level": "info", "code": "audio_clipping",
                              "message": "音量接近 0 dB，有削波风险，可略降旁白音量"})
    return out


def _merge_issues(*groups) -> list[dict]:
    out: list[dict] = []
    seen = set()
    for g in groups:
        for x in g or []:
            key = (x.get("level"), x.get("code"), x.get("message"))
            if key in seen:
                continue
            seen.add(key)
            out.append(x)
    return out


def analyze_session(d: Path, meta: dict | None = None, scan: dict | None = None,
                    scenes_meta: dict | None = None) -> dict:
    """分析整个会话：逐幕画面/配音/镜头 + 成片（如存在）。"""
    meta = meta or {}
    scan = scan or {}
    scenes_meta = scenes_meta or (meta.get("scene") or {})
    audios = scan.get("audios") or {}
    videos = scan.get("videos") or {}
    images = scan.get("images") or {}
    refs = scan.get("refs") or {}
    parts = scan.get("parts") or {}
    idxs = sorted({int(k) for k in [*audios.keys(), *videos.keys(), *images.keys()] if str(k).isdigit()})
    scene_rows: list[dict] = []
    errors = warns = infos = 0
    for idx in idxs:
        key = str(idx)
        s_meta = (scenes_meta.get(key) or {}) if isinstance(scenes_meta, dict) else {}
        narration = str(s_meta.get("narration") or "").strip()
        role = str(s_meta.get("role") or "").strip()
        row: dict = {"index": idx, "has_image": key in images, "has_audio": key in audios,
                     "has_video": key in videos, "issues": [], "actions": []}
        iss: list[dict] = []
        # 视频（多段延长时逐段检测后汇总）
        if key in videos:
            files = [Path(d / p.get("name", "")) for p in (parts.get(key) or [])] or [Path(d / videos[key]["name"])]
            files = [p for p in files if p.is_file() and p.name]
            vids = [analyze_video(p) for p in files]
            total = sum(v["duration"] for v in vids)
            row["video"] = {"duration": round(total, 2), "parts": len(vids),
                            "width": vids[0]["width"] if vids else 0,
                            "height": vids[0]["height"] if vids else 0,
                            "fps": vids[0]["fps"] if vids else 0,
                            "black_seconds": round(sum(v["black_seconds"] for v in vids), 2),
                            "freeze_seconds": round(sum(v["freeze_seconds"] for v in vids), 2)}
            for v in vids:
                iss.extend(v["issues"])
        # 配音（独立音轨）
        if key in audios:
            ap = d / audios[key]["name"]
            if ap.is_file():
                aud = analyze_audio(ap)
                row["audio"] = {"duration": aud["duration"], "mean_volume": aud["mean_volume"],
                                "max_volume": aud["max_volume"], "silence_seconds": aud["silence_seconds"]}
                iss.extend(aud["issues"])
                vdur = (row.get("video") or {}).get("duration") or 0.0
                if vdur and aud["duration"] and vdur + 0.5 < aud["duration"]:
                    iss.append({"level": "warn", "code": "video_short",
                                "message": f"画面 {vdur:.1f}s 短于旁白 {aud['duration']:.1f}s（合成时会末帧补足，建议延长镜头）"})
                if vdur and aud["duration"] and aud["duration"] > vdur + 2.5:
                    iss.append({"level": "info", "code": "audio_long",
                                "message": f"旁白比画面长约 {aud['duration'] - vdur:.1f}s，可考虑拆句或延长镜头"})
        elif narration and key in videos:
            iss.append({"level": "info", "code": "missing_audio",
                        "message": "这一幕有旁白文案但还没合成配音"})
        if key not in images and key in videos:
            iss.append({"level": "warn", "code": "missing_image",
                        "message": "缺少首帧图（不影响已生成镜头）"})
        if key not in videos:
            iss.append({"level": "info", "code": "missing_video",
                        "message": "这一幕还没有生成镜头"})
        # 角色一致性检查：有角色名但没绑定形象参考图
        scene_ref = refs.get("s" + key) or (refs.get("main") if role else None)
        if role and not scene_ref:
            iss.append({"level": "warn", "code": "role_no_ref",
                        "message": f"角色「{role}」未绑定形象参考图，跨镜头容易变脸"})
        if not str(s_meta.get("image_prompt") or "").strip() and key in images:
            iss.append({"level": "info", "code": "no_prompt",
                        "message": "这一幕缺少画面提示词记录"})
        iss = _merge_issues(iss)
        codes = {x["code"] for x in iss}
        if codes & {"black_screen", "frozen", "low_res", "low_fps", "too_short", "probe_failed"}:
            row["actions"].append({"act": "video", "label": "重做镜头"})
        if codes & {"audio_silent", "audio_mostly_silent"}:
            row["actions"].append({"act": "audio", "label": "重做配音"})
        if "role_no_ref" in codes:
            row["actions"].append({"act": "ref", "label": "去绑角色参考图"})
        if "video_short" in codes:
            row["actions"].append({"act": "extend", "label": "延长镜头"})
        row["issues"] = iss
        for x in iss:
            if x["level"] == "error":
                errors += 1
            elif x["level"] == "warn":
                warns += 1
            else:
                infos += 1
        row["status"] = "error" if any(x["level"] == "error" for x in iss) else (
            "warn" if any(x["level"] == "warn" for x in iss) else ("ok" if key in videos else "idle"))
        scene_rows.append(row)

    final_row = None
    fin = scan.get("final")
    if fin and (d / fin["name"]).is_file():
        v = analyze_video(d / fin["name"])
        a = analyze_audio(d / fin["name"])
        f_iss = _merge_issues(v["issues"], [x for x in a["issues"] if x["code"] != "audio_silent" or v["duration"] <= 0])
        final_row = {"file": fin["name"], "duration": v["duration"], "width": v["width"],
                     "height": v["height"], "fps": v["fps"], "mean_volume": a["mean_volume"],
                     "black_seconds": v["black_seconds"], "freeze_seconds": v["freeze_seconds"],
                     "issues": f_iss}
        for x in f_iss:
            if x["level"] == "error":
                errors += 1
            elif x["level"] == "warn":
                warns += 1

    score = max(0, min(100, 100 - errors * 20 - warns * 8 - min(infos, 5)))
    if not idxs and not final_row:
        grade, msg = "N/A", "当前会话还没有可检查的素材，先完成方案与生成再来质检。"
    elif score >= 90:
        grade, msg = "A", "整体质量良好，未发现明显硬伤。"
    elif score >= 75:
        grade, msg = "B", "基本可用，有少量可优化项（见各幕提示）。"
    elif score >= 60:
        grade, msg = "C", "存在影响观感的问题，建议按提示重做问题幕。"
    else:
        grade, msg = "D", "问题较多，建议先修复标红镜头再合成成片。"
    suggestions: list[str] = []
    all_codes = {x["code"] for r in scene_rows for x in r["issues"]}
    if "black_screen" in all_codes:
        suggestions.append("黑屏镜头：优先重做该幕镜头，或检查首帧是否本身就是黑图。")
    if "frozen" in all_codes:
        suggestions.append("静止镜头：改用更强的运镜/动作描述，或重做镜头换一个种子。")
    if "audio_silent" in all_codes or "audio_mostly_silent" in all_codes:
        suggestions.append("配音异常：检查旁白文案与音色配置后重做配音。")
    if "video_short" in all_codes:
        suggestions.append("音画时长不匹配：对短镜头点「延长」，或重做更长的镜头。")
    if "role_no_ref" in all_codes:
        suggestions.append("角色一致性：先给角色绑定形象参考图，再重做相关镜头。")
    if "missing_video" in all_codes:
        suggestions.append("还有未生成镜头的幕，可点「全部生成」补齐。")
    return {"ok": True, "session_id": d.name, "score": score, "grade": grade, "message": msg,
            "checked_at": __import__("time").time(),
            "scenes": scene_rows, "final": final_row,
            "summary": {"scenes": len(scene_rows), "videos": len(videos), "audios": len(audios),
                        "errors": errors, "warns": warns, "infos": infos},
            "suggestions": suggestions}
