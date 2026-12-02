
import argparse
from collections import deque
import json
import os
from pathlib import Path
import re
import sys
import uuid


ROLLOUT_NAME = re.compile(
    r"rollout-.+-(?P<id>[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})\.jsonl",
    re.IGNORECASE,
)
USER_CONTEXT_PREFIXES = ("# AGENTS.md instructions", "<environment_context>", "<user_instructions>")


def codex_home():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()


def read_index(home, *, strict=False):
    index = home / "session_index.jsonl"
    try:
        stream = index.open(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    rows = {}
    with stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
                identifier = str(uuid.UUID(entry["id"]))
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                if strict:
                    raise ValueError(f"{index.name} 第 {line_number} 行无法验证会话保护") from exc
                continue
            rows[identifier] = entry
    return rows


def rollouts(directory, ids=None):
    if not directory.is_dir():
        return
    root = directory.resolve()
    for path in directory.rglob("rollout-*.jsonl"):
        match = ROLLOUT_NAME.fullmatch(path.name)
        if not match:
            continue
        identifier = match["id"].lower()
        if ids is not None and identifier not in ids:
            continue
        if not path.is_symlink() and path.is_file() and path.resolve().is_relative_to(root):
            yield identifier, path


def read_record(line):
    try:
        record = json.loads(line)
    except ValueError:
        return {}
    return record if isinstance(record, dict) else {}


def session_meta(path):
    with path.open(encoding="utf-8-sig") as file:
        record = read_record(file.readline())
    payload = record.get("payload")
    return payload if record.get("type") == "session_meta" and isinstance(payload, dict) else {}


def find_session(home, session_id, name_fragment):
    ids = {session_id} if session_id else None
    index = {}
    if name_fragment:
        index = read_index(home)
        ids = {
            identifier for identifier, row in index.items()
            if isinstance(row.get("thread_name"), str)
            and name_fragment.casefold() in row["thread_name"].casefold()
        }
    candidates = [
        (identifier, path)
        for directory in (home / "archived_sessions", home / "sessions")
        for identifier, path in rollouts(directory, ids)
    ]
    if not candidates:
        raise ValueError("找不到匹配的会话 rollout")
    return max(
        candidates,
        key=lambda item: (
            str(index.get(item[0], {}).get("updated_at") or ""), item[1].stat().st_mtime,
        ),
    )


def progress_message(record):
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return None
    if record.get("type") == "response_item" and payload.get("type") == "message":
        role = payload.get("role")
        blocks = payload.get("content")
        if role not in ("user", "assistant") or not isinstance(blocks, list):
            return None
        text = "\n".join(
            block["text"] for block in blocks
            if isinstance(block, dict) and block.get("type") in ("input_text", "output_text", "text")
            and isinstance(block.get("text"), str)
        )
    elif record.get("type") == "event_msg":
        role = {"user_message": "user", "agent_message": "assistant"}.get(payload.get("type"))
        text = payload.get("message")
        if not role or not isinstance(text, str):
            return None
    else:
        return None

    text = text.strip()
    if not text or (role == "user" and text.startswith(USER_CONTEXT_PREFIXES)):
        return None
    excerpt = " ".join(text.split())
    if len(excerpt) > 600:
        excerpt = excerpt[:600] + "…"
    return role, excerpt


def read_progress(path, limit):
    messages = deque(maxlen=limit)
    total = 0
    with path.open(encoding="utf-8-sig", errors="replace") as stream:
        for total, line in enumerate(stream, 1):
            message = progress_message(read_record(line))
            if message and (not messages or message != messages[-1]):
                messages.append(message)
    return total, messages


def main():
    parser = argparse.ArgumentParser(description="抽读本地 Codex 桌面或 CLI 会话的近期关键消息")
    pick = parser.add_mutually_exclusive_group(required=True)
    pick.add_argument("--session-id", type=uuid.UUID)
    pick.add_argument("--name-contains")
    parser.add_argument("-n", "--limit", type=int, default=8)
    args = parser.parse_args()
    if not 1 <= args.limit <= 100:
        parser.error("--limit 必须在 1 至 100 之间")
    if args.name_contains is not None and not args.name_contains.strip():
        parser.error("--name-contains 不能为空")
    try:
        identifier, path = find_session(
            codex_home(), str(args.session_id) if args.session_id else None, args.name_contains,
        )
        total, messages = read_progress(path, args.limit)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"会话读取失败：{exc}", file=sys.stderr)
        return 2
    print(f"{identifier} | 总行数 {total} | 展示 {len(messages)} 条")
    for role, message in messages:
        print(f"[{role}] {message}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
