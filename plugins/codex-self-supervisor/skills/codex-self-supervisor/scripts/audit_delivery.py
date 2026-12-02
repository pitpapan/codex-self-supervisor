import argparse
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import re
import subprocess
import sys


DEFAULT_MAX_AGENTS_BYTES = 32768
CONFIG_NAME = ".codex-guardrails.json"
REPO_SCAN_SKIP = {".git", "node_modules", "__pycache__", ".venv", "venv", "archive", ".codex-loop-runs"}
CODE_EXTENSIONS = {".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".py"}
TEST_FILE_RE = re.compile(r"(?:^|/)(?:test_[^/]+\.py|[^/]+(?:_test\.py|\.(?:test|spec)\.[cm]?[jt]sx?))$", re.I)
SILENT_CATCH_JS_RE = re.compile(r"catch\s*(?:\([^)]*\))?\s*\{\s*(?://[^\n]*)?\s*\}")
SILENT_EXCEPT_PY_RE = re.compile(r"^\s*except(?:\s+[^:]+)?\s*:\s*(?:pass|\.\.\.)\s*(?:#.*)?$")
SKIP_TEST_RE = re.compile(r"\b(?:it|test|describe)\.skip\s*\(|\bx(?:it|describe|test)\s*\(|@unittest\.skip\b|@pytest\.mark\.skip\b")
ASSERTION_RE = re.compile(r"\b(?:assert\w*|expect)\s*\(|\bassert\s+")


def string_list(value, field):
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise ValueError(f"{field} 必须是非空字符串组成的数组")
    return value


def positive_int(value, field):
    if type(value) is not int or value < 1:
        raise ValueError(f"{field} 必须是正整数")
    return value


def load_config(root):
    path = root / CONFIG_NAME
    try:
        config = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}, None
    if not isinstance(config, dict):
        raise ValueError(f"{CONFIG_NAME} 必须是 JSON 对象")

    for field in ("agentsDocs", "protectedPaths"):
        string_list(config.get(field, []), field)
    hard_limit = positive_int(config.get("maxAgentsBytes", DEFAULT_MAX_AGENTS_BYTES), "maxAgentsBytes")
    if "warnAgentsBytes" in config:
        soft_limit = positive_int(config["warnAgentsBytes"], "warnAgentsBytes")
        if soft_limit >= hard_limit:
            raise ValueError("warnAgentsBytes 必须小于 maxAgentsBytes")

    limits = config.get("maxFileLines")
    if isinstance(limits, dict):
        for pattern, limit in limits.items():
            if not pattern:
                raise ValueError("maxFileLines 的 glob 不能为空")
            positive_int(limit, "maxFileLines")
    elif "maxFileLines" in config:
        positive_int(limits, "maxFileLines")

    rules = config.get("contentRules", [])
    if not isinstance(rules, list):
        raise ValueError("contentRules 必须是数组")
    for rule in rules:
        if not isinstance(rule, dict) or not isinstance(rule.get("glob"), str) or not rule["glob"]:
            raise ValueError("每条 contentRules 必须有非空 glob")
        if "whenContains" in rule and not isinstance(rule["whenContains"], str):
            raise ValueError("whenContains 必须是字符串")
        for pattern in string_list(rule.get("forbidPatterns", []), "forbidPatterns"):
            re.compile(pattern)
        if "maxFileLines" in rule:
            positive_int(rule["maxFileLines"], "contentRules.maxFileLines")

    diff_rules = config.get("diffRules", {})
    if diff_rules is not None:
        if not isinstance(diff_rules, dict):
            raise ValueError("diffRules 必须是 JSON 对象")
        for key in ("maxAddedLines", "warnAddedLines", "maxChangedFiles", "warnChangedFiles"):
            if key in diff_rules:
                positive_int(diff_rules[key], f"diffRules.{key}")
        for key in ("forbidSilentCatch", "warnWeakenedTests"):
            if key in diff_rules and not isinstance(diff_rules[key], bool):
                raise ValueError(f"diffRules.{key} 必须是布尔值")
    return config, path


def lexical_path(root, value):
    path = Path(value)
    return Path(os.path.abspath(root / path))


