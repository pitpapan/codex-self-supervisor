
import argparse
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import uuid

sys.dont_write_bytecode = True
from audit_delivery import load_config, preflight, print_result


def registry_paths():
    if os.name != "nt":
        return
    import winreg

    for scope, key_name in (
        (winreg.HKEY_CURRENT_USER, "Environment"),
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
    ):
        try:
            with winreg.OpenKey(scope, key_name) as key:
                path, _ = winreg.QueryValueEx(key, "Path")
            yield winreg.ExpandEnvironmentStrings(path)
        except OSError:
            continue


def find_codex():
    names = ("codex.exe", "codex.cmd") if os.name == "nt" else ("codex", "codex.exe")
    for name in names:
        if found := shutil.which(name):
            return Path(found).resolve()
    for path in registry_paths():
        for name in names:
            if found := shutil.which(name, path=path):
                return Path(found).resolve()
    for variable, relative in (
        ("LOCALAPPDATA", "Programs/OpenAI/Codex/bin/codex.exe"),
        ("APPDATA", "npm/codex.cmd"),
    ):
        if base := os.environ.get(variable):
            path = Path(base) / relative
            if path.is_file():
                return path.resolve()
    raise FileNotFoundError("找不到 Codex CLI，请检查 PATH、注册表 PATH、桌面安装或 npm 安装")


def launcher(executable):
    if os.name != "nt" or executable.suffix.lower() != ".cmd":
        return [str(executable)]
    # Use the official npm shim's JS entry point so argv never passes through cmd.exe.
    entry = executable.parent / "node_modules/@openai/codex/bin/codex.js"
    node = executable.with_name("node.exe")
    node = str(node) if node.is_file() else shutil.which("node.exe")
    if not node or not entry.is_file():
        raise FileNotFoundError(f"{executable} 缺少 npm 的 Codex JS 入口或 Node.js")
    return [node, str(entry)]


def existing_dir(path):
    directory = path.resolve()
    if not directory.is_dir():
        raise ValueError(f"目录不存在或不可用：{directory}")
    return directory


def make_command(args, root):
    command = [
        *launcher(find_codex()), "exec", "--cd", str(root), "--skip-git-repo-check",
        "--model", args.model, "--sandbox", args.sandbox,
        "-c", f'model_reasoning_effort="{args.effort}"',
    ]
    for directory in args.add_dir:
        command.extend(["--add-dir", str(existing_dir(directory))])
    if args.output_report is not None:
        report = (root / args.output_report).resolve()
        command.extend(["-o", str(report)])
    if args.fork is not None:
        command.extend(["fork", str(args.fork)])
    command.append("-")
    return command


def main():
    parser = argparse.ArgumentParser(description="经预检后用 stdin 向非交互 Codex CLI 派工")
    parser.add_argument("--workdir", type=Path, default=Path.cwd())
    parser.add_argument("--prompt-file", type=Path, help="UTF-8 工单，省略后从 stdin 读取")
    parser.add_argument("--model", default="gpt-6.2-sol")
    parser.add_argument("--effort", choices=["low", "medium", "high", "xhigh"], default="medium")
    parser.add_argument(
        "--sandbox", choices=["read-only", "workspace-write", "danger-full-access"],
        default="workspace-write",
    )
    parser.add_argument("--add-dir", type=Path, action="append", default=[])
    parser.add_argument("--fork", type=uuid.UUID, metavar="SESSION_ID")
    parser.add_argument("-o", "--output-report", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        root = existing_dir(args.workdir)
        config, config_path = load_config(root)
        result = preflight(root, config, config_path)
        print_result(result)
        if result["violations"]:
            return 1
        command = make_command(args, root)
        if args.prompt_file is not None and not args.prompt_file.is_file():
            raise ValueError(f"找不到工单文件：{args.prompt_file}")
        if args.dry_run:
            formatter = subprocess.list2cmdline if os.name == "nt" else shlex.join
            print(f"命令（工单经 stdin 传入）：{formatter(command)}")
            return 0
        if args.prompt_file is not None:
            prompt = args.prompt_file.read_text(encoding="utf-8-sig")
        else:
            if sys.stdin.isatty():
                raise ValueError("请用 --prompt-file 或 UTF-8 stdin 提供工单")
            prompt = sys.stdin.buffer.read().decode("utf-8-sig")
        if not prompt.strip():
            raise ValueError("工单为空")
        sys.stdout.flush()
        child = subprocess.run(command, cwd=root, input=prompt.encode("utf-8"), check=False)
        return child.returncode
    except (OSError, ValueError, re.error, RuntimeError) as exc:
        print(f"派工失败：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
