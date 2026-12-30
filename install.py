#!/usr/bin/env python3
"""agent-skills 安装引擎。

把 catalog.yaml（共享清单）+ local.yaml（本机选择）描述的技能集与用户级全局说明
（AGENTS.md / CLAUDE.md），同步到本机 Agent 运行时（共享目录、Claude Code、Codex、
Antigravity `agy` 或 `all` 全量模式）。确定性、幂等、可重入。

设计见 docs/install-design.md。本文件只做确定性执行；模糊判断（搜源、外部/自制
归类）留给 Agent + 用户，结果落回 catalog.yaml / local.yaml，再重跑本脚本应用。
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    import yaml  # type: ignore
except ImportError:
    print("[install] 缺少 PyYAML，尝试安装：pip install --user pyyaml", file=sys.stderr)
    rc = subprocess.call([sys.executable, "-m", "pip", "install", "--user", "pyyaml"])
    if rc != 0:
        sys.exit("PyYAML 安装失败，请手动 `pip install --user pyyaml` 后重试。")
    import yaml  # type: ignore  # noqa: F811

# ─── 路径与运行时目标 ──────────────────────────────────────────────────────────
REPO_DIR = Path(__file__).resolve().parent
CATALOG_PATH = REPO_DIR / "catalog.yaml"
LOCAL_PATH = REPO_DIR / "local.yaml"
SKILLS_SRC_DIR = REPO_DIR / "skills"
RUNTIME_TARGET = "claude"

VALID_TARGETS = ("agents", "claude", "codex", "agy", "all")
ALL_SKILL_TARGETS = ("agents", "claude", "agy")
ALL_INSTRUCTION_TARGETS = ("codex", "claude", "agy")

TARGET_SKILLS_ENV = {
    "agents": "AGENT_SKILLS_AGENTS_DIR",
    "claude": "AGENT_SKILLS_CLAUDE_DIR",
    "codex": "AGENT_SKILLS_CODEX_DIR",
    "agy": "AGENT_SKILLS_AGY_DIR",
}

TARGET_INSTRUCTIONS_ENV = {
    "codex": "AGENT_SKILLS_CODEX_INSTRUCTIONS",
    "claude": "AGENT_SKILLS_CLAUDE_INSTRUCTIONS",
    "agy": "AGENT_SKILLS_AGY_INSTRUCTIONS",
}


def skills_dir_for(target: str, home: Path | None = None) -> Path:
    """返回单个目标运行时的 skill 目录；目标专属变量 > 通用变量 > 旧兼容变量 > 默认路径。"""
    specific_env = TARGET_SKILLS_ENV.get(target)
    if specific_env and os.environ.get(specific_env):
        return Path(os.environ[specific_env]).expanduser()
    generic = os.environ.get("AGENT_SKILLS_DIR")
    if generic:
        return Path(generic).expanduser()
    if target == "claude" and os.environ.get("CLAUDE_SKILLS_DIR"):
        return Path(os.environ["CLAUDE_SKILLS_DIR"]).expanduser()
    root = home or Path.home()
    roots = {
        "agents": root / ".agents" / "skills",
        "claude": root / ".claude" / "skills",
        "codex": root / ".codex" / "skills",
        "agy": root / ".gemini" / "config" / "skills",
    }
    return roots[target]


def instructions_path_for(target: str, home: Path | None = None) -> Path | None:
    """返回目标 CLI 的用户级说明文件路径；无对应路径的目标（如 agents）返回 None。"""
    env_key = TARGET_INSTRUCTIONS_ENV.get(target)
    if not env_key:
        return None
    if os.environ.get(env_key):
        return Path(os.environ[env_key]).expanduser()
    root = home or Path.home()
    paths = {
        "codex": root / ".codex" / "AGENTS.md",
        "claude": root / ".claude" / "CLAUDE.md",
        "agy": root / ".gemini" / "config" / "AGENTS.md",
    }
    return paths[target]


def active_skill_targets(target: str) -> tuple[str, ...]:
    if target == "all":
        return ALL_SKILL_TARGETS
    return (target,)


def active_instruction_targets(
    target: str, with_instructions: bool = False
) -> tuple[str, ...]:
    if target == "all":
        return ALL_INSTRUCTION_TARGETS
    if target in TARGET_INSTRUCTIONS_ENV:
        return (target,)
    if target == "agents" and with_instructions:
        return ALL_INSTRUCTION_TARGETS
    return ()


SKILLS_DIR = skills_dir_for(RUNTIME_TARGET)


def configure_runtime(target: str) -> None:
    global RUNTIME_TARGET, SKILLS_DIR
    RUNTIME_TARGET = target
    SKILLS_DIR = skills_dir_for("agents" if target == "all" else target)


def _is_path_inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _resolve_symlink(link: Path) -> Path:
    raw = Path(os.readlink(link))
    if not raw.is_absolute():
        return (link.parent / raw).resolve()
    return raw.resolve()


# ─── 加载配置 ──────────────────────────────────────────────────────────────────
def _normalize_instructions_catalog(raw: dict | None) -> dict:
    if not isinstance(raw, dict):
        return {"base": None, "optional": {}}
    base = raw.get("base")
    optional: dict[str, dict] = {}
    raw_opt = raw.get("optional")
    if isinstance(raw_opt, list):
        for entry in raw_opt:
            if isinstance(entry, dict) and entry.get("name") and entry.get("path"):
                optional[entry["name"]] = entry
    elif isinstance(raw_opt, dict):
        for name, val in raw_opt.items():
            if isinstance(val, str):
                optional[name] = {"name": name, "path": val, "desc": ""}
            elif isinstance(val, dict) and val.get("path"):
                optional[name] = {"name": name, **val}
    return {"base": base, "optional": optional}


def load_catalog() -> dict:
    with CATALOG_PATH.open(encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    homemade = {}
    for e in data.get("homemade") or []:
        if "name" in e:
            homemade[e["name"]] = e
    external = {}
    for e in data.get("external") or []:
        if "name" in e:
            external[e["name"]] = e
    # 同名冲突检测（homemade vs external）
    clash = set(homemade) & set(external)
    if clash:
        sys.exit(f"[catalog] name 同时出现在 homemade 和 external：{sorted(clash)}")
    instructions = _normalize_instructions_catalog(data.get("instructions"))
    return {"homemade": homemade, "external": external, "instructions": instructions}


def _normalize_instructions_local(raw: dict | None) -> dict:
    if not isinstance(raw, dict):
        return {"enabled": True, "extras": []}
    return {
        "enabled": bool(raw.get("enabled", True)),
        "extras": [str(x) for x in (raw.get("extras") or [])],
    }


def load_local() -> dict | None:
    if not LOCAL_PATH.exists():
        return None
    with LOCAL_PATH.open(encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    ml = {}
    for e in data.get("machine_local") or []:
        if "name" in e:
            ml[e["name"]] = e
    return {
        "selected": data.get("selected") or [],
        "machine_local": ml,
        "instructions": _normalize_instructions_local(data.get("instructions")),
    }


def write_local(
    selected: list[str],
    machine_local: dict,
    instructions: dict | None = None,
) -> None:
    ml_list = [dict(v) for v in machine_local.values()]
    instr = _normalize_instructions_local(instructions)
    data = {
        "selected": selected,
        "machine_local": ml_list,
        "instructions": instr,
    }
    with LOCAL_PATH.open("w", encoding="utf-8") as f:
        yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False)


def default_homemade_names(catalog: dict) -> list[str]:
    """返回 catalog 中默认启用（default != false）的自制技能名列表。"""
    return [
        n for n, e in catalog["homemade"].items()
        if bool(e.get("default", True))
    ]


def is_default_disabled_homemade(name: str, catalog: dict) -> bool:
    entry = catalog["homemade"].get(name)
    return entry is not None and not bool(entry.get("default", True))


# ─── 解析：name → 安装规格 ────────────────────────────────────────────────────
def resolve(name: str, catalog: dict, local: dict | None) -> dict | None:
    """把一个 name 解析成安装规格 {kind, ...}。"""
    if name in catalog["homemade"]:
        e = catalog["homemade"][name]
        return {"kind": "homemade", "name": name, "path": REPO_DIR / e["path"]}
    if name in catalog["external"]:
        return {"kind": "external", "name": name, **catalog["external"][name]}
    if local and name in local["machine_local"]:
        e = local["machine_local"][name]
        kind = e.get("kind", "git")
        return {"kind": kind, "name": name, **e}
    return None


# ─── 扫描本机已装 ──────────────────────────────────────────────────────────────
def run_json(cmd: list[str]) -> list | dict:
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return []
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return []


def _git_remote(path: Path) -> str | None:
    try:
        return subprocess.check_output(
            ["git", "-C", str(path), "remote", "get-url", "origin"],
            stderr=subprocess.DEVNULL,
        ).decode().strip() or None
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def scan_installed(
    catalog: dict,
    target: str | None = None,
    skills_dir: Path | None = None,
) -> list[dict]:
    """扫描单个目标运行时的已装技能。返回 list of dict。"""
    eff_target = target or RUNTIME_TARGET
    eff_skills_dir = (
        skills_dir
        if skills_dir is not None
        else (
            SKILLS_DIR
            if eff_target == RUNTIME_TARGET and eff_target != "all"
            else skills_dir_for(eff_target)
        )
    )
    items: list[dict] = []

    # 1) 当前运行时的 skills 目录
    if eff_skills_dir.exists():
        for p in sorted(eff_skills_dir.iterdir()):
            if p.name.startswith("."):
                continue
            if p.is_symlink():
                target_path = _resolve_symlink(p)
                ours = _is_path_inside(target_path, SKILLS_SRC_DIR)
                if not ours and not p.is_dir():
                    continue
                name = p.name
                items.append({
                    "name": name,
                    "kind": "homemade" if ours else "git",
                    "managed": ours or name in catalog["external"],
                    "source": str(target_path),
                    "detail": "symlink→repo" if ours else "symlink→external",
                    "target": eff_target,
                    "skills_dir": str(eff_skills_dir),
                })
            elif p.is_dir():
                name = p.name
                if (p / ".git").exists():
                    remote = _git_remote(p)
                    items.append({
                        "name": name,
                        "kind": "git",
                        "managed": name in catalog["external"],
                        "source": remote or "(git, no remote)",
                        "detail": "git clone",
                        "target": eff_target,
                        "skills_dir": str(eff_skills_dir),
                    })
                else:
                    items.append({
                        "name": name,
                        "kind": "ambiguous",
                        "managed": False,
                        "source": str(p),
                        "detail": "普通目录，无 .git，非 link（需人工归类）",
                        "target": eff_target,
                        "skills_dir": str(eff_skills_dir),
                    })

    # 2) Claude Code 独有的 plugin 系统
    plugin_entries = (
        run_json(["claude", "plugin", "list", "--json"])
        if eff_target == "claude"
        else []
    )
    for entry in plugin_entries:
        pid = entry.get("id") or ""
        if "@" not in pid:
            continue
        plugin = pid.split("@", 1)[0]
        # name 优先用 catalog 里 id 匹配到的条目名；否则用 plugin 名
        cat_name = None
        for n, e in catalog["external"].items():
            if e.get("kind") == "plugin" and e.get("id") == pid:
                cat_name = n
                break
        name = cat_name or plugin
        items.append({
            "name": name,
            "kind": "plugin",
            "managed": cat_name is not None,
            "source": pid,
            "enabled": entry.get("enabled", True),
            "detail": f"plugin {pid} ({'on' if entry.get('enabled', True) else 'off'})",
            "target": "claude",
        })
    return items


def scan_codex_repo_symlinks(skills_dir: Path | None = None) -> list[dict]:
    """扫描 ~/.codex/skills 中仅指向本仓库 skills/ 的 homemade 软链接（用于 all 模式清理）。"""
    eff_dir = skills_dir if skills_dir is not None else skills_dir_for("codex")
    items: list[dict] = []
    if not eff_dir.exists():
        return items
    for p in sorted(eff_dir.iterdir()):
        if p.name.startswith(".") or not p.is_symlink():
            continue
        target_path = _resolve_symlink(p)
        if _is_path_inside(target_path, SKILLS_SRC_DIR):
            items.append({
                "name": p.name,
                "kind": "homemade",
                "managed": True,
                "source": str(target_path),
                "detail": "symlink→repo (codex)",
                "target": "codex",
                "skills_dir": str(eff_dir),
            })
    return items


# ─── 用户级全局说明（AGENTS.md / CLAUDE.md）──────────────────────────────────
def _is_repo_instructions_target(path: Path) -> bool:
    instr_dir = REPO_DIR / "instructions"
    build_dir = REPO_DIR / ".build"
    return _is_path_inside(path, instr_dir) or _is_path_inside(path, build_dir)


def _next_backup_path(dest: Path) -> Path:
    bak = dest.with_name(dest.name + ".bak")
    if not bak.exists() and not bak.is_symlink():
        return bak
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    cand = dest.with_name(f"{dest.name}.bak.{ts}")
    idx = 1
    while cand.exists() or cand.is_symlink():
        cand = dest.with_name(f"{dest.name}.bak.{ts}.{idx}")
        idx += 1
    return cand


def scan_instructions(targets: tuple[str, ...]) -> list[dict]:
    """扫描目标 CLI 的用户级说明文件状态。"""
    results: list[dict] = []
    for t in targets:
        dest = instructions_path_for(t)
        if dest is None:
            continue
        if dest.is_symlink():
            resolved = _resolve_symlink(dest)
            ours = _is_repo_instructions_target(resolved)
            results.append({
                "target": t,
                "dest": str(dest),
                "status": "linked-repo" if ours else "linked-external",
                "source": str(resolved),
                "exists": dest.exists(),
            })
        elif dest.exists():
            results.append({
                "target": t,
                "dest": str(dest),
                "status": "file",
                "source": str(dest),
                "exists": True,
            })
        else:
            results.append({
                "target": t,
                "dest": str(dest),
                "status": "missing",
                "source": "",
                "exists": False,
            })
    return results


def build_instructions_plan(
    catalog: dict,
    local: dict,
    targets: tuple[str, ...],
) -> dict:
    """计算用户级全局说明（AGENTS.md / CLAUDE.md）的同步计划。"""
    cat_instr = catalog.get("instructions") or {}
    base_rel = cat_instr.get("base")
    if not targets or not base_rel:
        return {
            "enabled": False,
            "mode": "unconfigured",
            "source": None,
            "extras": [],
            "has_local": False,
            "needs_render": False,
            "rendered_content": None,
            "warnings": [],
            "actions": [],
        }

    local_instr = _normalize_instructions_local(local.get("instructions"))
    enabled = local_instr["enabled"]
    warnings: list[str] = []

    if not enabled:
        actions = []
        for t in targets:
            dest = instructions_path_for(t)
            if dest is None:
                continue
            if dest.is_symlink() and _is_repo_instructions_target(_resolve_symlink(dest)):
                actions.append({
                    "target": t,
                    "dest": dest,
                    "action": "remove",
                    "backup": False,
                    "source": None,
                    "current": str(_resolve_symlink(dest)),
                })
            else:
                actions.append({
                    "target": t,
                    "dest": dest,
                    "action": "noop",
                    "backup": False,
                    "source": None,
                    "current": None,
                })
        return {
            "enabled": False,
            "mode": "disabled",
            "source": None,
            "extras": [],
            "has_local": False,
            "needs_render": False,
            "rendered_content": None,
            "warnings": warnings,
            "actions": actions,
        }

    base_path = (REPO_DIR / base_rel).resolve()
    if not base_path.is_file():
        raise SystemExit(f"[!] instructions base 文件不存在：{base_path}")
    base_text = base_path.read_text(encoding="utf-8")

    optional_map = cat_instr.get("optional") or {}
    valid_extras: list[str] = []
    extra_texts: list[str] = []
    for name in local_instr["extras"]:
        entry = optional_map.get(name)
        if not entry:
            warnings.append(f"instructions.extras 引用了未知片段：{name}（已跳过）")
            continue
        p = (REPO_DIR / entry["path"]).resolve()
        if not p.is_file():
            warnings.append(f"instructions 片段文件不存在：{p}（已跳过）")
            continue
        valid_extras.append(name)
        extra_texts.append(p.read_text(encoding="utf-8"))

    local_md = REPO_DIR / "instructions" / "local.md"
    local_text = ""
    has_local = False
    if local_md.is_file():
        raw_local = local_md.read_text(encoding="utf-8")
        if raw_local.strip():
            has_local = True
            local_text = raw_local

    if valid_extras or has_local:
        mode = "rendered"
        parts = [base_text.rstrip()]
        parts.extend(t.rstrip() for t in extra_texts)
        if has_local:
            parts.append(local_text.rstrip())
        rendered_content = "\n\n".join(parts) + "\n"
        source_path = (REPO_DIR / ".build" / "AGENTS.md").resolve()
        needs_render = (
            not source_path.is_file()
            or source_path.read_text(encoding="utf-8") != rendered_content
        )
        desired_content = rendered_content
    else:
        mode = "direct"
        rendered_content = None
        source_path = base_path
        needs_render = False
        desired_content = base_text

    actions = []
    for t in targets:
        dest = instructions_path_for(t)
        if dest is None:
            continue
        if dest.is_symlink():
            cur = _resolve_symlink(dest)
            if cur == source_path:
                actions.append({
                    "target": t,
                    "dest": dest,
                    "action": "noop",
                    "backup": False,
                    "source": source_path,
                    "current": str(cur),
                })
            elif _is_repo_instructions_target(cur):
                actions.append({
                    "target": t,
                    "dest": dest,
                    "action": "relink",
                    "backup": False,
                    "source": source_path,
                    "current": str(cur),
                })
            else:
                diff = True
                if dest.is_file():
                    try:
                        diff = dest.read_text(encoding="utf-8") != desired_content
                    except OSError:
                        diff = True
                actions.append({
                    "target": t,
                    "dest": dest,
                    "action": "relink",
                    "backup": diff,
                    "source": source_path,
                    "current": str(cur),
                })
        elif dest.exists():
            try:
                existing_text = dest.read_text(encoding="utf-8")
                diff = existing_text != desired_content
            except OSError:
                diff = True
            actions.append({
                "target": t,
                "dest": dest,
                "action": "relink",
                "backup": diff,
                "source": source_path,
                "current": "普通文件",
            })
        else:
            actions.append({
                "target": t,
                "dest": dest,
                "action": "link",
                "backup": False,
                "source": source_path,
                "current": None,
            })

    return {
        "enabled": True,
        "mode": mode,
        "source": source_path,
        "extras": valid_extras,
        "has_local": has_local,
        "needs_render": needs_render,
        "rendered_content": rendered_content,
        "warnings": warnings,
        "actions": actions,
    }


def apply_instructions_plan(instr_plan: dict, dry: bool) -> list[Path]:
    """应用 instructions 计划，返回新生成的备份文件路径列表。"""
    backups: list[Path] = []
    if instr_plan["needs_render"] and instr_plan["source"] is not None:
        out_path: Path = instr_plan["source"]
        print(f"[+] 渲染用户级说明 {out_path}")
        if not dry:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(instr_plan["rendered_content"], encoding="utf-8")

    for act in instr_plan["actions"]:
        action = act["action"]
        if action == "noop":
            continue
        dest: Path = act["dest"]
        if action == "remove":
            print(f"[-] 移除说明软链接 [{act['target']}] {dest}")
            sh(["rm", "-f", str(dest)], dry)
            continue

        if not dry:
            dest.parent.mkdir(parents=True, exist_ok=True)
        if act["backup"]:
            bak = _next_backup_path(dest)
            print(f"[!] 备份旧说明文件 [{act['target']}] {dest} → {bak}")
            sh(["mv", str(dest), str(bak)], dry)
            backups.append(bak)
        elif dest.exists() or dest.is_symlink():
            sh(["rm", "-f", str(dest)], dry)

        print(f"[+] 链接说明文件 [{act['target']}] {dest} → {act['source']}")
        sh(["ln", "-s", str(act["source"]), str(dest)], dry)
    return backups


# ─── 安装/卸载原语 ─────────────────────────────────────────────────────────────
def sh(cmd: list[str], dry: bool, check: bool = True) -> int:
    print("  $ " + " ".join(cmd))
    if dry:
        return 0
    rc = subprocess.call(cmd)
    if check and rc != 0:
        raise SystemExit(f"[!] 命令失败 (rc={rc})：{' '.join(cmd)}")
    return rc


def install_one(
    spec: dict,
    dry: bool,
    target: str | None = None,
    skills_dir: Path | None = None,
) -> None:
    eff_target = target or spec.get("target") or RUNTIME_TARGET
    eff_dir = (
        skills_dir
        if skills_dir is not None
        else (
            Path(spec["skills_dir"])
            if spec.get("skills_dir")
            else (
                SKILLS_DIR
                if eff_target == RUNTIME_TARGET and eff_target != "all"
                else skills_dir_for(eff_target)
            )
        )
    )
    kind = spec["kind"]
    name = spec["name"]
    dest = eff_dir / name
    if not dry:
        eff_dir.mkdir(parents=True, exist_ok=True)

    if kind == "homemade":
        src = Path(spec["path"])
        if not src.exists():
            raise SystemExit(f"[!] 自制 skill 源不存在：{src}")
        if dest.exists() or dest.is_symlink():
            sh(["rm", "-rf", str(dest)], dry)
        sh(["ln", "-s", str(src), str(dest)], dry)

    elif kind == "git":
        url = spec["url"]
        subdir = spec.get("subdir")
        if dest.exists() or dest.is_symlink():
            print(f"  ~ {name} 已存在，跳过 clone（如需重装请先移除 {dest}）")
            return
        if subdir:
            tmp = Path(tempfile.mkdtemp(prefix=f"agent-skills-{name}-"))
            try:
                sh(["git", "clone", "--depth", "1", "--filter=blob:none",
                    "--sparse", url, str(tmp)], dry)
                sh(["git", "-C", str(tmp), "sparse-checkout", "set", subdir], dry)
                sub_src = tmp / subdir
                if not dry and not sub_src.exists():
                    raise SystemExit(f"[!] 子目录不存在：{sub_src}")
                sh(["mv", str(sub_src), str(dest)], dry)
            finally:
                if not dry:
                    shutil.rmtree(tmp, ignore_errors=True)
        else:
            sh(["git", "clone", "--depth", "1", url, str(dest)], dry)

    elif kind == "plugin":
        if eff_target != "claude":
            raise SystemExit("[!] plugin 安装仅支持 Claude Code 目标")
        mp = spec.get("marketplace")
        pid = spec.get("id") or f"{name}@{mp}"
        if mp:
            # 幂等：marketplace add 容忍「已存在」
            sh(["claude", "plugin", "marketplace", "add", mp], dry, check=False)
        sh(["claude", "plugin", "install", pid], dry, check=False)
    else:
        raise SystemExit(f"[!] 未知 kind：{kind}")


def remove_one(
    item: dict,
    dry: bool,
    target: str | None = None,
    skills_dir: Path | None = None,
) -> None:
    """移除一个「我们管的」已装项。"""
    eff_target = target or item.get("target") or RUNTIME_TARGET
    eff_dir = (
        skills_dir
        if skills_dir is not None
        else (
            Path(item["skills_dir"])
            if item.get("skills_dir")
            else (
                SKILLS_DIR
                if eff_target == RUNTIME_TARGET and eff_target != "all"
                else skills_dir_for(eff_target)
            )
        )
    )
    kind = item["kind"]
    name = item["name"]
    if kind == "homemade" or kind == "git":
        dest = eff_dir / name
        sh(["rm", "-rf", str(dest)], dry)
    elif kind == "plugin":
        if eff_target != "claude":
            return
        # on/off 语义：deselect → disable（不 uninstall，保留可再开）
        sh(["claude", "plugin", "disable", item["source"].split("@")[0]], dry, check=False)


def enable_plugin(spec: dict, dry: bool, target: str | None = None) -> None:
    eff_target = target or spec.get("target") or RUNTIME_TARGET
    if eff_target != "claude":
        return
    pid = spec.get("id") or spec["name"]
    sh(["claude", "plugin", "enable", pid.split("@")[0]], dry, check=False)


# ─── 计划构建 ──────────────────────────────────────────────────────────────────
def _resolve_desired(
    catalog: dict,
    local: dict,
    target: str,
    include_plugins_warning: bool = True,
) -> tuple[set[str], list[str]]:
    desired_names = list(local["selected"]) + list(local["machine_local"].keys())
    warnings: list[str] = []
    valid_desired: list[str] = []
    for n in desired_names:
        spec = resolve(n, catalog, local)
        if spec is None:
            warnings.append(f"selected/machine_local 引用了未知技能：{n}（已剔除）")
        elif spec["kind"] == "plugin" and target != "claude":
            if include_plugins_warning:
                warnings.append(
                    f"{n} 是 Claude plugin，仅支持 Claude Code；当前 {target} 目标已跳过"
                )
        else:
            valid_desired.append(n)
    return set(valid_desired), warnings


def build_plan(
    catalog: dict,
    local: dict,
    target: str | None = None,
    skills_dir: Path | None = None,
    include_plugins_warning: bool = True,
) -> dict:
    """计算单个目标的 skill diff。返回 {to_install, to_remove, to_enable, warnings, drift}。"""
    eff_target = target or RUNTIME_TARGET
    eff_dir = (
        skills_dir
        if skills_dir is not None
        else (
            SKILLS_DIR
            if eff_target == RUNTIME_TARGET and eff_target != "all"
            else skills_dir_for(eff_target)
        )
    )
    items = (
        scan_installed(catalog)
        if target is None and skills_dir is None
        else scan_installed(catalog, target=eff_target, skills_dir=eff_dir)
    )
    installed_by_name = {}
    for i in items:
        installed_by_name[i["name"]] = i

    desired_set, warnings = _resolve_desired(
        catalog, local, eff_target, include_plugins_warning=include_plugins_warning
    )

    # 漂移：已装但未纳管（不在 catalog 也不在 machine_local）
    drift = []
    for i in items:
        if i["managed"]:
            continue
        if i["name"] in local["machine_local"]:
            continue
        drift.append(i)

    to_install, to_enable = [], []
    for n in sorted(desired_set):
        spec = resolve(n, catalog, local)  # type: ignore[arg-type]
        if spec is None:
            continue
        spec_with_target = {**spec, "target": eff_target, "skills_dir": str(eff_dir)}
        inst = installed_by_name.get(n)
        if inst is None:
            to_install.append(spec_with_target)
        elif (
            spec["kind"] == "homemade"
            and inst["kind"] == "homemade"
            and inst["managed"]
            and Path(inst["source"]).resolve() != Path(spec["path"]).resolve()
        ):
            to_install.append(spec_with_target)
        elif spec["kind"] == "plugin" and not inst.get("enabled", True):
            to_enable.append(spec_with_target)

    to_remove = []
    for i in items:
        if not i["managed"]:
            continue  # 不是我们管的，绝不碰
        if i["name"] in desired_set:
            continue
        to_remove.append(i)

    return {
        "target": eff_target,
        "skills_dir": str(eff_dir),
        "to_install": to_install,
        "to_remove": to_remove,
        "to_enable": to_enable,
        "warnings": warnings,
        "drift": drift,
    }


def build_full_plan(
    catalog: dict,
    local: dict,
    target: str | None = None,
    with_instructions: bool = False,
) -> dict:
    """构建完整计划（支持单目标与 --target all，包含技能与用户级说明）。"""
    eff_target = target or RUNTIME_TARGET
    skill_plans: list[dict] = []
    seen_warnings: set[str] = set()
    warnings: list[str] = []

    def _add_warnings(ws: list[str]) -> None:
        for w in ws:
            if w not in seen_warnings:
                seen_warnings.add(w)
                warnings.append(w)

    if eff_target == "all":
        for t in ALL_SKILL_TARGETS:
            p = build_plan(
                catalog,
                local,
                target=t,
                include_plugins_warning=(t == "claude"),
            )
            _add_warnings(p["warnings"])
            skill_plans.append(p)
        desired_all, _ = _resolve_desired(
            catalog, local, "codex", include_plugins_warning=False
        )
        codex_cleanup = [
            i for i in scan_codex_repo_symlinks()
            if i["name"] not in desired_all
        ]
    else:
        p = build_plan(catalog, local, target=eff_target)
        _add_warnings(p["warnings"])
        skill_plans.append(p)
        codex_cleanup = []

    instr_targets = active_instruction_targets(eff_target, with_instructions)
    instr_plan = build_instructions_plan(catalog, local, instr_targets)
    _add_warnings(instr_plan["warnings"])

    return {
        "target": eff_target,
        "skill_plans": skill_plans,
        "codex_cleanup": codex_cleanup,
        "instructions": instr_plan,
        "warnings": warnings,
    }


def has_full_plan_changes(full_plan: dict) -> bool:
    for p in full_plan["skill_plans"]:
        if p["to_install"] or p["to_remove"] or p["to_enable"]:
            return True
    if full_plan["codex_cleanup"]:
        return True
    instr = full_plan["instructions"]
    if instr["needs_render"]:
        return True
    if any(a["action"] != "noop" for a in instr["actions"]):
        return True
    return False


# ─── 打印输出 ──────────────────────────────────────────────────────────────────
def print_plan(plan: dict) -> None:
    if plan["warnings"]:
        print("── 警告 ──")
        for w in plan["warnings"]:
            print(f"  ! {w}")
        print()
    if plan["to_install"]:
        print("── 待安装 ──")
        for s in plan["to_install"]:
            extra = s.get("url") or s.get("id") or s.get("path", "")
            print(f"  + {s['name']:<30} {s['kind']:<8} {extra}")
        print()
    if plan["to_enable"]:
        print("── 待启用（plugin）──")
        for s in plan["to_enable"]:
            print(f"  ⏻ {s['name']}")
        print()
    if plan["to_remove"]:
        print("── 待移除/禁用 ──")
        for i in plan["to_remove"]:
            print(f"  - {i['name']:<30} {i['kind']}")
        print()
    if plan["drift"]:
        print("── 漂移（需人工归类，本次不处理）──")
        for i in plan["drift"]:
            print(f"  ? {i['name']:<45} {i['kind']:<10} {i['source']}")
        print()
    if not (plan["to_install"] or plan["to_remove"] or plan["to_enable"]):
        print("（无变更，已是期望态）")


def print_instructions_plan(instr_plan: dict) -> None:
    if instr_plan["mode"] == "unconfigured":
        return
    mode_desc = {
        "direct": f"直接软链接 → {instr_plan['source']}",
        "rendered": (
            f"合并渲染 → {instr_plan['source']}"
            f"（extras={instr_plan['extras']}, local={instr_plan['has_local']}）"
        ),
        "disabled": "已关闭（enabled: false）",
    }.get(instr_plan["mode"], instr_plan["mode"])
    print(f"── 用户级说明（instructions：{mode_desc}）──")
    if instr_plan["needs_render"]:
        print(f"  + 渲染 {instr_plan['source']}")
    for act in instr_plan["actions"]:
        dest = act["dest"]
        tag = act["target"]
        if act["action"] == "noop":
            print(f"  ✓ [{tag:<6}] {dest}（已是期望态）")
        elif act["action"] == "remove":
            print(f"  - [{tag:<6}] 移除软链接 {dest}")
        elif act["action"] in ("link", "relink"):
            bak_note = "（先备份旧文件为 .bak）" if act["backup"] else ""
            print(f"  + [{tag:<6}] {dest} → {act['source']}{bak_note}")
    print()


def print_full_plan(full_plan: dict) -> None:
    if full_plan["warnings"]:
        print("── 警告 ──")
        for w in full_plan["warnings"]:
            print(f"  ! {w}")
        print()

    multi = len(full_plan["skill_plans"]) > 1
    for p in full_plan["skill_plans"]:
        if multi:
            print(f"=== 目标：{p['target']}（{p['skills_dir']}）===")
        has_local_change = bool(p["to_install"] or p["to_remove"] or p["to_enable"])
        if p["to_install"]:
            print("── 待安装 ──")
            for s in p["to_install"]:
                extra = s.get("url") or s.get("id") or s.get("path", "")
                print(f"  + {s['name']:<30} {s['kind']:<8} {extra}")
            print()
        if p["to_enable"]:
            print("── 待启用（plugin）──")
            for s in p["to_enable"]:
                print(f"  ⏻ {s['name']}")
            print()
        if p["to_remove"]:
            print("── 待移除/禁用 ──")
            for i in p["to_remove"]:
                print(f"  - {i['name']:<30} {i['kind']}")
            print()
        if p["drift"]:
            print("── 漂移（需人工归类，本次不处理）──")
            for i in p["drift"]:
                print(f"  ? {i['name']:<45} {i['kind']:<10} {i['source']}")
            print()
        if multi and not has_local_change:
            print("  （技能无变更）\n")

    if full_plan["codex_cleanup"]:
        print(f"── 清理 ~/.codex/skills 中未选中的仓库软链接（{skills_dir_for('codex')}）──")
        for i in full_plan["codex_cleanup"]:
            print(f"  - {i['name']:<30} {i['source']}")
        print()

    print_instructions_plan(full_plan["instructions"])

    if not has_full_plan_changes(full_plan):
        print("（无变更，已是期望态）")


def apply_full_plan(full_plan: dict, dry: bool) -> None:
    if dry:
        print("[dry-run] 未执行任何改动。")
        return
    if not has_full_plan_changes(full_plan):
        return
    print("=== 执行 ===")
    for p in full_plan["skill_plans"]:
        for spec in p["to_install"]:
            print(f"[+] [{p['target']}] 安装 {spec['name']} ({spec['kind']})")
            install_one(spec, dry, target=p["target"], skills_dir=Path(p["skills_dir"]))
        for spec in p["to_enable"]:
            print(f"[⏻] [{p['target']}] 启用 {spec['name']}")
            enable_plugin(spec, dry, target=p["target"])
        for item in p["to_remove"]:
            print(f"[-] [{p['target']}] 移除 {item['name']} ({item['kind']})")
            remove_one(item, dry, target=p["target"], skills_dir=Path(p["skills_dir"]))
    for item in full_plan["codex_cleanup"]:
        print(f"[-] [codex] 清理未选中仓库软链接 {item['name']}")
        remove_one(item, dry, target="codex", skills_dir=Path(item["skills_dir"]))
    apply_instructions_plan(full_plan["instructions"], dry)
    print("=== 完成 ===")


# ─── 子命令 ────────────────────────────────────────────────────────────────────
def _print_scan_target(target: str, items: list[dict], ml_names: set[str]) -> bool:
    print(f"=== 扫描结果（target: {target}, skills dir: {skills_dir_for(target)}）===\n")
    managed = [i for i in items if i["managed"]]
    ml_items = [i for i in items if (not i["managed"]) and i["name"] in ml_names]
    drift = [i for i in items if (not i["managed"]) and i["name"] not in ml_names]
    for tag, group in [
        ("已纳管 (catalog)", managed),
        ("本机登记 (machine_local)", ml_items),
        ("漂移 (未登记)", drift),
    ]:
        if not group:
            continue
        print(f"── {tag} ──")
        for i in group:
            star = "✓" if i["managed"] else ("~" if i["name"] in ml_names else "?")
            print(f"  {star} {i['name']:<45} {i['kind']:<10} {i['source']}")
        print()
    return bool(drift)


def cmd_scan(args) -> int:
    catalog = load_catalog()
    local = load_local()
    ml_names = set((local or {}).get("machine_local", {}))
    skill_targets = active_skill_targets(RUNTIME_TARGET)
    instr_targets = active_instruction_targets(
        RUNTIME_TARGET, getattr(args, "with_instructions", False)
    )

    if args.json:
        if RUNTIME_TARGET == "all":
            payload = {
                "skills": {t: scan_installed(catalog, target=t) for t in skill_targets},
                "codex_repo_symlinks": scan_codex_repo_symlinks(),
                "instructions": scan_instructions(instr_targets),
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(json.dumps(scan_installed(catalog, target=RUNTIME_TARGET), ensure_ascii=False, indent=2))
        return 0

    any_drift = False
    for t in skill_targets:
        items = scan_installed(catalog, target=t)
        if _print_scan_target(t, items, ml_names):
            any_drift = True

    if RUNTIME_TARGET == "all":
        codex_links = scan_codex_repo_symlinks()
        if codex_links:
            print(f"=== ~/.codex/skills 中的仓库软链接（{skills_dir_for('codex')}）===\n")
            for i in codex_links:
                print(f"  ✓ {i['name']:<45} {i['kind']:<10} {i['source']}")
            print()

    if instr_targets:
        instr_items = scan_instructions(instr_targets)
        print("=== 用户级说明（instructions）===\n")
        for it in instr_items:
            mark = "✓" if it["status"] == "linked-repo" else ("-" if it["status"] == "missing" else "?")
            detail = it["source"] or "(不存在)"
            print(f"  {mark} [{it['target']:<6}] {it['dest']} [{it['status']}] {detail}")
        print()

    if any_drift:
        print("[!] 漂移项需人工归类（外部→找源登记 catalog；自制→问是否装进仓库）。")
        print("    模糊（ambiguous）项脚本永不自动改动。")
    return 0


def _scan_active_items(catalog: dict, target: str) -> list[dict]:
    all_items: list[dict] = []
    for t in active_skill_targets(target):
        all_items.extend(scan_installed(catalog, target=t))
    return all_items


def _default_selected(catalog: dict, items: list[dict]) -> list[str]:
    """根据 catalog.default 与已安装纳管项生成默认 selected（不自动拉回 default: false 自制项）。"""
    selected: list[str] = list(default_homemade_names(catalog))
    seen = set(selected)
    installed_managed = {
        i["name"] for i in items
        if i["managed"] and not is_default_disabled_homemade(i["name"], catalog)
    }
    for n in catalog["external"]:
        if n in installed_managed and n not in seen:
            selected.append(n)
            seen.add(n)
    return selected


def ensure_local(catalog: dict) -> dict:
    """无 local.yaml 时，按扫描生成一份（仅 default: true homemade + 已装 catalog external）。"""
    if LOCAL_PATH.exists():
        local = load_local()
        if local is None:
            local = {
                "selected": [],
                "machine_local": {},
                "instructions": {"enabled": True, "extras": []},
            }
            write_local([], {}, local["instructions"])
        return local
    items = _scan_active_items(catalog, RUNTIME_TARGET)
    selected = _default_selected(catalog, items)
    instructions = {"enabled": True, "extras": []}
    write_local(selected, {}, instructions)
    print(f"[init] 已生成 {LOCAL_PATH}（selected={len(selected)}）")
    return {
        "selected": selected,
        "machine_local": {},
        "instructions": instructions,
    }


def _parse_indices(ans: str, n: int) -> set[int]:
    """把 "1,3" 解析成 0-based 下标集合；越界/非法忽略。"""
    out: set[int] = set()
    for tok in ans.replace("，", ",").split(","):
        tok = tok.strip()
        if tok.isdigit():
            i = int(tok) - 1
            if 0 <= i < n:
                out.add(i)
    return out


def interactive_init(catalog: dict, items: list[dict]) -> list[str]:
    """TTY 交互式生成 selected。分三段：
    (A) 已安装（非 default: false 自制）→ 固定开启，仅展示；
    (B) 自制未装（default: true）→ 默认开，可选关闭；
    (C) 外部未装与 default: false 自制 → 默认关，逐一确认。"""
    installed_managed = {
        i["name"] for i in items
        if i["managed"] and not is_default_disabled_homemade(i["name"], catalog)
    }
    installed_any = {i["name"] for i in items}
    selected: set[str] = set(installed_managed)  # (A) 固定开

    if installed_managed:
        print("\n[已安装 · 固定开启]")
        for n in sorted(installed_managed):
            print(f"  • {n}")

    # (B) 自制未装（default: true）：默认开，可关
    b = [n for n in default_homemade_names(catalog) if n not in installed_any]
    if b:
        print("\n[自制 skill · 默认开启，可选关闭]")
        for i, n in enumerate(b, 1):
            print(f"  {i}. {n} — {catalog['homemade'][n].get('desc', '')}")
        ans = input("  输入要【关闭】的序号（逗号分隔，回车=全部保留）> ").strip()
        off = _parse_indices(ans, len(b))
        for i, n in enumerate(b):
            if i not in off:
                selected.add(n)
            else:
                print(f"  ✗ 关闭 {n}")

    # (C1) 默认关闭的自制 skill：逐一确认
    opt_hm = [
        n for n in catalog["homemade"]
        if is_default_disabled_homemade(n, catalog)
    ]
    if opt_hm:
        print("\n[可选/归档自制 skill · 默认关闭，逐一确认]")
        for n in opt_hm:
            e = catalog["homemade"][n]
            print(f"  · {n} [homemade] {e.get('desc', '')}")
            ans = input("    启用? [y/N] > ").strip().lower()
            if ans == "y":
                selected.add(n)

    # (C2) 外部未装：逐一确认
    c = [n for n in catalog["external"] if n not in installed_any]
    if c:
        print("\n[外部 skill · 默认关闭，逐一确认]")
        for n in c:
            e = catalog["external"][n]
            extra = e.get("url") or e.get("id") or ""
            print(f"  · {n} [{e.get('kind', '')}] {extra}")
            print(f"    {e.get('desc', '')}")
            ans = input("    启用? [y/N] > ").strip().lower()
            if ans == "y":
                selected.add(n)
    return sorted(selected)


def cmd_init(args) -> int:
    catalog = load_catalog()
    with_instr = getattr(args, "with_instructions", False)
    if LOCAL_PATH.exists():
        print(f"[init] {LOCAL_PATH} 已存在，跳过。如需重建请先删除它。")
        local = load_local() or {
            "selected": [],
            "machine_local": {},
            "instructions": {"enabled": True, "extras": []},
        }
        print_full_plan(build_full_plan(catalog, local, with_instructions=with_instr))
        return 0

    items = _scan_active_items(catalog, RUNTIME_TARGET)
    tty = sys.stdin.isatty() and sys.stdout.isatty()
    if not args.no_interactive and tty:
        print("=== agent-skills 初始化（交互式）===\n")
        selected = interactive_init(catalog, items)
    elif args.no_interactive:
        print("[init] --no-interactive：default=true 自制项默认开，其余默认关。")
        selected = _default_selected(catalog, items)
    else:
        print("[init] 非交互终端（无 TTY）：default=true 自制项默认开，其余默认关。")
        print("      需要 TTY 才能交互选择；或手动编辑 local.yaml。")
        selected = _default_selected(catalog, items)
    instructions = {"enabled": True, "extras": []}
    write_local(selected, {}, instructions)
    print(f"\n[init] 已生成 {LOCAL_PATH}（selected={len(selected)}）")
    local = {
        "selected": selected,
        "machine_local": {},
        "instructions": instructions,
    }
    print_full_plan(build_full_plan(catalog, local, with_instructions=with_instr))
    return 0


def cmd_plan(args) -> int:
    catalog = load_catalog()
    local = load_local()
    if local is None:
        print("[plan] 无 local.yaml，请先 `./install.sh init`。")
        return 1
    full_plan = build_full_plan(
        catalog,
        local,
        with_instructions=getattr(args, "with_instructions", False),
    )
    print_full_plan(full_plan)
    return 0


def cmd_apply(args) -> int:
    catalog = load_catalog()
    local = load_local()
    if local is None:
        print("[apply] 无 local.yaml，请先 `./install.sh init`。")
        return 1
    full_plan = build_full_plan(
        catalog,
        local,
        with_instructions=getattr(args, "with_instructions", False),
    )
    print_full_plan(full_plan)
    apply_full_plan(full_plan, args.dry_run)
    return 0


def cmd_sync(args) -> int:
    catalog = load_catalog()
    local = ensure_local(catalog)  # 无则生成；有则加载
    full_plan = build_full_plan(
        catalog,
        local,
        with_instructions=getattr(args, "with_instructions", False),
    )
    print_full_plan(full_plan)
    apply_full_plan(full_plan, args.dry_run)
    return 0


# ─── CLI ───────────────────────────────────────────────────────────────────────
def main() -> int:
    ap = argparse.ArgumentParser(
        prog="install.sh", description="agent-skills 同步引擎"
    )
    # --dry-run / --target 通过 parent 挂到每个子命令，便于 `sync --target all --dry-run` 这样的顺序。
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument("-n", "--dry-run", action="store_true", help="只打印，不改动")
    parent.add_argument(
        "--target",
        choices=VALID_TARGETS,
        default=os.environ.get("AGENT_SKILLS_TARGET", "claude"),
        help="安装目标（agents|claude|codex|agy|all；默认 claude；all 同步全 CLI 技能与用户级说明）",
    )
    parent.add_argument(
        "--with-instructions",
        action="store_true",
        help="在 --target agents 下同时同步全部 CLI 的用户级说明文件（all/codex/claude/agy 默认已包含）",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", parents=[parent], help="扫描本机，输出分类 + 漂移报告")
    p_scan.add_argument("--json", action="store_true", help="JSON 输出")
    p_scan.set_defaults(func=cmd_scan)

    p_init = sub.add_parser("init", parents=[parent], help="生成本机 local.yaml（交互式选择要开启的 skill）")
    p_init.add_argument("--no-interactive", action="store_true", help="不交互：default=true 自制项默认开、其余默认关")
    p_init.set_defaults(func=cmd_init)
    sub.add_parser("plan", parents=[parent], help="打印 diff 计划，不执行").set_defaults(func=cmd_plan)
    sub.add_parser("apply", parents=[parent], help="执行 diff").set_defaults(func=cmd_apply)
    sub.add_parser("sync", parents=[parent], help="= init(若需) + apply").set_defaults(func=cmd_sync)

    args = ap.parse_args()
    configure_runtime(args.target)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