def relative_label(path, root):
    return path.relative_to(root).as_posix() if path.is_relative_to(root) else path.as_posix()


def new_result(mode, root, config_path):
    return {
        "mode": mode, "workdir": str(root), "config": str(config_path) if config_path else None,
        "documents": [], "files": [], "violations": [], "warnings": [],
    }


def finding(result, channel, code, path, detail):
    result[channel].append({"code": code, "path": path, "detail": detail})


def preflight(root, config, config_path):
    result = new_result("preflight", root, config_path)
    hard_limit = config.get("maxAgentsBytes", DEFAULT_MAX_AGENTS_BYTES)
    soft_limit = config.get("warnAgentsBytes")
    result.update(maxAgentsBytes=hard_limit, warnAgentsBytes=soft_limit)
    documents = dict.fromkeys(["AGENTS.md", *config.get("agentsDocs", [])])
    for name in documents:
        path = lexical_path(root, name)
        label = relative_label(path, root)
        try:
            size = path.stat().st_size
            if not path.is_file():
                raise ValueError(f"{label} 不是文件")
        except FileNotFoundError:
            result["documents"].append({"path": label, "bytes": None})
            if name != "AGENTS.md":
                finding(result, "violations", "missing_document", label, "配置中的指令文档缺失")
            continue
        result["documents"].append({"path": label, "bytes": size})
        if size > hard_limit:
            finding(result, "violations", "agents_bytes_exceeded", label, f"{size} 字节超过上限 {hard_limit}")
        elif soft_limit is not None and size > soft_limit:
            finding(result, "warnings", "agents_bytes_warning", label, f"{size} 字节超过软阈值 {soft_limit}")
    return result


def glob_matches(path, pattern):
    path = os.path.normcase(path).replace("\\", "/")
    pattern = os.path.normcase(pattern).replace("\\", "/")

    def match(parts, rules):
        if not rules:
            return not parts
        if rules[0] == "**":
            return any(match(parts[index:], rules[1:]) for index in range(len(parts) + 1))
        return bool(parts) and fnmatchcase(parts[0], rules[0]) and match(parts[1:], rules[1:])

    return match(path.split("/"), pattern.split("/"))


def path_matches(path, root, patterns):
    for pattern in patterns:
        if any(char in pattern for char in "*?["):
            label = path.as_posix() if Path(pattern).is_absolute() else relative_label(path, root)
            if glob_matches(label, pattern):
                return True
        elif path.is_relative_to(lexical_path(root, pattern)):
            return True
    return False


def run_git(repo_dir, *args):
    return subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo_dir), *args],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )


def discover_git_repos(root, max_depth=2):
    top = run_git(root, "rev-parse", "--show-toplevel")
    if top.returncode == 0:
        git_root = Path(os.fsdecode(top.stdout.rstrip(b"\r\n"))).resolve()
        return [(git_root, root)]

    found = []

    def walk(directory, depth):
        if depth > max_depth:
            return
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for entry in entries:
            if not entry.is_dir() or entry.name in REPO_SCAN_SKIP or entry.name.startswith("."):
                continue
            if (entry / ".git").exists():
                found.append((entry.resolve(), entry.resolve()))
            else:
                walk(entry, depth + 1)

    walk(root, 1)
    return found


