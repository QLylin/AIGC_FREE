"""本地持久数据备份 / 恢复（内测最小集）。

备份范围：资产库 _assets、角色 _roles、分享 _shares、画布模板 _canvas_templates，
以及任务记录 .jobs.json、上传额度 .quotas.json。
云端项目/记录由 WorkBuddy Cloud 托管，不在本脚本范围内。

用法：
  python ops_backup.py backup [--work-dir DIR] [--out DIR]
  python ops_backup.py list   [--out DIR]
  python ops_backup.py restore <archive.tar.gz> --yes [--work-dir DIR]
"""
from __future__ import annotations

import argparse
import os
import sys
import tarfile
import time
from pathlib import Path

ROOT = Path(__file__).parent
DATA_DIRS = ["_assets", "_roles", "_shares", "_canvas_templates"]
DATA_FILES = [".jobs.json", ".quotas.json"]


def _work_dir(arg: str | None = None) -> Path:
    return Path(arg) if arg else Path(os.environ.get("WORK_DIR", str(ROOT / "work")))


def backup(work: Path, out: Path) -> Path:
    work = Path(work)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = out / f"aigc-backup-{stamp}.tar.gz"
    tmp = out / f".backup-{os.getpid()}.tmp"
    count = 0
    with tarfile.open(tmp, "w:gz") as tf:
        for name in DATA_DIRS:
            p = work / name
            if p.is_dir():
                tf.add(p, arcname=name)
                count += 1
        for name in DATA_FILES:
            p = work / name
            if p.is_file():
                tf.add(p, arcname=name)
                count += 1
    tmp.replace(dest)
    print(f"已备份 {count} 项到 {dest}")
    return dest


def list_backups(out: Path) -> list[Path]:
    out = Path(out)
    if not out.is_dir():
        return []
    items = sorted(out.glob("aigc-backup-*.tar.gz"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in items:
        mb = p.stat().st_size / 1048576.0
        print(f"{p.name}  {mb:.2f} MB  {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(p.stat().st_mtime))}")
    return items


def restore(archive: Path, work: Path, yes: bool = False) -> int:
    archive = Path(archive)
    if not archive.is_file():
        raise SystemExit(f"备份文件不存在：{archive}")
    if not yes:
        raise SystemExit("恢复会覆盖同名数据文件，确认请加 --yes")
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    allowed = set(DATA_DIRS) | set(DATA_FILES)
    restored = 0
    with tarfile.open(archive, "r:gz") as tf:
        members = tf.getmembers()
        for m in members:
            raw_name = m.name.replace("\\", "/")
            parts = [p for p in raw_name.split("/") if p not in ("", ".")]
            if (raw_name.startswith("/") or any(p == ".." for p in parts)
                    or not parts or parts[0] not in allowed):
                raise SystemExit(f"备份包含非法路径，已中止：{m.name}")
        for m in members:
            try:
                tf.extract(m, work, filter="data")
            except TypeError:  # Python < 3.12 不支持 filter 参数
                tf.extract(m, work)
            restored += 1
    print(f"已从 {archive} 恢复 {restored} 个条目到 {work}")
    return restored


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="智绘工坊本地数据备份/恢复")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("backup", "list"):
        sp = sub.add_parser(name)
        sp.add_argument("--work-dir", default="")
        sp.add_argument("--out", default="")
    rp = sub.add_parser("restore")
    rp.add_argument("archive")
    rp.add_argument("--yes", action="store_true")
    rp.add_argument("--work-dir", default="")
    args = ap.parse_args(argv)
    work = _work_dir(getattr(args, "work_dir", "") or None)
    out = Path(getattr(args, "out", "") or os.environ.get("AIGC_BACKUP_DIR") or (work / "_backups"))
    if args.cmd == "backup":
        backup(work, out)
    elif args.cmd == "list":
        list_backups(out)
    elif args.cmd == "restore":
        restore(Path(args.archive), work, yes=args.yes)
    return 0


if __name__ == "__main__":
    sys.exit(main())
