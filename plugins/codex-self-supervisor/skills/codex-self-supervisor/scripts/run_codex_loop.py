import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.dont_write_bytecode = True
from audit_delivery import (
    audit,
    collect_git_diff,
    load_config,
    positive_int,
    preflight,
    print_result,
)
from dispatch_codex import existing_dir


MAX_DIFF_CHARS_FOR_AUDITOR = 48000
MAX_TEST_OUTPUT_TAIL = 4000
VERDICT_RE = re.compile(r"^\s*VERDICT\s*:\s*(PASS|REJECT)\b", re.IGNORECASE)


def scripts_dir():
    return Path(__file__).resolve().parent


def load_anti_patterns():
    path = scripts_dir().parent / "references" / "anti-patterns.md"
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    return ""


def build_worker_prompt(brief, round_index, feedback):
    header = (
        "## 执行约束（自动附加）\n"
        "- 只做完成本工单所需的最小必要变更，禁止顺手重构无关代码、禁止叠加多余兜底逻辑。\n"
        "- 禁止恢复旧版禁用字段，禁止削弱或跳过已有测试断言。\n"
        "- 改动后必须亲自运行对应验证命令并确认通过。\n"
    )
    if round_index == 1 or not feedback:
        return f"{brief.strip()}\n\n{header}"
    return (
        f"{brief.strip()}\n\n"
        f"## 上一轮自动验收未通过（第 {round_index - 1} 轮打回清单）\n"
        "请只针对以下具体问题进行精确修正，优先做减法，不要引入新的无关改动：\n\n"
        f"{feedback.strip()}\n\n"
        f"{header}"
    )


def build_auditor_prompt(brief, audit_result, test_runs, diff_text):
    anti_patterns = load_anti_patterns()
    test_lines = []
    for run in test_runs:
        test_lines.append(f"- 命令：`{run['command']}` → 退出码 `{run['returncode']}`")
    test_block = "\n".join(test_lines) if test_lines else "- （本单未配置自动测试命令）"
    warnings = audit_result.get("warnings", [])
    warning_block = (
        "\n".join(f"- [{w['code']}] {w['path']}: {w['detail']}" for w in warnings)
        if warnings else "- 无"
    )
    diff_summary = audit_result.get("diffSummary") or {}
    return (
        "你是独立、只读的对抗式代码审校者（Auditor）。\n"
        "你没有看到执行者的自报总结，禁止猜测或脑补其意图，只依据【原始工单】【真实 git diff】【本地硬门禁与测试结果】做裁决。\n\n"
        "## 审查重点（减法优先）\n"
        "1. **逐段拷问必要性**：对 diff 中每一段新增代码/分支/helper 自问“删掉它，哪个具体用例会挂？”答不上来就判为冗余。\n"
        "2. **禁止并行造轮子与多余兜底**：是否绕过既有入口/单一真相、叠加静默 catch、重复校验上游已保证的字段？\n"
        "3. **隐藏错误与副作用**：是否破坏返回值语义、持久化/读回、边界条件或放宽测试断言？\n"
        "4. **对照项目反模式**：\n"
        f"{anti_patterns}\n\n"
        "## 输出格式（严格遵守）\n"
        "- 第一行必须是 `VERDICT: PASS` 或 `VERDICT: REJECT`（禁止在第一行前加任何寒暄或标题）。\n"
        "- 若为 `VERDICT: REJECT`，随后按 `文件:行号 - [冗余|错误|越界] 具体问题与最小修改建议` 逐条列出必改项。\n"
        "- 若为 `VERDICT: PASS`，随后用不超过 5 行说明核对要点。\n\n"
        "## 原始工单\n"
        f"{brief.strip()}\n\n"
        "## 本地硬门禁摘要\n"
        f"- 改动路径数：{len(audit_result.get('files', []))}\n"
        f"- diff 统计：{json.dumps(diff_summary, ensure_ascii=False)}\n"
        f"- 告警：\n{warning_block}\n\n"
        "## 自动测试结果\n"
        f"{test_block}\n\n"
        "## 实际 git diff\n"
        "```diff\n"
        f"{diff_text or '(空 diff)'}\n"
        "```\n"
    )


