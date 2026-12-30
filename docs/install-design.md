# agent-skills 安装脚本设计

> 目标：跨机器、跨 Agent 运行时（Codex、Claude Code、Antigravity `agy`）同步 skill 与用户级全局说明（`AGENTS.md` / `CLAUDE.md`），同时保持每台机器的独特性（GPU skill、共享 GPU 锁规则只在对应机器开启）。

## 0. 运行时目标

安装器通过 `--target` 选择同步目标：

| target | 技能目录 | 用户级说明 | 备注 |
|---|---|---|---|
| `agents` | `~/.agents/skills` | 默认不改（加 `--with-instructions` 同步 3 份） | Codex / Antigravity 共享目录 |
| `claude` | `~/.claude/skills` | `~/.claude/CLAUDE.md` | 默认值，兼容旧用法；额外管理 Claude plugin |
| `codex` | `~/.codex/skills` | `~/.codex/AGENTS.md` | Codex 专用目录 |
| `agy` | `~/.gemini/config/skills` | `~/.gemini/config/AGENTS.md` | Antigravity (`agy`) 全局目录 |
| `all` | `agents` + `claude` + `agy` | `codex` + `claude` + `agy` | 一键同步全 CLI，同时清理 `~/.codex/skills` 中指向本仓库 `skills/` 的未选中软链接 |

环境变量支持：
- `AGENT_SKILLS_TARGET` 设置默认 target；
- `AGENT_SKILLS_AGENTS_DIR` / `AGENT_SKILLS_CLAUDE_DIR` / `AGENT_SKILLS_CODEX_DIR` / `AGENT_SKILLS_AGY_DIR` 分别覆盖各目标技能目录（优先级高于通用 `AGENT_SKILLS_DIR` 和旧兼容变量 `CLAUDE_SKILLS_DIR`）；
- `AGENT_SKILLS_CODEX_INSTRUCTIONS` / `AGENT_SKILLS_CLAUDE_INSTRUCTIONS` / `AGENT_SKILLS_AGY_INSTRUCTIONS` 覆盖各 CLI 的用户级说明文件路径。

homemade 与 git 类适用于所有目标。plugin 类依赖 `claude plugin`，只在 `claude` 目标（或 `all` 中的 `claude` 子目标）扫描和应用；单独运行非 `claude` 目标时在计划中提示并跳过。
> 引擎实现见 `install.py`，`install.sh` 是启动器。

## 1. 仓库结构

```
agent-skills/
├── catalog.yaml                 # 【提交】技能与用户级说明总目录，跨机器共享的事实来源
├── local.yaml                   # 【gitignore】本机选择（selected + machine_local + instructions）
├── local.yaml.example           # 【提交】local.yaml 样例
├── install.sh                   # 启动器 → exec python3 install.py
├── install.py                   # 引擎：扫描 / 分类 / diff-apply / 说明渲染
├── instructions/                # 用户级全局说明源
│   ├── AGENTS.md                # 基础跨 CLI 偏好说明
│   ├── optional/                # 按机器可选片段（如 device-lock.md）
│   └── local.md                 # 【gitignore】本机自定义追加片段
├── .build/                      # 【gitignore】合并渲染输出（.build/AGENTS.md）
├── skills/                      # 自制 skill 源
│   └── <name>/SKILL.md
└── docs/install-design.md
```

两个配置文件的职责严格分离：

| 文件 | 提交？ | 职责 |
|---|---|---|
| `catalog.yaml` | ✅ | 全量已知技能清单（自制 + 外部）与 `instructions` 元数据。所有机器共享。 |
| `local.yaml` | ❌ | 本机的选择：`selected`、`machine_local` 以及 `instructions`（开关与 `extras`）。 |

## 2. catalog.yaml schema

```yaml
version: 1
instructions:
  base: instructions/AGENTS.md
  optional:
    - name: device-lock
      path: instructions/optional/device-lock.md
      desc: 共享 CPU/GPU 服务器统一文件锁（~/device.lock + flock）
homemade:
  - name: orca-visual-explainer       # key，全 catalog 唯一
    path: skills/orca-visual-explainer # 相对仓库根
    default: true                     # 可选，缺省 true；false 表示归档/按需开启
    desc: 在 Orca 中用空间关系与状态变化解释机制、架构和方案差异
external:
  - name: frontend-slides
    kind: git                         # git | plugin
    url: https://github.com/zarazhangrui/frontend-slides.git
    # subdir: ...                     # 可选，monorepo 时 sparse-checkout 此子目录
    desc: HTML 演示文稿生成
  - name: superpowers                 # plugin 类示例
    kind: plugin
    marketplace: anthropics/claude-plugins-official
    id: superpowers@claude-plugins-official
    desc: TDD/debugging 等工作流 skill 集
```

字段规则：
- `name` 是全 catalog 的唯一 key（homemade 和 external 之间也不能重名）。
- `homemade[].default`：布尔值，缺省为 `true`。`init` 与首次 `sync` 仅将 `default: true` 的 homemade 默认写入 `selected`，避免把已停用/归档技能重新拉回。
- `kind`：homemade 隐含；external 必须是 `git` 或 `plugin`。
- `instructions.base` 为基础说明文件路径；`instructions.optional` 为按需拼接的可选片段列表。

