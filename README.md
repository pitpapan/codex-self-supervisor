# Codex Self-Supervisor（Codex 可安装插件）

让 Codex 在本地独立完成**预检 → 执行 → 多仓库硬门禁与 diff 反冗余体检 → 独立只读 Auditor 互审 → 有上限自动打回**，无需外部代理盯盘。

## 目录结构

```text
codex-self-supervisor/
├── .agents/plugins/marketplace.json
└── plugins/codex-self-supervisor/
    ├── .codex-plugin/plugin.json
    ├── assets/icon.svg
    └── skills/codex-self-supervisor/
        ├── SKILL.md
        ├── references/anti-patterns.md
        └── scripts/
            ├── audit_delivery.py      # 预检 + 多仓库汇总 + diff 增量反冗余体检
            ├── dispatch_codex.py      # 非交互派工（支持 --fork / --sandbox）
            ├── run_codex_loop.py      # Worker + 硬门禁 + 只读 Auditor 闭环编排
            ├── inspect_thread.py      # 会话进度检查
            ├── cleanup_sessions.py    # 清理 CLI 中间会话
            └── test_scripts.py        # 完整单元测试
```

## 安装到 Codex

### 方式 A：本地 Marketplace 注册（推荐，立即生效）

在 `C:\Users\pit\.codex\config.toml` 中追加以下两段，重启 Codex 后即可在插件列表中看到并启用（或直接默认启用）：

```toml
[marketplaces.codex-self-supervisor]
source_type = "local"
source = '\\?\C:\Users\pit\.codex\worktrees\yulinfeng-tavern-plan\codex-self-supervisor'

[plugins."codex-self-supervisor@codex-self-supervisor"]
enabled = true
```

> 如果你把这个目录移动或复制到固定位置（例如 `C:\Users\pit\.codex\local-marketplaces\codex-self-supervisor`），把上面 `source` 改成对应路径即可。

### 方式 B：推送为独立 Git 仓库安装

将 `codex-self-supervisor/` 目录推到自己的 Git 仓库后，在 Codex 中通过 Git marketplace 注册，或按 `stop-that-shit` 同款方式在 `config.toml` 中配置 `source_type = "git"`。

## 日常使用（0 Antigravity 额度）

### 1. 在 Codex 对话中直接唤起
- 交卷前自检：`$codex-self-supervisor 自检当前改动并清理冗余`
- 只读审校：`$codex-self-supervisor 只读审校当前 git diff，不改文件`

### 2. 在 PowerShell 里一键跑全自动双角色闭环
```powershell
$scripts = 'C:\Users\pit\.codex\worktrees\yulinfeng-tavern-plan\codex-self-supervisor\plugins\codex-self-supervisor\skills\codex-self-supervisor\scripts'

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

### 3. `.codex-guardrails.json` 可选增量规则
在原有 `protectedPaths`、`contentRules`、`maxFileLines` 基础上，新增可选 `diffRules`：

```json
{
  "diffRules": {
    "warnAddedLines": 300,
    "maxAddedLines": 600,
    "warnChangedFiles": 8,
    "forbidSilentCatch": true,
    "warnWeakenedTests": true
  }
}
```
