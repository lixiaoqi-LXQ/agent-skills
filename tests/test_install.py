import contextlib
import importlib.util
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml


REPO_ROOT = Path(__file__).parents[1]
SPEC = importlib.util.spec_from_file_location(
    "agent_skills_install", REPO_ROOT / "install.py"
)
install = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(install)


def _setup_fake_repo(tmp: Path) -> dict[str, Path]:
    """在临时目录构造一个最小隔离仓库（含 catalog、skills、instructions）。"""
    repo = tmp / "repo"
    (repo / "skills" / "alpha").mkdir(parents=True)
    (repo / "skills" / "alpha" / "SKILL.md").write_text("---\nname: alpha\n---\n", encoding="utf-8")
    (repo / "skills" / "beta").mkdir(parents=True)
    (repo / "skills" / "beta" / "SKILL.md").write_text("---\nname: beta\n---\n", encoding="utf-8")
    (repo / "skills" / "deprecated-skill").mkdir(parents=True)
    (repo / "skills" / "deprecated-skill" / "SKILL.md").write_text(
        "---\nname: deprecated-skill\n---\n", encoding="utf-8"
    )
    (repo / "instructions" / "optional").mkdir(parents=True)
    (repo / "instructions" / "AGENTS.md").write_text(
        "# Base Instructions\n\nKeep answers concise.\n", encoding="utf-8"
    )
    (repo / "instructions" / "optional" / "device-lock.md").write_text(
        "## Device Lock\n\nUse flock on ~/device.lock.\n", encoding="utf-8"
    )
    catalog_data = {
        "version": 1,
        "instructions": {
            "base": "instructions/AGENTS.md",
            "optional": [
                {
                    "name": "device-lock",
                    "path": "instructions/optional/device-lock.md",
                    "desc": "shared lock",
                }
            ],
        },
        "homemade": [
            {"name": "alpha", "path": "skills/alpha", "default": True, "desc": "a"},
            {"name": "beta", "path": "skills/beta", "desc": "b (default omitted -> true)"},
            {
                "name": "deprecated-skill",
                "path": "skills/deprecated-skill",
                "default": False,
                "desc": "off by default",
            },
        ],
        "external": [
            {
                "name": "superpowers",
                "kind": "plugin",
                "marketplace": "anthropics/claude-plugins-official",
                "id": "superpowers@claude-plugins-official",
                "desc": "plugin",
            }
        ],
    }
    (repo / "catalog.yaml").write_text(
        yaml.safe_dump(catalog_data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    home = tmp / "home"
    home.mkdir()
    return {"repo": repo, "home": home}


@contextlib.contextmanager
def _isolated_env(repo: Path, home: Path):
    env = {
        "HOME": str(home),
        "AGENT_SKILLS_AGENTS_DIR": str(home / ".agents" / "skills"),
        "AGENT_SKILLS_CLAUDE_DIR": str(home / ".claude" / "skills"),
        "AGENT_SKILLS_CODEX_DIR": str(home / ".codex" / "skills"),
        "AGENT_SKILLS_AGY_DIR": str(home / ".gemini" / "config" / "skills"),
        "AGENT_SKILLS_CODEX_INSTRUCTIONS": str(home / ".codex" / "AGENTS.md"),
        "AGENT_SKILLS_CLAUDE_INSTRUCTIONS": str(home / ".claude" / "CLAUDE.md"),
        "AGENT_SKILLS_AGY_INSTRUCTIONS": str(home / ".gemini" / "config" / "AGENTS.md"),
    }
    with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
        install, "REPO_DIR", repo
    ), mock.patch.object(
        install, "CATALOG_PATH", repo / "catalog.yaml"
    ), mock.patch.object(
        install, "LOCAL_PATH", repo / "local.yaml"
    ), mock.patch.object(
        install, "SKILLS_SRC_DIR", repo / "skills"
    ), mock.patch.object(
        install, "run_json", return_value=[]
    ):
        yield


class RuntimeTargetTests(unittest.TestCase):
    def test_default_runtime_paths(self):
        home = Path("/tmp/example-home")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                install.skills_dir_for("agents", home), home / ".agents" / "skills"
            )
            self.assertEqual(
                install.skills_dir_for("claude", home), home / ".claude" / "skills"
            )
            self.assertEqual(
                install.skills_dir_for("codex", home), home / ".codex" / "skills"
            )
            self.assertEqual(
                install.skills_dir_for("agy", home),
                home / ".gemini" / "config" / "skills",
            )
            self.assertEqual(
                install.instructions_path_for("codex", home),
                home / ".codex" / "AGENTS.md",
            )
            self.assertEqual(
                install.instructions_path_for("claude", home),
                home / ".claude" / "CLAUDE.md",
            )
            self.assertEqual(
                install.instructions_path_for("agy", home),
                home / ".gemini" / "config" / "AGENTS.md",
            )
            self.assertIsNone(install.instructions_path_for("agents", home))

    def test_generic_override_wins_and_legacy_override_is_claude_only(self):
        home = Path("/tmp/example-home")
        with mock.patch.dict(
            os.environ,
            {"AGENT_SKILLS_DIR": "/tmp/shared", "CLAUDE_SKILLS_DIR": "/tmp/old"},
            clear=True,
        ):
            self.assertEqual(install.skills_dir_for("codex", home), Path("/tmp/shared"))
        with mock.patch.dict(
            os.environ, {"CLAUDE_SKILLS_DIR": "/tmp/old"}, clear=True
        ):
            self.assertEqual(install.skills_dir_for("claude", home), Path("/tmp/old"))
            self.assertEqual(
                install.skills_dir_for("codex", home), home / ".codex" / "skills"
            )
        with mock.patch.dict(
            os.environ,
            {
                "AGENT_SKILLS_DIR": "/tmp/shared",
                "AGENT_SKILLS_AGY_DIR": "/tmp/custom-agy",
                "AGENT_SKILLS_AGY_INSTRUCTIONS": "/tmp/custom-agy-agents.md",
            },
            clear=True,
        ):
            self.assertEqual(
                install.skills_dir_for("agy", home), Path("/tmp/custom-agy")
            )
            self.assertEqual(
                install.instructions_path_for("agy", home),
                Path("/tmp/custom-agy-agents.md"),
            )

    def test_non_claude_plan_skips_claude_plugins_with_warning(self):
        catalog = {
            "homemade": {},
            "external": {
                "superpowers": {
                    "name": "superpowers",
                    "kind": "plugin",
                    "id": "superpowers@example",
                }
            },
        }
        local = {"selected": ["superpowers"], "machine_local": {}}
        with mock.patch.object(install, "RUNTIME_TARGET", "codex"), mock.patch.object(
            install, "scan_installed", return_value=[]
        ):
            plan = install.build_plan(catalog, local)

        self.assertEqual(plan["to_install"], [])
        self.assertEqual(len(plan["warnings"]), 1)
        self.assertIn("仅支持 Claude Code", plan["warnings"][0])