def repo_changed_files(git_root, scope_dir):
    status = run_git(scope_dir, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", ".")
    if status.returncode:
        raise ValueError(f"git status 失败（{scope_dir}）：{os.fsdecode(status.stderr).strip()}")

    entries = iter(status.stdout.split(b"\0"))
    for entry in entries:
        if len(entry) < 4:
            continue
        yield str(git_root / os.fsdecode(entry[3:]))
        if any(mark in entry[:2] for mark in (b"R", b"C")):
            source = next(entries)
            if b"R" in entry[:2]:
                yield str(git_root / os.fsdecode(source))


def git_changed_files(root):
    repos = discover_git_repos(root)
    if not repos:
        raise ValueError("工作目录及其子目录均不在 Git 仓库内，请用 --files 传入实际变更清单")
    for git_root, scope_dir in repos:
        yield from repo_changed_files(git_root, scope_dir)


def _decode_utf8(raw):
    return raw.decode("utf-8", errors="replace")


def collect_repo_diff(git_root, scope_dir, root, ignored=None):
    ignored_paths = [p.resolve() for p in (ignored or ())]
    chunks = []
    has_head = run_git(scope_dir, "rev-parse", "--verify", "HEAD").returncode == 0
    if has_head:
        diff = run_git(scope_dir, "diff", "--no-color", "--unified=3", "HEAD", "--", ".")
        if diff.returncode == 0 and diff.stdout:
            chunks.append(_decode_utf8(diff.stdout))
    else:
        for extra in (("--cached",), ()):
            diff = run_git(scope_dir, "diff", "--no-color", "--unified=3", *extra, "--", ".")
            if diff.returncode == 0 and diff.stdout:
                chunks.append(_decode_utf8(diff.stdout))

    untracked = run_git(scope_dir, "ls-files", "--others", "--exclude-standard", "-z", "--", ".")
    if untracked.returncode == 0 and untracked.stdout:
        for rel_bytes in untracked.stdout.split(b"\0"):
            if not rel_bytes:
                continue
            rel = os.fsdecode(rel_bytes)
            full = (scope_dir / rel).resolve()
            if not full.is_file():
                continue
            if any(full.is_relative_to(base) for base in ignored_paths):
                continue
            label = relative_label(full, root)
            try:
                raw = full.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:4096]:
                chunks.append(f"diff --git a/{label} b/{label}\nnew binary file: {label}\n")
                continue
            lines = _decode_utf8(raw).splitlines()
            body = "\n".join(f"+{line}" for line in lines)
            chunks.append(f"diff --git a/{label} b/{label}\n--- /dev/null\n+++ b/{label}\n@@ -0,0 +1,{len(lines)} @@\n{body}\n")
    return "\n".join(chunk.rstrip("\n") for chunk in chunks if chunk.strip())


def collect_git_diff(root, max_chars=None, ignored=None):
    repos = discover_git_repos(root)
    ignored_all = [lexical_path(root, ".codex-loop-runs"), *(ignored or ())]
    sections = []
    for git_root, scope_dir in repos:
        text = collect_repo_diff(git_root, scope_dir, root, ignored=ignored_all)
        if not text:
            continue
        repo_label = relative_label(git_root, root) if git_root != root else "."
        if len(repos) > 1:
            sections.append(f"# Repo: {repo_label}\n{text}")
        else:
            sections.append(text)
    combined = "\n\n".join(sections)
    if max_chars is not None and len(combined) > max_chars:
        combined = combined[:max_chars] + f"\n\n... [diff truncated at {max_chars} chars; total {len(combined)} chars] ..."
    return combined, [relative_label(git_root, root) if git_root != root else "." for git_root, _ in repos]


def parse_unified_diff(diff_text):
    files = {}
    current = None
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target == "/dev/null":
                current = None
                continue
            if target.startswith("b/"):
                target = target[2:]
            current = target
            files.setdefault(current, {"added": [], "removed": []})
        elif current is not None:
            if line.startswith("+") and not line.startswith("+++"):
                files[current]["added"].append(line[1:])
            elif line.startswith("-") and not line.startswith("---"):
                files[current]["removed"].append(line[1:])
    return files