## 3. local.yaml schema

```yaml
selected:                # 开启的技能 name 列表（必须能在 catalog 或 machine_local 解析）
  - orca-visual-explainer
  - notify-user
  - xhs-hiking-route-planning
machine_local: []        # 本机发现的、未进共享 catalog 的技能
instructions:            # 缺省默认 enabled: true, extras: []
  enabled: true
  extras: []             # 例如共享 GPU 服务器填: [device-lock]
```

## 4. 两条不变量（脚本必须维护）

- **I1（已知性）**：本机已安装的每个 skill ∈ catalog ∪ local.machine_local。
  若违反（装了 catalog/machine_local 都没有的）→ 漂移，进入「漂移报告」流程。
- **I2（选择合法性）**：local.selected 的每个 name ∈ catalog ∪ local.machine_local。
  若违反（选了个不存在的）→ 警告并从 selected 剔除。

## 5. 用户级全局说明同步机制

1. **直接软链接模式**：当 `instructions.extras` 为空且仓库中不存在非空 `instructions/local.md` 时，直接将各 CLI 说明路径软链接到 `<repo>/instructions/AGENTS.md`，日常 `git pull` 即自动生效。
2. **合并渲染模式**：当启用了 `extras` 或存在非空 `instructions/local.md` 时，按 `base → extras → local.md` 顺序拼接写入 `<repo>/.build/AGENTS.md`，再将各 CLI 说明路径统一软链接到 `<repo>/.build/AGENTS.md`。
3. **安全备份**：若目标路径存在内容不同的普通文件（或指向仓库外部且内容不同的软链接），替换前先移动备份为同目录下的 `<filename>.bak`（若 `.bak` 已存在则使用 `<filename>.bak.<YYYYMMDD-HHMMSS>`），绝不静默覆盖旧文件。指向本仓库 `instructions/` 或 `.build/` 的软链接在模式切换时直接重链，不产生多余 `.bak`。
4. **关闭开关**：当 `instructions.enabled: false` 时，仅移除指向本仓库的说明软链接，不碰用户自行维护的普通文件。

## 6. 分类决策树（扫描已装 skill 时）

```
一个已装 skill：
├─ 在目标 skills/<name> 且是 symlink
│   ├─ 指向本仓库 skills/  → homemade（我们的）          [已知，归 catalog.homemade]
│   └─ 指向别处            → git 外部（被 link 进来）     [按 name 匹配 catalog.external]
├─ 在目标 skills/<name> 且有 .git
│   └─ remote 可读         → git 外部                     [按 name 匹配 catalog.external]
├─ 出现在 plugin list --json (id = plugin@marketplace)
│   └─                     → plugin 外部                  [按 id 匹配 catalog.external kind=plugin]
└─ 目标 skills/<name> 普通目录、无 .git、非 link
    └─                     → 模糊（ambiguous）            [进入漂移报告，不动它]
```

## 7. 三类技能的安装矩阵

| 类别 | 安装 | 更新 | 卸载 | on/off（diff-apply） |
|---|---|---|---|---|
| **homemade** | `ln -s` 仓库 `skills/<name>` → 目标 skills 目录 | `git pull`（仓库即源） | `rm` symlink | 建/删 symlink |
| **git 外部** | `git clone --depth 1 <url>` 进目标 skills 目录（有 subdir 则 sparse-checkout 后只放子目录） | `git -C <name> pull` | `rm -rf` | clone / rm |
| **plugin 外部** | 仅 Claude：`claude plugin marketplace add <marketplace>` + `claude plugin install <id>` | `claude plugin update <plugin>` | `claude plugin uninstall <plugin>` | `enable` / `disable` |

## 8. 状态机（install.py 子命令）

```
./install.sh scan --target all    # 扫描本机技能与用户级说明，输出分类 + 漂移报告，不改任何东西
./install.sh init --target all    # 交互式生成本机 local.yaml（非 TTY 仅选 default: true 自制项）
./install.sh plan --target all    # 计算技能 + 说明 diff，打印计划，不执行
./install.sh apply --target all   # 执行 plan（幂等、可重入）。加 --dry-run 只打印不执行
./install.sh sync --target all    # 日常一键：若无 local.yaml 先按默认生成，再 apply
```

### 「只管我们管的」原则（安全）

为避免误删用户手动装的东西，卸载仅在以下情况发生：
- symlink 且指向本仓库 `skills/`；
- 目标 `skills/<name>` 有 `.git` 且 name ∈ catalog.external(kind=git)；
- plugin id ∈ catalog.external(kind=plugin)。

在 `--target all` 下，对 `~/.codex/skills` 也只清理「指向本仓库 `skills/` 且未在 `selected` 中的软链接」，绝不碰第三方普通目录或其他外部插件软链接。**普通目录（模糊类）永远不碰**，哪怕 name 碰巧匹配。