class CliTests(unittest.TestCase):
    def test_target_option_configures_runtime_before_command(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            install, "cmd_scan", return_value=0
        ) as cmd_scan, mock.patch(
            "sys.argv", ["install.sh", "scan", "--target", "codex"]
        ), mock.patch.dict(os.environ, {"HOME": tmp}, clear=True):
            self.assertEqual(install.main(), 0)

        cmd_scan.assert_called_once()
        self.assertEqual(install.RUNTIME_TARGET, "codex")
        self.assertEqual(install.SKILLS_DIR, Path(tmp) / ".codex" / "skills")


class MultiCliAndInstructionsTests(unittest.TestCase):
    def test_default_false_homemade_excluded_from_init_and_sync(self):
        with tempfile.TemporaryDirectory() as td:
            paths = _setup_fake_repo(Path(td))
            repo, home = paths["repo"], paths["home"]
            # 预先放一个旧的 deprecated-skill 仓库软链接，验证不会被 init 重新塞进 selected
            claude_skills = home / ".claude" / "skills"
            claude_skills.mkdir(parents=True)
            os.symlink(
                repo / "skills" / "deprecated-skill",
                claude_skills / "deprecated-skill",
            )
            with _isolated_env(repo, home), contextlib.redirect_stdout(io.StringIO()):
                with mock.patch(
                    "sys.argv", ["install.sh", "init", "--no-interactive", "--target", "all"]
                ):
                    self.assertEqual(install.main(), 0)
                local = install.load_local()
                assert local is not None
                self.assertEqual(set(local["selected"]), {"alpha", "beta"})
                self.assertNotIn("deprecated-skill", local["selected"])
                self.assertEqual(
                    local["instructions"], {"enabled": True, "extras": []}
                )

    def test_target_all_syncs_all_clis_and_cleans_only_unselected_codex_repo_links(self):
        with tempfile.TemporaryDirectory() as td:
            paths = _setup_fake_repo(Path(td))
            repo, home = paths["repo"], paths["home"]
            codex_skills = home / ".codex" / "skills"
            codex_skills.mkdir(parents=True)
            # 1) 未选中的本仓库软链接 -> 应被清理
            os.symlink(
                repo / "skills" / "deprecated-skill",
                codex_skills / "deprecated-skill",
            )
            # 2) 已选中的本仓库软链接 -> 应保留
            os.symlink(repo / "skills" / "alpha", codex_skills / "alpha")
            # 3) 第三方普通目录 -> 绝不能碰
            third_party = codex_skills / "third-party-tool"
            third_party.mkdir()
            (third_party / "SKILL.md").write_text("keep me", encoding="utf-8")
            # 4) 外部插件软链接 -> 绝不能碰
            ext_src = Path(td) / "external-plugin-dir"
            ext_src.mkdir()
            os.symlink(ext_src, codex_skills / "ext-plugin")

            # claude 中也残留 deprecated-skill 软链接 -> 应被清理
            claude_skills = home / ".claude" / "skills"
            claude_skills.mkdir(parents=True)
            os.symlink(
                repo / "skills" / "deprecated-skill",
                claude_skills / "deprecated-skill",
            )

            with _isolated_env(repo, home), contextlib.redirect_stdout(io.StringIO()):
                with mock.patch("sys.argv", ["install.sh", "sync", "--target", "all"]):
                    self.assertEqual(install.main(), 0)

                # 三个 CLI 技能目录均已创建软链接
                for base_dir in (
                    home / ".agents" / "skills",
                    home / ".claude" / "skills",
                    home / ".gemini" / "config" / "skills",
                ):
                    for name in ("alpha", "beta"):
                        link = base_dir / name
                        self.assertTrue(link.is_symlink(), f"missing symlink {link}")
                        self.assertEqual(
                            link.resolve(), (repo / "skills" / name).resolve()
                        )
                    self.assertFalse((base_dir / "deprecated-skill").exists())
                    self.assertFalse((base_dir / "deprecated-skill").is_symlink())

                # codex 目录仅清除了未选中的仓库软链接，其他完整保留
                self.assertFalse((codex_skills / "deprecated-skill").is_symlink())
                self.assertTrue((codex_skills / "alpha").is_symlink())
                self.assertTrue((third_party / "SKILL.md").is_file())
                self.assertTrue((codex_skills / "ext-plugin").is_symlink())

                # 三个 CLI 用户级说明均直接软链接到 instructions/AGENTS.md
                expected_base = (repo / "instructions" / "AGENTS.md").resolve()
                for instr_dest in (
                    home / ".codex" / "AGENTS.md",
                    home / ".claude" / "CLAUDE.md",
                    home / ".gemini" / "config" / "AGENTS.md",
                ):
                    self.assertTrue(instr_dest.is_symlink())
                    self.assertEqual(instr_dest.resolve(), expected_base)

                # 幂等性检查：二次 plan 无待执行变更
                catalog = install.load_catalog()
                local = install.load_local()
                assert local is not None
                plan2 = install.build_full_plan(catalog, local, target="all")
                self.assertFalse(install.has_full_plan_changes(plan2))

    def test_instructions_backup_regular_file_and_collision_suffix(self):
        with tempfile.TemporaryDirectory() as td:
            paths = _setup_fake_repo(Path(td))
            repo, home = paths["repo"], paths["home"]
            codex_md = home / ".codex" / "AGENTS.md"
            claude_md = home / ".claude" / "CLAUDE.md"
            codex_md.parent.mkdir(parents=True)
            claude_md.parent.mkdir(parents=True)
            codex_md.write_text("old codex rules\n", encoding="utf-8")
            claude_md.write_text("old claude rules\n", encoding="utf-8")

            with _isolated_env(repo, home), contextlib.redirect_stdout(io.StringIO()):
                with mock.patch("sys.argv", ["install.sh", "sync", "--target", "all"]):
                    self.assertEqual(install.main(), 0)

                self.assertEqual(
                    (home / ".codex" / "AGENTS.md.bak").read_text(encoding="utf-8"),
                    "old codex rules\n",
                )
                self.assertEqual(
                    (home / ".claude" / "CLAUDE.md.bak").read_text(encoding="utf-8"),
                    "old claude rules\n",
                )
                self.assertTrue(codex_md.is_symlink())
                self.assertTrue(claude_md.is_symlink())

                # 若 .bak 已存在且再次遇到新的普通文件，生成带时间戳的新备份而不覆盖原 .bak
                codex_md.unlink()
                codex_md.write_text("second regular file\n", encoding="utf-8")
                with mock.patch("sys.argv", ["install.sh", "sync", "--target", "codex"]):
                    self.assertEqual(install.main(), 0)

                self.assertEqual(
                    (home / ".codex" / "AGENTS.md.bak").read_text(encoding="utf-8"),
                    "old codex rules\n",
                )
                ts_baks = list((home / ".codex").glob("AGENTS.md.bak.*"))
                self.assertEqual(len(ts_baks), 1)
                self.assertEqual(
                    ts_baks[0].read_text(encoding="utf-8"), "second regular file\n"
                )
                self.assertTrue(codex_md.is_symlink())

    def test_instructions_extras_and_local_md_rendering_and_direct_relink(self):
        with tempfile.TemporaryDirectory() as td:
            paths = _setup_fake_repo(Path(td))
            repo, home = paths["repo"], paths["home"]
            with _isolated_env(repo, home), contextlib.redirect_stdout(io.StringIO()):
                install.write_local(
                    ["alpha"],
                    {},
                    {"enabled": True, "extras": ["device-lock"]},
                )
                with mock.patch("sys.argv", ["install.sh", "sync", "--target", "all"]):
                    self.assertEqual(install.main(), 0)

                built = (repo / ".build" / "AGENTS.md").resolve()
                self.assertTrue(built.is_file())
                content = built.read_text(encoding="utf-8")
                self.assertIn("# Base Instructions", content)
                self.assertIn("## Device Lock", content)
                for dest in (
                    home / ".codex" / "AGENTS.md",
                    home / ".claude" / "CLAUDE.md",
                    home / ".gemini" / "config" / "AGENTS.md",
                ):
                    self.assertTrue(dest.is_symlink())
                    self.assertEqual(dest.resolve(), built)

                # 二次 plan 幂等
                catalog = install.load_catalog()
                local = install.load_local()
                assert local is not None
                self.assertFalse(
                    install.has_full_plan_changes(
                        install.build_full_plan(catalog, local, target="all")
                    )
                )

                # 新增 gitignored instructions/local.md -> 触发重渲染并追加在末尾
                local_md = repo / "instructions" / "local.md"
                local_md.write_text("## Local Machine Note\n\nOnly here.\n", encoding="utf-8")
                plan_after_local = install.build_full_plan(catalog, local, target="all")
                self.assertTrue(plan_after_local["instructions"]["needs_render"])
                with mock.patch("sys.argv", ["install.sh", "sync", "--target", "all"]):
                    self.assertEqual(install.main(), 0)
                self.assertIn("## Local Machine Note", built.read_text(encoding="utf-8"))

                # 切回无 extras 且无 local.md -> 直接重链回 instructions/AGENTS.md，且不产生 .bak
                local_md.unlink()
                install.write_local(["alpha"], {}, {"enabled": True, "extras": []})
                with mock.patch("sys.argv", ["install.sh", "sync", "--target", "all"]):
                    self.assertEqual(install.main(), 0)
                base_md = (repo / "instructions" / "AGENTS.md").resolve()
                self.assertEqual((home / ".codex" / "AGENTS.md").resolve(), base_md)
                self.assertFalse((home / ".codex" / "AGENTS.md.bak").exists())

    def test_agy_single_target_syncs_only_agy(self):
        with tempfile.TemporaryDirectory() as td:
            paths = _setup_fake_repo(Path(td))
            repo, home = paths["repo"], paths["home"]
            with _isolated_env(repo, home), contextlib.redirect_stdout(io.StringIO()):
                with mock.patch("sys.argv", ["install.sh", "sync", "--target", "agy"]):
                    self.assertEqual(install.main(), 0)
                self.assertTrue((home / ".gemini" / "config" / "skills" / "alpha").is_symlink())
                self.assertTrue((home / ".gemini" / "config" / "AGENTS.md").is_symlink())
                self.assertFalse((home / ".claude" / "skills").exists())
                self.assertFalse((home / ".codex" / "AGENTS.md").exists())

    def test_instructions_disabled_only_removes_repo_symlink(self):
        with tempfile.TemporaryDirectory() as td:
            paths = _setup_fake_repo(Path(td))
            repo, home = paths["repo"], paths["home"]
            codex_md = home / ".codex" / "AGENTS.md"
            claude_md = home / ".claude" / "CLAUDE.md"
            codex_md.parent.mkdir(parents=True)
            claude_md.parent.mkdir(parents=True)
            os.symlink(repo / "instructions" / "AGENTS.md", codex_md)
            claude_md.write_text("user manual claude rules\n", encoding="utf-8")

            with _isolated_env(repo, home), contextlib.redirect_stdout(io.StringIO()):
                install.write_local(["alpha"], {}, {"enabled": False, "extras": []})
                with mock.patch("sys.argv", ["install.sh", "sync", "--target", "all"]):
                    self.assertEqual(install.main(), 0)
                self.assertFalse(codex_md.exists())
                self.assertFalse(codex_md.is_symlink())
                self.assertTrue(claude_md.is_file())
                self.assertEqual(
                    claude_md.read_text(encoding="utf-8"), "user manual claude rules\n"
                )

    def test_agents_target_with_instructions_flag(self):
        with tempfile.TemporaryDirectory() as td:
            paths = _setup_fake_repo(Path(td))
            repo, home = paths["repo"], paths["home"]
            with _isolated_env(repo, home), contextlib.redirect_stdout(io.StringIO()):
                with mock.patch(
                    "sys.argv",
                    ["install.sh", "sync", "--target", "agents", "--with-instructions"],
                ):
                    self.assertEqual(install.main(), 0)
                self.assertTrue((home / ".agents" / "skills" / "alpha").is_symlink())
                self.assertFalse((home / ".claude" / "skills").exists())
                for dest in (
                    home / ".codex" / "AGENTS.md",
                    home / ".claude" / "CLAUDE.md",
                    home / ".gemini" / "config" / "AGENTS.md",
                ):
                    self.assertTrue(dest.is_symlink())