def audit_diff_hygiene(result, root, config, args, ignored=None):
    diff_rules = config.get("diffRules") or {}
    diff_text, repos = collect_git_diff(root, ignored=ignored)
    parsed = parse_unified_diff(diff_text)
    total_added = sum(len(info["added"]) for info in parsed.values())
    total_removed = sum(len(info["removed"]) for info in parsed.values())
    changed_count = len(result["files"]) if result["files"] else len(parsed)
    result["diffSummary"] = {
        "repos": repos,
        "addedLines": total_added,
        "removedLines": total_removed,
        "changedFiles": changed_count,
    }

    max_added = args.max_diff_added if args.max_diff_added is not None else diff_rules.get("maxAddedLines")
    warn_added = diff_rules.get("warnAddedLines")
    if max_added is not None and total_added > max_added:
        finding(result, "violations", "diff_added_budget_exceeded", ".", f"本次净增 {total_added} 行，超过硬上限 {max_added} 行")
    elif warn_added is not None and total_added > warn_added:
        finding(result, "warnings", "diff_added_budget_warning", ".", f"本次净增 {total_added} 行，超过提醒阈值 {warn_added} 行")

    max_files = args.max_diff_files if args.max_diff_files is not None else diff_rules.get("maxChangedFiles")
    warn_files = diff_rules.get("warnChangedFiles")
    if max_files is not None and changed_count > max_files:
        finding(result, "violations", "diff_files_budget_exceeded", ".", f"本次改动 {changed_count} 个文件，超过硬上限 {max_files}")
    elif warn_files is not None and changed_count > warn_files:
        finding(result, "warnings", "diff_files_budget_warning", ".", f"本次改动 {changed_count} 个文件，超过提醒阈值 {warn_files}")

    forbid_silent_catch = diff_rules.get("forbidSilentCatch", False)
    warn_weakened_tests = diff_rules.get("warnWeakenedTests", True)

    for rel_path, info in parsed.items():
        ext = Path(rel_path).suffix.lower()
        added_lines = info["added"]
        removed_lines = info["removed"]
        if ext in CODE_EXTENSIONS and added_lines:
            joined_added = "\n".join(added_lines)
            hit_silent = False
            if ext == ".py":
                hit_silent = any(SILENT_EXCEPT_PY_RE.search(line) for line in added_lines)
            else:
                hit_silent = bool(SILENT_CATCH_JS_RE.search(joined_added))
            if hit_silent:
                channel = "violations" if forbid_silent_catch else "warnings"
                finding(result, channel, "silent_catch", rel_path, "新增代码包含静默吞错（空 catch / except: pass）")

        if warn_weakened_tests and TEST_FILE_RE.search(rel_path):
            if any(SKIP_TEST_RE.search(line) for line in added_lines):
                finding(result, "warnings", "test_skipped", rel_path, "新增代码跳过或禁用了测试（skip）")
            removed_asserts = sum(1 for line in removed_lines if ASSERTION_RE.search(line))
            added_asserts = sum(1 for line in added_lines if ASSERTION_RE.search(line))
            if removed_asserts > added_asserts:
                finding(
                    result, "warnings", "test_assertions_reduced", rel_path,
                    f"测试断言净减少（删除 {removed_asserts} 条，新增 {added_asserts} 条），请核对是否放宽校验",
                )


def scan_content(result, path, label, config):
    rules = [rule for rule in config.get("contentRules", []) if glob_matches(label, rule["glob"])]
    top_limits = config.get("maxFileLines", {})
    if isinstance(top_limits, dict):
        limits = [limit for pattern, limit in top_limits.items() if glob_matches(label, pattern)]
    else:
        limits = [top_limits]
    if not rules and not limits:
        return

    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return  # Deleted files still participate in the path audit.
    except OSError as exc:
        finding(result, "violations", "unreadable_file", label, str(exc))
        return
    if limits:
        lines = len(data.splitlines())
    if rules:
        try:
            content = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            finding(result, "violations", "unreadable_file", label, "内容规则要求 UTF-8 文件")
            return
        lines = len(content.splitlines())
        for rule in rules:
            if "whenContains" in rule and rule["whenContains"] not in content:
                continue
            for pattern in rule.get("forbidPatterns", []):
                hit = re.search(pattern, content)
                if hit:
                    line = content.count("\n", 0, hit.start()) + 1
                    finding(result, "violations", "forbidden_content", label, f"第 {line} 行命中 {pattern}")
            if "maxFileLines" in rule:
                limits.append(rule["maxFileLines"])
    if limits and lines > min(limits):
        finding(result, "warnings", "max_file_lines", label, f"{lines} 行超过阈值 {min(limits)}")


