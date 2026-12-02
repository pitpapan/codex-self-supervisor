import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


SCRIPTS = Path(__file__).resolve().parent
PLUGIN_DIR = SCRIPTS.parents[2]
MARKETPLACE_ROOT = PLUGIN_DIR.parents[1]
CLI = "019a0000-0000-7000-8000-000000000001"
DESKTOP = "019a0000-0000-7000-8000-000000000002"
NAMED = "019a0000-0000-7000-8000-000000000003"
FRESH = "019a0000-0000-7000-8000-000000000004"


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(dir=MARKETPLACE_ROOT)
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.codex_home = self.root / "codex home"
        self.env = {
            **os.environ, "CODEX_HOME": str(self.codex_home),
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        }

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def config(self, **values):
        self.write(".codex-guardrails.json", json.dumps(values))

    def run_script(self, name, *args, env=None, stdin=""):
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(SCRIPTS / f"{name}.py"), *args],
            cwd=self.root, env=env or self.env, input=stdin, encoding="utf-8",
            capture_output=True, timeout=30, check=False,
        )

    def git(self, repo_dir, *args):
        subprocess.run(
            ["git", *args], cwd=repo_dir, env=self.env, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, check=True, timeout=20,
        )

    def init_repo(self, repo_dir):
        repo_dir.mkdir(parents=True, exist_ok=True)
        self.git(repo_dir, "init", "--template=")

    def commit_all(self, repo_dir, message="fixture"):
        self.git(repo_dir, "add", "-A")
        self.git(
            repo_dir, "-c", "user.name=Local Test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "--no-verify", "-m", message,
        )

    def assert_ok(self, result):
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_plugin_and_marketplace_manifests_are_valid(self):
        marketplace_path = MARKETPLACE_ROOT / ".agents" / "plugins" / "marketplace.json"
        marketplace = json.loads(marketplace_path.read_text(encoding="utf-8"))
        self.assertEqual(marketplace["name"], "codex-self-supervisor")
        entry = marketplace["plugins"][0]
        plugin_root = (MARKETPLACE_ROOT / entry["source"]["path"]).resolve()
        self.assertEqual(plugin_root, PLUGIN_DIR.resolve())

        manifest_path = plugin_root / ".codex-plugin" / "plugin.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "codex-self-supervisor")
        self.assertTrue((plugin_root / manifest["skills"] / "codex-self-supervisor" / "SKILL.md").is_file())
        self.assertTrue((plugin_root / manifest["interface"]["logo"]).is_file())

    def test_dispatch_dry_run_uses_noninteractive_fork_and_leaves_report_absent(self):
        exe = self.write("bin/codex.exe" if os.name == "nt" else "bin/codex", "invalid executable")
        exe.chmod(0o755)
        self.write("AGENTS.md", "规则")
        self.write("工单.md", "只读核对")
        writable = self.root / "additional work"
        writable.mkdir()
        report = self.root / "报告.md"
        result = self.run_script(
            "dispatch_codex", "--dry-run", "--prompt-file", "工单.md",
            "--fork", DESKTOP, "--model", "gpt-6.2-sol", "--effort", "xhigh",
            "--add-dir", str(writable), "-o", str(report),
            env={**self.env, "PATH": str(exe.parent)},
        )
        self.assert_ok(result)
        self.assertIn(str(exe), result.stdout)
        self.assertIn(f"fork {DESKTOP} -", result.stdout)
        self.assertIn("model_reasoning_effort=", result.stdout)
        self.assertIn("xhigh", result.stdout)
        self.assertIn(str(writable), result.stdout)
        self.assertIn("AGENTS.md", result.stdout)
        self.assertNotIn("只读核对", result.stdout)
        self.assertFalse(report.exists())

    def test_preflight_reports_soft_and_hard_utf8_byte_limits(self):
        self.config(warnAgentsBytes=24000, agentsDocs=["docs/AGENTS.md"])
        self.write("AGENTS.md", "规" * 8001)
        self.write("docs/AGENTS.md", "则" * 10923)
        result = self.run_script("audit_delivery", "--preflight")
        self.assertEqual(result.returncode, 1, result.stderr)
        output = json.loads(result.stdout)
        self.assertEqual(output["documents"][0]["bytes"], 24003)
        self.assertEqual(output["documents"][1]["bytes"], 32769)
        self.assertEqual(output["violations"][0]["path"], "docs/AGENTS.md")
        self.assertEqual(output["warnings"][0]["path"], "AGENTS.md")

    def test_audit_flags_protected_forbidden_outside_and_unreviewed_paths(self):
        self.config(protectedPaths=["work/live/**"])
        for name in ("work/live/chat.jsonl", "work/scratch.json", "other.txt", "work/module.mjs"):
            self.write(name, "data")
        result = self.run_script(
            "audit_delivery", "--allowed-dirs", "work", "--forbidden-paths", "work/scratch.json",
            "--reviewed-files", "work/live/chat.jsonl", "work/scratch.json", "other.txt",
            "--files", "work/live/chat.jsonl", "work/scratch.json", "other.txt", "work/module.mjs",
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(
            {item["code"] for item in json.loads(result.stdout)["violations"]},
            {"protected_path", "forbidden_path", "outside_allowed", "unreviewed_file"},
        )

    def test_audit_gates_preset_fields_and_line_limits(self):
        self.config(
            contentRules=[{
                "glob": "**/*.rule.json", "whenContains": '"preset"',
                "forbidPatterns": [r'"sha256"\s*:'], "maxFileLines": 3,
            }],
            maxFileLines={"**/*.test.mjs": 2},
        )
        self.write("legacy.rule.json", '{"reading":{"sha256":"old"}}')
        self.write("new.rule.json", '{\n"preset":"test",\n"reading":{"sha256":"bad"}\n}')
        self.write("tests/smoke.test.mjs", "a\nb\nc\n")
        good = self.run_script("audit_delivery", "--files", "legacy.rule.json")
        self.assert_ok(good)
        self.assertFalse(json.loads(good.stdout)["warnings"])
        result = self.run_script(
            "audit_delivery", "--files", "legacy.rule.json", "new.rule.json", "tests/smoke.test.mjs",
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        output = json.loads(result.stdout)
        self.assertEqual([item["path"] for item in output["violations"]], ["new.rule.json"])
        self.assertEqual(
            [item["path"] for item in output["warnings"]], ["new.rule.json", "tests/smoke.test.mjs"],
        )
        self.assertNotIn('"bad"', result.stdout)
        self.write("new.rule.json", '{\n"preset":"test",\n"reading":{"path":"book"}\n}')
        self.assert_ok(self.run_script("audit_delivery", "--files", "new.rule.json"))

    def test_audit_rejects_directory_in_explicit_file_list(self):
        self.write("work/hidden.txt", "uninspected")
        result = self.run_script("audit_delivery", "--files", "work")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)["violations"][0]["code"], "directory_in_file_list")

    @unittest.skipUnless(shutil.which("git"), "requires a local Git CLI")
    def test_audit_git_uses_both_rename_paths_and_untracked_unicode(self):
        self.init_repo(self.root)
        self.write("旧名.txt", "data")
        self.commit_all(self.root)
        self.git(self.root, "mv", "旧名.txt", "new name.txt")
        self.write("另一个.txt", "new")
        result = self.run_script("audit_delivery", "--forbidden-paths", "旧名.txt")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(
            set(json.loads(result.stdout)["files"]), {"旧名.txt", "new name.txt", "另一个.txt"},
        )

    @unittest.skipUnless(shutil.which("git"), "requires a local Git CLI")
    def test_audit_multi_repo_and_diff_hygiene_checks(self):
        repo_a = self.root / "repo-a"
        repo_b = self.root / "repo-b"
        self.init_repo(repo_a)
        self.init_repo(repo_b)
        self.write("repo-a/app.mjs", "export function ok() { return 1; }\n")
        self.write("repo-b/app.test.mjs", "assert(1 === 1);\nassert(2 === 2);\n")
        self.commit_all(repo_a)
        self.commit_all(repo_b)

        self.write("repo-a/app.mjs", "export function ok() { try { return 1; } catch (e) {} }\n")
        self.write("repo-b/app.test.mjs", "it.skip('x', () => {});\n")
        self.config(diffRules={"forbidSilentCatch": True, "warnWeakenedTests": True})

        result = self.run_script("audit_delivery", "--check-diff", "--max-diff-added", "1")
        self.assertEqual(result.returncode, 1, result.stderr)
        output = json.loads(result.stdout)
        self.assertEqual(set(output["files"]), {"repo-a/app.mjs", "repo-b/app.test.mjs"})
        self.assertEqual(set(output["diffSummary"]["repos"]), {"repo-a", "repo-b"})
        violation_codes = {item["code"] for item in output["violations"]}
        warning_codes = {item["code"] for item in output["warnings"]}
        self.assertIn("diff_added_budget_exceeded", violation_codes)
        self.assertIn("silent_catch", violation_codes)
        self.assertIn("test_skipped", warning_codes)
        self.assertIn("test_assertions_reduced", warning_codes)

    @unittest.skipUnless(shutil.which("git"), "requires a local Git CLI")
    def test_run_codex_loop_dry_run_and_three_round_closed_loop(self):
        self.init_repo(self.root)
        self.write("AGENTS.md", "最小必要变更")
        self.write("src/app.py", "def add(a, b):\n    return a - b\n")
        self.write("brief.md", "## 唯一目标\n修复 add 函数返回 a + b。\n")
        self.commit_all(self.root)

        # Dry-run check
        dry = self.run_script(
            "run_codex_loop", "--prompt-file", "brief.md", "--dry-run",
            "--allowed-dirs", "src", "--test-cmd", "python -c \"assert True\"",
        )
        self.assert_ok(dry)
        self.assertIn("gpt-6.2-sol", dry.stdout)
        self.assertIn("gpt-6.2-astra", dry.stdout)

        # Build a tiny fake codex binary outside the git repo
        ext_dir = tempfile.TemporaryDirectory(dir=MARKETPLACE_ROOT)
        self.addCleanup(ext_dir.cleanup)
        ext_root = Path(ext_dir.name)
        state_file = ext_root / "fake_state.json"
        state_file.write_text(json.dumps({"worker": 0, "auditor": 0}), encoding="utf-8")
        stub_js = (
            "const fs = require('fs');\n"
            "const path = require('path');\n"
            "const argv = process.argv.slice(2);\n"
            "const sandbox = argv[argv.indexOf('--sandbox') + 1];\n"
            "const outIdx = argv.indexOf('-o');\n"
            "const outPath = outIdx >= 0 ? argv[outIdx + 1] : null;\n"
            "const prompt = fs.readFileSync(0, 'utf8');\n"
            f"const statePath = {json.dumps(str(state_file))};\n"
            "const state = JSON.parse(fs.readFileSync(statePath, 'utf8'));\n"
            "if (sandbox === 'workspace-write') {\n"
            "  state.worker += 1;\n"
            "  fs.writeFileSync(statePath, JSON.stringify(state));\n"
            "  if (state.worker === 1) {\n"
            "    fs.writeFileSync('src/app.py', 'def add(a, b):\\n    return a - b\\n');\n"
            "  } else if (state.worker === 2) {\n"
            "    fs.writeFileSync('src/app.py', 'def add(a, b):\\n    unused = 123\\n    return a + b\\n');\n"
            "  } else {\n"
            "    fs.writeFileSync('src/app.py', 'def add(a, b):\\n    return a + b\\n');\n"
            "  }\n"
            "  if (outPath) fs.writeFileSync(outPath, 'WORKER_SECRET_SELF_REPORT_DO_NOT_LEAK');\n"
            "} else {\n"
            "  state.auditor += 1;\n"
            "  fs.writeFileSync(statePath, JSON.stringify(state));\n"
            "  if (prompt.includes('WORKER_SECRET_SELF_REPORT_DO_NOT_LEAK')) {\n"
            "    if (outPath) fs.writeFileSync(outPath, 'VERDICT: REJECT\\nleaked worker report');\n"
            "    process.exit(0);\n"
            "  }\n"
            "  if (prompt.includes('unused = 123')) {\n"
            "    if (outPath) fs.writeFileSync(outPath, 'VERDICT: REJECT\\nsrc/app.py:2 - [冗余] 删除未使用的 unused 变量');\n"
            "  } else {\n"
            "    if (outPath) fs.writeFileSync(outPath, 'VERDICT: PASS\\n最小必要变更，无冗余。');\n"
            "  }\n"
            "}\n"
        )
        git_dir = str(Path(shutil.which("git")).resolve().parent)
        if os.name == "nt":
            node = shutil.which("node.exe") or shutil.which("node")
            if not node:
                self.skipTest("requires node.exe on Windows to run fake codex.cmd shim")
            fake_bin = ext_root / "fakebin"
            (fake_bin / "node_modules/@openai/codex/bin").mkdir(parents=True, exist_ok=True)
            (fake_bin / "codex.cmd").write_text("@echo off\n", encoding="utf-8")
            (fake_bin / "node_modules/@openai/codex/bin/codex.js").write_text(stub_js, encoding="utf-8")
            fake_env = {**self.env, "PATH": os.pathsep.join([str(fake_bin), str(Path(node).resolve().parent), git_dir])}
        else:
            node = shutil.which("node")
            if not node:
                self.skipTest("requires node")
            fake_bin = ext_root / "fakebin"
            fake_bin.mkdir(parents=True, exist_ok=True)
            exe = fake_bin / "codex"
            exe.write_text(f"#!{node}\n{stub_js}", encoding="utf-8")
            exe.chmod(0o755)
            fake_env = {**self.env, "PATH": os.pathsep.join([str(exe.parent), git_dir])}

        test_cmd = f'"{sys.executable}" -c "import sys; sys.path.insert(0, \'src\'); import app; assert app.add(2, 3) == 5"'
        loop = self.run_script(
            "run_codex_loop",
            "--prompt-file", "brief.md",
            "--allowed-dirs", "src",
            "--test-cmd", test_cmd,
            "--max-rounds", "3",
            "--report-dir", "loop-report",
            env=fake_env,
        )
        self.assert_ok(loop)
        final_state = json.loads(state_file.read_text(encoding="utf-8"))
        # Round 1 failed test -> auditor skipped; Round 2 auditor rejected; Round 3 auditor passed.
        self.assertEqual(final_state, {"worker": 3, "auditor": 2})
        summary = (self.root / "loop-report" / "SUMMARY.md").read_text(encoding="utf-8")
        self.assertIn("**PASS**", summary)
        self.assertIn("`SKIPPED`", summary)
        self.assertIn("`REJECT`", summary)
        self.assertIn("`PASS`", summary)

    def rollout(self, identifier, source, originator, *records, old=True):
        meta = {"type": "session_meta", "payload": {
            "id": identifier, "source": source, "originator": originator,
        }}
        path = self.write(
            f"codex home/sessions/2026/12/01/rollout-2026-12-01T10-00-00-{identifier}.jsonl",
            "\n".join(record if isinstance(record, str) else json.dumps(record) for record in (meta, *records)) + "\n",
        )
        if old:
            modified = time.time() - 3 * 3600
            os.utime(path, (modified, modified))
        return path

    def session_index(self):
        self.write("codex home/session_index.jsonl", "\n".join(json.dumps(row) for row in [
            {"id": DESKTOP, "thread_name": "桌面原窗口", "updated_at": "2026-12-01T12:00:00Z"},
            {"id": NAMED, "thread_name": "留档派工", "updated_at": "2026-12-01T11:00:00Z"},
        ]))

    def test_inspect_name_and_id_limit_messages_and_count_all_lines(self):
        self.session_index()
        self.rollout(
            DESKTOP, "vscode", "Codex Desktop",
            {"type": "event_msg", "payload": {"type": "user_message", "message": "工单"}},
            {"type": "response_item", "payload": {
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": "工单"}],
            }},
            {"type": "response_item", "payload": {
                "type": "message", "role": "developer",
                "content": [{"type": "input_text", "text": "hidden internal setup"}],
            }},
            {"type": "response_item", "payload": {
                "type": "message", "role": "assistant", "phase": "commentary",
                "content": [{"type": "output_text", "text": "已核对差异"}],
            }},
            "{partial",
        )
        by_name = self.run_script("inspect_thread", "--name-contains", "原窗口", "--limit", "2")
        self.assert_ok(by_name)
        self.assertEqual(by_name.stdout.count("工单"), 1)
        self.assertIn("已核对差异", by_name.stdout)
        self.assertIn("总行数 6", by_name.stdout)
        self.assertNotIn("hidden internal setup", by_name.stdout)
        by_id = self.run_script("inspect_thread", "--session-id", DESKTOP, "--limit", "1")
        self.assert_ok(by_id)
        self.assertIn("已核对差异", by_id.stdout)
        self.assertNotIn("工单", by_id.stdout)

    def test_cleanup_preview_age_apply_and_explicit_desktop_protections(self):
        self.session_index()
        cli = self.rollout(CLI, "exec", "codex_exec")
        desktop = self.rollout(DESKTOP, "vscode", "Codex Desktop")
        named = self.rollout(NAMED, "exec", "codex_exec")
        fresh = self.rollout(FRESH, "exec", "codex_exec", old=False)
        preview = self.run_script("cleanup_sessions", "--older-than-hours", "1")
        self.assert_ok(preview)
        self.assertIn(f"WOULD DELETE {CLI}", preview.stdout)
        self.assertTrue(all(path.exists() for path in (cli, desktop, named, fresh)))
        protected = self.run_script(
            "cleanup_sessions", "--ids", f"{DESKTOP},{NAMED}", "--apply",
        )
        self.assert_ok(protected)
        self.assertTrue(desktop.exists() and named.exists())
        applied = self.run_script("cleanup_sessions", "--older-than-hours", "1", "--apply")
        self.assert_ok(applied)
        self.assertFalse(cli.exists())
        self.assertTrue(all(path.exists() for path in (desktop, named, fresh)))
        force = self.run_script(
            "cleanup_sessions", "--ids", f"{DESKTOP},{NAMED}", "--force",
            "--protect-ids", DESKTOP, "--apply",
        )
        self.assert_ok(force)
        self.assertTrue(desktop.exists())
        self.assertFalse(named.exists())


if __name__ == "__main__":
    unittest.main()