class RepositoryContentValidationTests(unittest.TestCase):
    def test_real_catalog_and_markdown_files(self):
        catalog = install.load_catalog()
        self.assertEqual(
            catalog["instructions"]["base"], "instructions/AGENTS.md"
        )
        self.assertIn("device-lock", catalog["instructions"]["optional"])
        self.assertEqual(
            set(install.default_homemade_names(catalog)),
            {"orca-visual-explainer", "notify-user", "xhs-hiking-route-planning"},
        )

        skill_md = (REPO_ROOT / "skills" / "orca-visual-explainer" / "SKILL.md").read_text(
            encoding="utf-8"
        )
        self.assertTrue(skill_md.startswith("---\nname: orca-visual-explainer\n"))
        self.assertIn("## 聊天内嵌汇报", skill_md)
        for bad in (r"\#", r"\-", r"\`", "&lt;", "&gt;"):
            self.assertNotIn(bad, skill_md)

        agents_md = (REPO_ROOT / "instructions" / "AGENTS.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("<!-- BEGIN response-style -->", agents_md)
        self.assertIn(
            "在 Orca 会话中，不要使用当前模型内置的 subagent / Task / spawn_agent 工具",
            agents_md,
        )
        for bad in (r"\#", r"\-", r"\`", "&lt;", "&gt;"):
            self.assertNotIn(bad, agents_md)

        lock_md = (
            REPO_ROOT / "instructions" / "optional" / "device-lock.md"
        ).read_text(encoding="utf-8")
        self.assertIn("## CPU/GPU 算力协调：统一文件锁", lock_md)
        self.assertIn("flock -xn 9", lock_md)


if __name__ == "__main__":
    unittest.main()