def audit(root, config, config_path, args):
    result = new_result("audit", root, config_path)
    allowed = [lexical_path(root, name) for name in (args.allowed_dirs or [str(root)])]
    allowed_targets = [path.resolve() for path in allowed]
    ignored = [lexical_path(root, name) for name in (getattr(args, "ignore_paths", None) or [])]
    ignored.append(lexical_path(root, ".codex-loop-runs"))
    reviewed = (
        {lexical_path(root, name) for name in args.reviewed_files}
        if args.reviewed_files is not None else None
    )
    paths = args.files if args.files is not None else git_changed_files(root)
    for path in dict.fromkeys(lexical_path(root, name) for name in paths):
        target = path.resolve()
        if args.files is None and any(
            path.is_relative_to(base) or target.is_relative_to(base.resolve()) for base in ignored
        ):
            continue
        label = relative_label(path, root)
        result["files"].append(label)
        before = len(result["violations"])
        if not (
            any(path.is_relative_to(base) for base in allowed)
            and any(target.is_relative_to(base) for base in allowed_targets)
        ):
            finding(result, "violations", "outside_allowed", label, "超出授权路径")
        for code, patterns in (
            ("protected_path", config.get("protectedPaths", [])),
            ("forbidden_path", args.forbidden_paths or []),
        ):
            if any(path_matches(candidate, root, patterns) for candidate in (path, target)):
                finding(result, "violations", code, label, "命中受保护或禁止改动的路径")
        if reviewed is not None and path not in reviewed:
            finding(result, "violations", "unreviewed_file", label, "未列入已审核文件清单")
        if len(result["violations"]) == before:
            if path.is_dir():
                finding(result, "violations", "directory_in_file_list", label, "请列出目录内实际变更的文件")
            else:
                scan_content(result, path, label, config)

    check_diff = bool(
        getattr(args, "check_diff", False)
        or getattr(args, "max_diff_added", None) is not None
        or getattr(args, "max_diff_files", None) is not None
        or config.get("diffRules")
    )
    if check_diff and discover_git_repos(root):
        audit_diff_hygiene(result, root, config, args, ignored=ignored)
    return result


def print_result(result):
    print(json.dumps(result, ensure_ascii=False, indent=2))
    documents = result.get("documents", [])
    for doc in documents:
        size = f'{doc["bytes"]} 字节' if doc["bytes"] is not None else "未找到"
        print(f'{doc["path"]}：{size}', file=sys.stderr)
    diff_summary = result.get("diffSummary")
    if diff_summary:
        print(
            f'diff | +{diff_summary["addedLines"]} / -{diff_summary["removedLines"]} 行 | '
            f'仓库 {len(diff_summary["repos"])} 个',
            file=sys.stderr,
        )
    print(
        f'{result["mode"]} | {len(result["files"])} 个改动路径 | '
        f'{len(result["violations"])} 项违规 | {len(result["warnings"])} 项告警',
        file=sys.stderr,
    )
    for channel, title in (("violations", "违规"), ("warnings", "告警")):
        for item in result[channel]:
            print(f'{title} {item["path"]}：{item["detail"]}', file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description="在本地审核指令文档、交付文件与增量 diff")
    parser.add_argument("--workdir", type=Path, default=Path.cwd())
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--check-diff", action="store_true", help="启用 git diff 增量体积与反冗余坏味道检查")
    parser.add_argument("--max-diff-added", type=int, help="本次 diff 净增行数硬上限")
    parser.add_argument("--max-diff-files", type=int, help="本次改动文件数硬上限")
    for option in ("--allowed-dirs", "--forbidden-paths", "--files", "--reviewed-files", "--ignore-paths"):
        parser.add_argument(option, nargs="+", action="extend", metavar="PATH")
    args = parser.parse_args()
    root = args.workdir.resolve()
    mode = "preflight" if args.preflight else "audit"
    try:
        if not root.is_dir():
            raise ValueError("工作目录不存在或不是目录")
        if args.max_diff_added is not None:
            positive_int(args.max_diff_added, "--max-diff-added")
        if args.max_diff_files is not None:
            positive_int(args.max_diff_files, "--max-diff-files")
        config, config_path = load_config(root)
        result = preflight(root, config, config_path) if args.preflight else audit(root, config, config_path, args)
    except (OSError, ValueError, re.error, RuntimeError) as exc:
        result = new_result(mode, root, None)
        finding(result, "violations", "audit_error", str(root), str(exc))
        print_result(result)
        return 2
    print_result(result)
    return int(bool(result["violations"]))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
