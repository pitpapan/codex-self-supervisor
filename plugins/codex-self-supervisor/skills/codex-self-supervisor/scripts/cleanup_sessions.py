
import argparse
import math
import sys
import time
import uuid

sys.dont_write_bytecode = True
from inspect_thread import codex_home, read_index, rollouts, session_meta


def comma_ids(value):
    try:
        return {str(uuid.UUID(item.strip())) for item in value.split(",")}
    except ValueError as exc:
        raise argparse.ArgumentTypeError("请用逗号分隔完整会话 UUID") from exc


def session_kind(meta):
    source = meta.get("source")
    originator = str(meta.get("originator") or "").casefold()
    if "desktop" in originator or source == "vscode":
        return "desktop"
    if source == "exec" or (source in (None, "cli") and originator == "codex_exec"):
        return "exec"
    if source == "cli":
        return "cli"
    return "unknown"


def file_version(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def clean(home, *, ids, hours, protect, force, apply):
    index = read_index(home, strict=True)
    named = {
        identifier for identifier, row in index.items()
        if isinstance(row.get("thread_name"), str) and row["thread_name"].strip()
    }
    cutoff = time.time() - hours * 3600 if hours is not None else None
    sessions = home / "sessions"
    found = set()
    eligible = 0
    failed = False
    for identifier, path in sorted(rollouts(sessions, ids)):
        found.add(identifier)
        snapshot = path.stat()
        if cutoff is not None and snapshot.st_mtime >= cutoff:
            continue
        meta = session_meta(path)
        if str(meta.get("id", "")).lower() != identifier:
            print(f"SKIP {identifier}：rollout 元数据 ID 无法核对")
            continue
        kind = session_kind(meta)
        if identifier in protect or (identifier in named and not force):
            print(f"PROTECTED {identifier}：白名单或已命名会话")
            continue
        if kind != "exec" and not (ids is not None and (kind == "cli" or (force and kind == "desktop"))):
            if ids is not None:
                print(f"SKIP {identifier}：会话来源不在本次清理范围")
            continue
        eligible += 1
        if not apply:
            print(f"WOULD DELETE {identifier}  {path}")
            continue
        try:
            if (
                file_version(path.stat()) != file_version(snapshot)
                or path.is_symlink()
                or not path.resolve().is_relative_to(sessions.resolve())
            ):
                print(f"SKIP {identifier}：会话已变化，保留文件", file=sys.stderr)
                failed = True
                continue
            path.unlink()
            print(f"DELETED {identifier}  {path}")
        except OSError as exc:
            print(f"FAILED {identifier}：{exc}", file=sys.stderr)
            failed = True
    for identifier in sorted((ids or set()) - found):
        print(f"NOT FOUND {identifier}")
    print(f'{"APPLY" if apply else "DRY RUN"}：{eligible} 个候选')
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description="预览或清理本地 Codex 的中间 CLI rollout")
    select = parser.add_mutually_exclusive_group(required=True)
    select.add_argument("--ids", type=comma_ids, metavar="ID1,ID2")
    select.add_argument("--older-than-hours", type=float)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="默认行为")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--protect-ids", type=comma_ids, default=set(), metavar="ID1,ID2")
    parser.add_argument("--force", action="store_true", help="仅用于 --ids，允许清理指名的桌面或已命名会话")
    args = parser.parse_args()
    hours = args.older_than_hours
    if hours is not None and (not math.isfinite(hours) or hours <= 0):
        parser.error("--older-than-hours 必须是大于 0 的有限数")
    if args.force and args.ids is None:
        parser.error("--force 只能与 --ids 一起使用")
    try:
        return clean(
            codex_home(), ids=args.ids, hours=hours, protect=args.protect_ids,
            force=args.force, apply=args.apply,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"会话清理失败：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