def parse_auditor_verdict(text):
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = VERDICT_RE.match(stripped)
        if match:
            return match.group(1).upper()
        return "REJECT"
    return "REJECT"


def run_dispatch(root, model, effort, sandbox, prompt, output_report, add_dirs):
    dispatch_script = scripts_dir() / "dispatch_codex.py"
    command = [
        sys.executable, "-B", "-X", "utf8", str(dispatch_script),
        "--workdir", str(root),
        "--model", model,
        "--effort", effort,
        "--sandbox", sandbox,
        "-o", str(output_report),
    ]
    for directory in add_dirs:
        command.extend(["--add-dir", str(directory)])
    proc = subprocess.run(
        command,
        cwd=root,
        input=prompt.encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    return proc


def run_test_commands(root, commands):
    results = []
    for cmd in commands:
        proc = subprocess.run(
            cmd,
            cwd=root,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        stdout = proc.stdout.decode("utf-8", errors="replace")
        stderr = proc.stderr.decode("utf-8", errors="replace")
        combined = (stdout + ("\n" if stdout and stderr else "") + stderr).strip()
        if len(combined) > MAX_TEST_OUTPUT_TAIL:
            combined = "...[truncated]...\n" + combined[-MAX_TEST_OUTPUT_TAIL:]
        results.append({
            "command": cmd,
            "returncode": proc.returncode,
            "output": combined,
        })
    return results


def format_gate_feedback(audit_result, test_runs):
    parts = []
    violations = audit_result.get("violations", [])
    if violations:
        lines = [f"- [{v['code']}] {v['path']}: {v['detail']}" for v in violations]
        parts.append("### 1. 静态与路径门禁违规\n" + "\n".join(lines))
    failed_tests = [run for run in test_runs if run["returncode"] != 0]
    if failed_tests:
        blocks = []
        for run in failed_tests:
            blocks.append(
                f"- 命令：`{run['command']}`（退出码 {run['returncode']}）\n"
                f"```text\n{run['output']}\n```"
            )
        parts.append("### 2. 自动测试失败\n" + "\n".join(blocks))
    return "\n\n".join(parts)


def make_audit_args(args, report_dir):
    return argparse.Namespace(
        allowed_dirs=args.allowed_dirs,
        forbidden_paths=args.forbidden_paths,
        files=None,
        reviewed_files=args.reviewed_files,
        ignore_paths=[str(report_dir)],
        check_diff=True,
        max_diff_added=args.max_diff_added,
        max_diff_files=args.max_diff_files,
    )


def write_summary(report_dir, status, rounds_meta):
    lines = [
        "# Codex Self-Supervisor 闭环验收报告",
        "",
        f"- 最终状态：**{status}**",
        f"- 执行轮次：{len(rounds_meta)}",
        "",
    ]
    for item in rounds_meta:
        lines.append(f"## 第 {item['round']} 轮")
        lines.append(f"- Worker 退出码：`{item['workerExit']}`")
        lines.append(
            f"- 静态门禁：{item['violations']} 项违规 / {item['warnings']} 项告警"
        )
        lines.append(f"- 测试结果：{item['testsPassed']}/{item['testsTotal']} 通过")
        lines.append(f"- Auditor 裁决：`{item['auditorVerdict']}`")
        if item.get("note"):
            lines.append(f"- 备注：{item['note']}")
        lines.append("")
    summary_path = report_dir / "SUMMARY.md"
    summary_path.write_text("\n".join(lines), encoding="utf-8")
    return summary_path


def main():
    parser = argparse.ArgumentParser(
        description="本地全自动闭环：Preflight → Worker Codex → 硬门禁与测试 → 独立只读 Auditor Codex → 有上限自动打回（0 Antigravity 额度）"
    )
    parser.add_argument("--workdir", type=Path, default=Path.cwd())
    parser.add_argument("--prompt-file", type=Path, help="UTF-8 工单，省略后从 stdin 读取")
    parser.add_argument("--worker-model", default="gpt-6.2-sol")
    parser.add_argument("--worker-effort", choices=["low", "medium", "high", "xhigh"], default="high")
    parser.add_argument("--auditor-model", default="gpt-6.2-astra")
    parser.add_argument("--auditor-effort", choices=["low", "medium", "high", "xhigh"], default="high")
    parser.add_argument("--max-rounds", type=int, default=3)
    parser.add_argument("--add-dir", type=Path, action="append", default=[])
    parser.add_argument("--allowed-dirs", nargs="+", action="extend", metavar="PATH")
    parser.add_argument("--forbidden-paths", nargs="+", action="extend", metavar="PATH")
    parser.add_argument("--reviewed-files", nargs="+", action="extend", metavar="PATH")
    parser.add_argument("--max-diff-added", type=int)
    parser.add_argument("--max-diff-files", type=int)
    parser.add_argument("--test-cmd", action="append", default=[], help="作为硬门禁执行的测试命令（可重复）")
    parser.add_argument("--skip-auditor", action="store_true", help="只跑 Worker + 硬门禁与测试，不调用只读 Auditor")
    parser.add_argument("--report-dir", type=Path, help="保存每轮交付与审计证据的目录")
    parser.add_argument("--dry-run", action="store_true", help="只运行预检并打印计划，不调用 Codex")
    args = parser.parse_args()

    try:
        root = existing_dir(args.workdir)
        positive_int(args.max_rounds, "--max-rounds")
        if args.max_rounds > 5:
            raise ValueError("--max-rounds 最多允许 5 轮，避免无限消耗额度")
        if args.max_diff_added is not None:
            positive_int(args.max_diff_added, "--max-diff-added")
        if args.max_diff_files is not None:
            positive_int(args.max_diff_files, "--max-diff-files")

        config, config_path = load_config(root)
        pre = preflight(root, config, config_path)
        print_result(pre)
        if pre["violations"]:
            return 1

        if args.prompt_file is not None:
            if not args.prompt_file.is_file():
                raise ValueError(f"找不到工单文件：{args.prompt_file}")
            brief = args.prompt_file.read_text(encoding="utf-8-sig")
        else:
            if sys.stdin.isatty():
                raise ValueError("请用 --prompt-file 或 UTF-8 stdin 提供工单")
            brief = sys.stdin.buffer.read().decode("utf-8-sig")
        if not brief.strip():
            raise ValueError("工单为空")

        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        report_dir = (
            (root / args.report_dir).resolve()
            if args.report_dir is not None
            else (root / ".codex-loop-runs" / timestamp).resolve()
        )
        if args.dry_run:
            plan = {
                "workdir": str(root),
                "worker": {"model": args.worker_model, "effort": args.worker_effort, "sandbox": "workspace-write"},
                "auditor": None if args.skip_auditor else {
                    "model": args.auditor_model, "effort": args.auditor_effort, "sandbox": "read-only",
                },
                "maxRounds": args.max_rounds,
                "allowedDirs": args.allowed_dirs,
                "forbiddenPaths": args.forbidden_paths,
                "testCommands": args.test_cmd,
                "reportDir": str(report_dir),
            }
            print(json.dumps(plan, ensure_ascii=False, indent=2))
            return 0

        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "brief.md").write_text(brief, encoding="utf-8")

        feedback = ""
        rounds_meta = []
        audit_args = make_audit_args(args, report_dir)

        for round_index in range(1, args.max_rounds + 1):
            round_dir = report_dir / f"round-{round_index}"
            round_dir.mkdir(parents=True, exist_ok=True)
            print(f"=== [Round {round_index}/{args.max_rounds}] 启动 Worker ({args.worker_model}) ===", file=sys.stderr)

            worker_prompt = build_worker_prompt(brief, round_index, feedback)
            (round_dir / "worker-prompt.md").write_text(worker_prompt, encoding="utf-8")
            worker_report = round_dir / "worker-output.md"
            worker_proc = run_dispatch(
                root, args.worker_model, args.worker_effort, "workspace-write",
                worker_prompt, worker_report, args.add_dir,
            )
            (round_dir / "worker-stderr.log").write_bytes(worker_proc.stderr)

            # 1. Deterministic audit + diff hygiene
            audit_result = audit(root, config, config_path, audit_args)
            (round_dir / "audit.json").write_text(
                json.dumps(audit_result, ensure_ascii=False, indent=2), encoding="utf-8",
            )
            # 2. Deterministic test commands
            test_runs = run_test_commands(root, args.test_cmd)
            (round_dir / "tests.json").write_text(
                json.dumps(test_runs, ensure_ascii=False, indent=2), encoding="utf-8",
            )
            passed_tests = sum(1 for r in test_runs if r["returncode"] == 0)
            gate_failed = bool(audit_result["violations"]) or (passed_tests < len(test_runs))

            if worker_proc.returncode != 0 and gate_failed:
                note = f"Worker 非零退出 ({worker_proc.returncode}) 且硬门禁未通过"
            elif gate_failed:
                note = "硬门禁或测试未通过，跳过 Auditor 直接打回"
            else:
                note = ""

            if gate_failed:
                feedback = format_gate_feedback(audit_result, test_runs)
                rounds_meta.append({
                    "round": round_index,
                    "workerExit": worker_proc.returncode,
                    "violations": len(audit_result["violations"]),
                    "warnings": len(audit_result["warnings"]),
                    "testsPassed": passed_tests,
                    "testsTotal": len(test_runs),
                    "auditorVerdict": "SKIPPED",
                    "note": note,
                })
                print(f"[Round {round_index}] {note}", file=sys.stderr)
                continue

            if args.skip_auditor:
                rounds_meta.append({
                    "round": round_index,
                    "workerExit": worker_proc.returncode,
                    "violations": 0,
                    "warnings": len(audit_result["warnings"]),
                    "testsPassed": passed_tests,
                    "testsTotal": len(test_runs),
                    "auditorVerdict": "SKIPPED",
                    "note": "按 --skip-auditor 跳过审校，硬门禁与测试通过",
                })
                summary = write_summary(report_dir, "PASS", rounds_meta)
                print(f"闭环通过（已跳过 Auditor），报告：{summary}", file=sys.stderr)
                return 0

            # 3. Independent read-only Auditor (context-isolated, no worker self-report)
            print(f"=== [Round {round_index}/{args.max_rounds}] 启动只读 Auditor ({args.auditor_model}) ===", file=sys.stderr)
            diff_text, _ = collect_git_diff(root, max_chars=MAX_DIFF_CHARS_FOR_AUDITOR, ignored=[report_dir])
            auditor_prompt = build_auditor_prompt(brief, audit_result, test_runs, diff_text)
            (round_dir / "auditor-prompt.md").write_text(auditor_prompt, encoding="utf-8")
            auditor_report = round_dir / "auditor-output.md"
            auditor_proc = run_dispatch(
                root, args.auditor_model, args.auditor_effort, "read-only",
                auditor_prompt, auditor_report, args.add_dir,
            )
            (round_dir / "auditor-stderr.log").write_bytes(auditor_proc.stderr)
            auditor_text = (
                auditor_report.read_text(encoding="utf-8", errors="replace")
                if auditor_report.is_file() else ""
            )
            verdict = "REJECT" if auditor_proc.returncode != 0 else parse_auditor_verdict(auditor_text)

            rounds_meta.append({
                "round": round_index,
                "workerExit": worker_proc.returncode,
                "violations": 0,
                "warnings": len(audit_result["warnings"]),
                "testsPassed": passed_tests,
                "testsTotal": len(test_runs),
                "auditorVerdict": verdict,
                "note": "" if verdict == "PASS" else "Auditor 打回，进入下一轮修正",
            })
            if verdict == "PASS":
                summary = write_summary(report_dir, "PASS", rounds_meta)
                print(f"闭环通过（第 {round_index} 轮 Auditor PASS），报告：{summary}", file=sys.stderr)
                return 0

            feedback = (
                "### 独立只读 Auditor 审校打回意见\n"
                + (auditor_text.strip() or f"Auditor 非零退出（退出码 {auditor_proc.returncode}），未产出有效 PASS 结论。")
            )
            print(f"[Round {round_index}] Auditor REJECT，准备打回重修", file=sys.stderr)

        summary = write_summary(report_dir, "MAX_ROUNDS_EXCEEDED", rounds_meta)
        print(f"已达最大轮次 ({args.max_rounds}) 仍未通过，已停机。报告：{summary}", file=sys.stderr)
        return 1
    except (OSError, ValueError, re.error, RuntimeError) as exc:
        print(f"闭环运行失败：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
