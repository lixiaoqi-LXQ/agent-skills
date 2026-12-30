# agent-skills

个人 Agent 技能与用户级说明仓库。集中维护自制 + 外部 skill 以及跨 CLI 用户级全局说明（`AGENTS.md` / `CLAUDE.md`），在 Claude Code、Codex、Antigravity（`agy`）与 `~/.agents/skills` 之间跨机器同步，同时保留每台机器的独特选择（例如 GPU skill 与共享 GPU 服务器文件锁只在对应机器开启）。

完整设计见 [`docs/install-design.md`](docs/install-design.md)。

## 目录结构

```
agent-skills/
├── catalog.yaml                 # 【提交】技能与用户级说明总目录，跨机器共享的事实来源
├── local.yaml                   # 【gitignore】本机选择：selected + machine_local + instructions
├── local.yaml.example           # local.yaml 样例（提交）
├── install.sh                   # 入口（启动器 → install.py）
├── install.py                   # 同步引擎：扫描 / 分类 / diff-apply / 说明渲染（确定性、幂等）
├── instructions/                # 用户级全局说明源
│   ├── AGENTS.md                # 基础跨 CLI 偏好说明
│   ├── optional/                # 按机器可选拼接的片段（如 device-lock.md）
│   └── local.md                 # 【gitignore】本机额外补充片段（存在时自动追加）
├── .build/                      # 【gitignore】启用 extras 或 local.md 时生成的合并产物
├── skills/                      # 自制 skill 源
│   └── <name>/SKILL.md
└── docs/install-design.md
```

### catalog.yaml vs local.yaml
| 文件 | 提交 | 作用 |
|---|---|---|
| `catalog.yaml` | ✅ | 全量已知技能清单（homemade + external，homemade 支持 `default: true\|false`）与 `instructions` 元数据。所有机器共享。 |
| `local.yaml` | ❌ | 本机选择：`selected`（开启哪些技能）、`machine_local`（本机独有）与 `instructions`（开关与可选 `extras`）。机器独特性靠它。 |

## 两条不变量
1. **已知性**：本机已装的每个 skill ∈ catalog ∪ local.machine_local。违反 → 漂移报告。
2. **选择合法**：local.selected 的每个 name ∈ catalog ∪ local.machine_local。违反 → 警告 + 剔除。

## 首次使用（新机器 clone 后）

仓库路径随意，不绑定 `~/agent-skills`（脚本按自身位置定位 catalog/skills/instructions）。

```bash
git clone git@github.com:lixiaoqi-LXQ/agent-skills.git ~/agent-skills   # 路径随意
cd ~/agent-skills
./install.sh init --target all    # 交互式生成本机 local.yaml（默认仅勾选 default: true 的自制项）
./install.sh sync --target all    # 一键同步全部 CLI 的技能与用户级 AGENTS.md / CLAUDE.md
```

`init` 会进交互式选择：
1. **已安装（非停用项）** → 固定开启（仅展示）；
2. **默认开启的自制 skill（`default: true`）** → 默认开启，可输入序号关闭；
3. **归档/可选自制 skill（`default: false`）与外部 skill** → 默认关闭，逐一确认 `[y/N]`。

> 非 TTY（管道/脚本）环境 `init` 不交互，仅默认开启 `default: true` 的自制 skill 及已安装的外部纳管项；可手动编辑 `local.yaml` 后 `sync`。

## 命令一览

```bash
./install.sh scan --target all       # 扫描本机全 CLI 技能与用户级说明状态，不改任何东西
./install.sh init --target all       # 生成本机 local.yaml
./install.sh init --no-interactive   # 非交互：仅 default: true 自制项默认开
./install.sh plan --target all       # 打印 diff 计划（技能 + 说明），不执行
./install.sh apply --target all      # 执行 diff（幂等、可重入）
./install.sh sync --target all       # 日常一键：若无 local.yaml 先按默认生成，再 apply
./install.sh sync --target all --dry-run  # 只打印不执行
```

所有命令均支持 `--target agents|claude|codex|agy|all`：

