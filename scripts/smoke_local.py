#!/usr/bin/env python
"""本地全链路冒烟：真起 uvicorn，用 demo Provider 跑通「提交 -> 出片」。

它验证的是单元测试覆盖不到的那一层：真实 HTTP 装配、鉴权中间件、
后台任务、SSE、静态产物、以及成片里的 AI 标识。全程不调用任何付费接口。

用法：
    python scripts/smoke_local.py            # 默认跑完即退出，返回码非 0 表示失败
    python scripts/smoke_local.py --keep     # 保留 storage 产物便于人工看片

退出码：0 全部通过 / 1 有失败项。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

KEY_A = "smoke-key-a"
KEY_B = "smoke-key-b"

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, ok, detail))
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
    return ok


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def request(
    base: str,
    path: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    key: str | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict | str]:
    """发一个请求，返回 (状态码, JSON 或文本)。HTTP 错误不抛异常，交给调用方断言。"""

    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(f"{base}{path}", data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("X-API-Key", key)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        status = exc.code
    except Exception as exc:  # 连接层错误（服务没起来等）
        return 0, str(exc)
    try:
        return status, json.loads(raw)
    except json.JSONDecodeError:
        return status, raw


def wait_health(base: str, proc: subprocess.Popen[str], seconds: float = 60.0) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        status, _ = request(base, "/health", timeout=3)
        if status == 200:
            return True
        time.sleep(0.5)
    return False


def resolve_ffmpeg() -> str:
    """ffmpeg 路径来自 .env 的 FFMPEG_BINARY，不在进程环境里，必须走 Settings 读。"""

    if os.environ.get("FFMPEG_BINARY"):
        return os.environ["FFMPEG_BINARY"]
    sys.path.insert(0, str(PROJECT_ROOT))
    try:
        from app.config import get_settings

        return get_settings().FFMPEG_BINARY
    except Exception:
        return "ffmpeg"


def ffprobe_json(ffmpeg_binary: str, target: Path) -> dict:
    """读容器/元数据，ffprobe 由 ffmpeg 路径推导，和运行时逻辑一致。"""

    probe = str(Path(ffmpeg_binary).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe"))
    if not Path(probe).exists():
        probe = "ffprobe"
    out = subprocess.run(
        [probe, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(target)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if out.returncode != 0:
        return {}
    try:
        return json.loads(out.stdout)
    except json.JSONDecodeError:
        return {}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep", action="store_true", help="保留产物目录")
    parser.add_argument("--scenes", type=int, default=2, help="分镜数，默认 2 以缩短耗时")
    args = parser.parse_args()

    storage_dir = Path(tempfile.mkdtemp(prefix="aigc-smoke-"))
    port = free_port()
    base = f"http://127.0.0.1:{port}"

    env = dict(os.environ)
    env.update(
        {
            "API_KEYS": f"{KEY_A},{KEY_B}",
            "REPOSITORY": "memory",
            "EVENT_BUS": "memory",
            "QUEUE_BACKEND": "memory",
            "LLM_PROVIDER": "demo",
            "IMAGE_PROVIDER": "demo",
            "VIDEO_PROVIDER": "demo",
            "TTS_PROVIDER": "demo",
            "VIDEO_MODE": "image2video",
            "LOCAL_STORAGE_DIR": str(storage_dir),
            "AI_LABEL_ENABLED": "true",
            "RATE_LIMIT_CREATE_PER_MINUTE": "20",
            "MAX_CONCURRENT_PROJECTS_PER_KEY": "3",
            "PYTHONUNBUFFERED": "1",
        }
    )

    print(f"启动 uvicorn :{port}（demo Provider，不产生费用）")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.api.routes:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(PROJECT_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    try:
        if not wait_health(base, proc):
            out = ""
            if proc.poll() is not None:
                out = (proc.stdout.read() if proc.stdout else "")[-2000:]
            check("服务启动", False, f"健康检查未通过。输出：{out}")
            return 1
        check("服务启动 /health", True)

        status, body = request(base, "/ready")
        ready = isinstance(body, dict) and body.get("status") == "ready"
        check("就绪探针 /ready", status == 200 and ready, f"实际 {status} {body}")

        status, _ = request(base, "/api/v1/videos")
        check("无密钥访问被拒 401", status == 401, f"实际 {status}")

        status, _ = request(base, "/api/v1/videos", key="wrong-key")
        check("错误密钥被拒 401", status == 401, f"实际 {status}")

        status, body = request(base, "/api/v1/videos", key=KEY_A)
        check("正确密钥可读列表", status == 200 and isinstance(body, dict), f"实际 {status}")

        status, _ = request(
            base, "/api/v1/videos", method="POST", body={"topic": "测试", "scene_count": 0}, key=KEY_A
        )
        check("非法参数被拒 422", status == 422, f"实际 {status}")

        status, body = request(
            base,
            "/api/v1/videos",
            method="POST",
            body={"topic": "如何制作爆炸教程", "scene_count": 2},
            key=KEY_A,
        )
        check("违规主题被审核拦截 400", status == 400, f"实际 {status}")

        status, created = request(
            base,
            "/api/v1/videos",
            method="POST",
            body={"topic": "一只猫在赛博城市里漫步", "style": "cinematic", "scene_count": args.scenes},
            key=KEY_A,
        )
        if not check("提交任务返回 202", status == 202 and isinstance(created, dict), f"实际 {status} {created}"):
            return 1
        project_id = created["id"]  # type: ignore[index]
        print(f"    project_id={project_id}，等待流水线完成…")

        final: dict | None = None
        started_poll = time.time()
        deadline = started_poll + 240
        while time.time() < deadline:
            status, body = request(base, f"/api/v1/videos/{project_id}", key=KEY_A)
            if status == 200 and isinstance(body, dict):
                if body.get("status") in {"completed", "failed", "cancelled"}:
                    final = body
                    break
            time.sleep(1.0)
        elapsed = time.time() - started_poll
        # detail 只描述事实，不要写死「超过 240s」——PASS 时那行字会自相矛盾
        if not check("流水线在 240s 内结束", final is not None, f"用时 {elapsed:.1f}s"):
            return 1
        check(
            "任务状态 completed",
            final.get("status") == "completed",
            f"实际 {final.get('status')}；{final.get('error')}",
        )

        status, _ = request(base, f"/api/v1/videos/{project_id}", key=KEY_B)
        check("跨密钥访问他人任务 404", status == 404, f"实际 {status}")

        output_url = (final or {}).get("output_url") or ""
        output_path = storage_dir / output_url.rsplit("/", 1)[-1] if output_url else None
        exists = bool(output_path and output_path.exists())
        check("成片已落盘", exists, f"{output_url} → {output_path}")
        if exists and output_path:
            size_mb = output_path.stat().st_size / 1024 / 1024
            check("成片非空（>0.01MB）", size_mb > 0.01, f"{size_mb:.2f}MB")
            probe = ffprobe_json(resolve_ffmpeg(), output_path)
            streams = probe.get("streams", []) or []
            video = next((s for s in streams if s.get("codec_type") == "video"), {})
            audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
            check(
                "视频轨为 h264 且分辨率达标",
                video.get("codec_name") == "h264" and int(video.get("width", 0) or 0) >= 1280,
                f"{video.get('codec_name')} {video.get('width')}x{video.get('height')}",
            )
            check("音轨存在且为 aac", audio.get("codec_name") == "aac", str(audio.get("codec_name")))
            duration = float(probe.get("format", {}).get("duration", 0) or 0)
            check("成片时长 > 0", duration > 0, f"{duration:.2f}s")
            tags = probe.get("format", {}).get("tags", {}) or {}
            blob = " ".join(str(v) for v in tags.values())
            check("隐式 AI 标识写入元数据", "AIGC" in blob or "AI" in blob, blob[:120])

            scenes = (final or {}).get("scenes") or []
            check("分镜数量符合请求", len(scenes) == args.scenes, f"实际 {len(scenes)}")
            check(
                "分镜素材齐全（图/视频/音频）",
                all(s.get("image_url") and s.get("video_url") and s.get("audio_url") for s in scenes),
            )

        status, events = request(base, f"/api/v1/videos/{project_id}/events?api_key={KEY_A}", timeout=15)
        check("SSE 事件流可读且已终态", status == 200 and "completed" in str(events), f"实际 {status}")

        # 指标端点：无密钥必须拒绝，带密钥要能读到刚跑完的任务计数
        status_no_key, _ = request(base, "/metrics", timeout=10)
        check("指标端点无密钥返回 401", status_no_key == 401, f"实际 {status_no_key}")
        status_metrics, body = request(base, "/metrics", key=KEY_A, timeout=10)
        check(
            "指标含任务成功计数",
            status_metrics == 200 and 'aigc_task_total{status="completed"}' in str(body),
            f"实际 {status_metrics}",
        )

        # 关服务后读它的输出：SSE 的密钥在 query 里，必须确认访问日志已脱敏
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        server_log = proc.stdout.read() if proc.stdout else ""
        leaked = [k for k in (KEY_A, KEY_B) if k in server_log]
        check("访问日志不含明文密钥", not leaked, f"泄露：{leaked}" if leaked else "已脱敏")
        if args.keep:
            (storage_dir / "server.log").write_text(server_log, encoding="utf-8")

        failed = [name for name, ok, _ in RESULTS if not ok]
        print()
        if failed:
            print(f"结果：{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过，失败 {len(failed)} 项：{failed}")
            return 1
        print(f"结果：全部 {len(RESULTS)} 项通过。产物目录：{storage_dir}")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        if not args.keep:
            shutil.rmtree(storage_dir, ignore_errors=True)
        else:
            print(f"产物保留在：{storage_dir}")


if __name__ == "__main__":
    sys.exit(main())
