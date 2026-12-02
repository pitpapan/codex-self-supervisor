---
name: codex-self-supervisor
description: 让 Codex 在本地独立完成预检、多仓库 diff 反冗余体检、减法自检以及 Worker + 只读 Auditor 闭环验收，无需外部代理盯盘。
---

# Codex Self-Supervisor

本技能附带纯 Python 3 标准库脚本，位于当前技能目录的 `scripts/` 下（先将 `$scripts` 设为该目录的绝对路径）。

## 模式 1：交卷前硬门禁 + 减法自检（日常开发默认执行）

任何修复或功能改动在宣布完成前，必须先跑本地硬门禁与 diff 体检：

```powershell
python -X utf8 (Join-Path $scripts 'audit_delivery.py') --workdir . --check-diff
```

常用硬门禁参数：
- `--allowed-dirs <目录...>`：限定本次允许改动的目录或文件。
- `--forbidden-paths <路径/glob...>`：额外禁止改动的路径。
- `--max-diff-added <行数>` / `--max-diff-files <文件数>`：限制本次修复的增量体积，防止顺手重构。
- `--reviewed-files <文件...>`：用于发布清单校验，防止夹带未审文件。

脚本会自动：
1. 读取工作区根目录的 `.codex-guardrails.json`（`protectedPaths`、`contentRules`、`maxFileLines`、`diffRules`）；
2. 在单仓库或同级多 Git 仓库工作区自动汇总全部已跟踪与未跟踪变更；
3. 扫描增量 diff 中的**净增超预算、静默吞错（空 `catch` / `except: pass`）、新增 `skip` 测试、测试断言净减少**等坏味道。

硬门禁通过后，再对照 [反模式清单](references/anti-patterns.md) 做一次**减法自检**：
- 逐段拷问每个新增分支/helper：**“删掉它，哪个具体用例会挂？”**答不上来就删掉。
- 检查是否绕过了既有单一真相或共享执行器另起炉灶。
- 亲自复跑最小回归并核对真实退出码，不凭记忆宣称通过。

## 模式 2：独立只读审校（Auditor 模式）

当用户要求“只读审校当前改动/diff”时：
1. **禁止修改任何文件**，也不要轻信执行者的文字总结。
2. 先运行 `audit_delivery.py --workdir . --check-diff` 并查看实际 `git diff`。
3. 第一行直接输出 `VERDICT: PASS` 或 `VERDICT: REJECT`：
   - 若为 `REJECT`，按 `文件:行号 - [冗余|错误|越界] 具体问题与最小修改建议` 逐条列出。
   - 若为 `PASS`，用不超过 5 行说明核对要点。

## 模式 3：全自动本地闭环（Worker + 硬门禁 + 只读 Auditor）

需要无人值守完成一张工单时，直接在终端运行闭环脚本（全程在本地调度 Codex，无需外部代理）：

```powershell
python -X utf8 (Join-Path $scripts 'run_codex_loop.py') `
  --workdir . `
  --prompt-file .\brief.md `
  --worker-model gpt-6.2-sol --worker-effort high `
  --auditor-model gpt-6.2-astra --auditor-effort high `
  --allowed-dirs src tests `
  --max-diff-added 250 `
  --test-cmd "npm test" `
  --max-rounds 3
```

闭环行为：
1. **Preflight**：检查 `AGENTS.md` 实际 UTF-8 字节上限（默认 32,768 字节）。
2. **Worker（`workspace-write`）**：按工单与最小变更约束修改代码。
3. **0 Token 硬门禁**：跑 `audit_delivery.py --check-diff` 和全部 `--test-cmd`；任一项失败直接把精确报错打回 Worker，不浪费审校额度。
4. **独立只读 Auditor（`read-only`）**：硬门禁全绿后另起全新隔离会话，**不喂 Worker 自报总结**，只喂原始工单 + 实际 `git diff` + 门禁结果；返回 `REJECT` 自动打回，返回 `PASS` 或达到 `--max-rounds` 自动停机并在 `.codex-loop-runs/<时间戳>/SUMMARY.md` 输出报告。

支持 `--dry-run` 预检并打印执行计划，支持 `--skip-auditor` 只跑硬门禁与测试。

## 辅助工具

- `dispatch_codex.py`：单次经预检的非交互派工（支持 `--fork <会话 UUID>` 避开桌面写锁）。
- `inspect_thread.py`：查看会话 rollout 进度与摘要。
- `cleanup_sessions.py`：按 ID 或小时数预览并清理非交互 CLI 中间会话（默认保护桌面与已命名会话）。