| target | 技能目录 | 用户级说明文件 | 说明 |
|---|---|---|---|
| `all` | `~/.agents/skills`、`~/.claude/skills`、`~/.gemini/config/skills` | `~/.codex/AGENTS.md`、`~/.claude/CLAUDE.md`、`~/.gemini/config/AGENTS.md` | **推荐**；一键覆盖 Codex、Claude Code、Antigravity，并清理 `~/.codex/skills` 中未选中的仓库软链接（不碰第三方普通目录或外部插件软链接） |
| `agents` | `~/.agents/skills` | 默认不改（加 `--with-instructions` 同步全部 3 份） | Codex 与 Antigravity 共享标准目录 |
| `claude` | `~/.claude/skills` | `~/.claude/CLAUDE.md` | 默认值，兼容旧用法；额外管理 Claude plugin |
| `codex` | `~/.codex/skills` | `~/.codex/AGENTS.md` | Codex 专用目录 |
| `agy` | `~/.gemini/config/skills` | `~/.gemini/config/AGENTS.md` | Antigravity (`agy`) 用户级全局目录 |

环境变量覆盖：
- `AGENT_SKILLS_TARGET`：设置默认 target。
- `AGENT_SKILLS_AGENTS_DIR` / `AGENT_SKILLS_CLAUDE_DIR` / `AGENT_SKILLS_CODEX_DIR` / `AGENT_SKILLS_AGY_DIR`：按目标覆盖技能目录。
- `AGENT_SKILLS_DIR`（通用覆盖）与 `CLAUDE_SKILLS_DIR`（`claude` 旧兼容）继续有效。
- `AGENT_SKILLS_CODEX_INSTRUCTIONS` / `AGENT_SKILLS_CLAUDE_INSTRUCTIONS` / `AGENT_SKILLS_AGY_INSTRUCTIONS`：按目标覆盖用户级说明文件路径。

模糊类（普通目录、无 `.git`、非 symlink）脚本**只报告、永不自动改动**。归类判断由 Agent 与用户确认，结果写回 `catalog.yaml` / `local.yaml`，再 `sync` 应用。

## 用户级全局说明（AGENTS.md / CLAUDE.md）

在 `local.yaml` 中通过 `instructions` 块控制（缺省默认开启 `enabled: true, extras: []`）：

```yaml
instructions:
  enabled: true
  extras: []          # 例如在共享 GPU 服务器上填: [device-lock]
```

- **直接软链接模式**：当 `extras` 为空且不存在 `instructions/local.md` 时，直接将 `~/.codex/AGENTS.md`、`~/.claude/CLAUDE.md`、`~/.gemini/config/AGENTS.md` 软链接到 `<repo>/instructions/AGENTS.md`，日常 `git pull` 后立即对全部 CLI 生效。
- **合并渲染模式**：当启用了 `extras`（如共享 GPU 机器启用 `device-lock`）或存在 gitignored 的 `instructions/local.md` 时，自动拼接生成 `<repo>/.build/AGENTS.md` 并统一软链接到该文件。
- **安全备份**：若目标路径已存在内容不同的普通文件，替换前自动备份为同目录下的 `<filename>.bak`（若 `.bak` 已存在则带时间戳后缀），不静默丢失旧配置。

## 日常维护

- 开/关某 skill 或说明片段：编辑本机 `local.yaml`，再 `./install.sh sync --target all`。
- 拉取更新：`git pull && ./install.sh sync --target all`。
- 仓库搬家：homemade 与 instructions symlink 存绝对路径，搬家后从新位置重跑 `./install.sh sync --target all` 刷新即可。

## 三类技能的安装方式
| 类别 | 安装 |
|---|---|
| homemade | `ln -s` 仓库 `skills/<name>` → 目标 skills 目录；`git pull` 即更新 |
| git 外部 | `git clone --depth 1 <url>`（monorepo 用 `subdir` 走 sparse-checkout） |
| plugin 外部 | 仅 `claude`（或 `all` 中的 `claude`）：`claude plugin marketplace add` + `claude plugin install`（on/off = enable/disable） |

## 新增自制 skill
1. 在 `skills/<name>/` 写 `SKILL.md`（YAML frontmatter: `name`, `description`）。
2. `catalog.yaml` 的 `homemade` 加一条：`name` / `path` / `default`（缺省 `true`）/ `desc`。
3. 本机 `local.yaml` 的 `selected` 加上 name，再 `./install.sh sync --target all`。
