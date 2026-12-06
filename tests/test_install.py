import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock
from contextlib import redirect_stdout
from io import StringIO

spec = importlib.util.spec_from_file_location("installer", Path(__file__).parents[1] / "scripts/install.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)

KEY = {"global": {"ctrl-shift-r": "mod.open:agent-resume"}}
CMD = installer.hook_command("/app/mods/agent-resume/agent_resume.py", "codex")


class KeyTests(unittest.TestCase):
    def test_conflict_leaves_input_unchanged(self):
        original = {"global": {"ctrl-shift-r": "something.else"}}
        with self.assertRaisesRegex(ValueError, "Shortcut conflict"):
            installer.merge_keys(original, KEY)
        self.assertEqual(original["global"]["ctrl-shift-r"], "something.else")

    def test_install_and_uninstall_keep_other_keys(self):
        existing = {"global": {"ctrl-shift-f": "layout.toggle:panel"}}
        merged = installer.merge_keys(existing, KEY)
        self.assertEqual(merged["global"], {"ctrl-shift-f": "layout.toggle:panel", "ctrl-shift-r": "mod.open:agent-resume"})
        self.assertEqual(installer.merge_keys(merged, KEY), merged)
        self.assertEqual(installer.remove_keys(merged, KEY), existing)

    def test_uninstall_leaves_a_key_someone_rebound(self):
        rebound = {"global": {"ctrl-shift-r": "something.else"}}
        self.assertEqual(installer.remove_keys(rebound, KEY), rebound)


class HookTests(unittest.TestCase):
    def test_appends_after_existing_groups(self):
        existing = {"model": "x", "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "herdr"}]}],
                                            "Stop": [{"hooks": [{"type": "command", "command": "orca"}]}]}}
        merged = installer.add_hook(existing, CMD)
        self.assertEqual(merged["hooks"]["SessionStart"][0], existing["hooks"]["SessionStart"][0])
        self.assertEqual(merged["hooks"]["SessionStart"][1], {"hooks": [{"type": "command", "command": CMD, "timeout": 10}]})
        self.assertEqual(merged["hooks"]["Stop"], existing["hooks"]["Stop"])
        self.assertEqual(merged["model"], "x")
        self.assertEqual(len(existing["hooks"]["SessionStart"]), 1)

    def test_repeat_install_does_not_add_a_second_hook(self):
        once = installer.add_hook({}, CMD)
        self.assertEqual(installer.add_hook(once, CMD), once)
        moved = installer.add_hook(once, installer.hook_command("/elsewhere/agent_resume.py", "codex"))
        self.assertEqual(len(moved["hooks"]["SessionStart"]), 1)
        self.assertIn("/elsewhere/", moved["hooks"]["SessionStart"][0]["hooks"][0]["command"])

    def test_uninstall_removes_only_ours(self):
        existing = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "herdr"}]}]}}
        self.assertEqual(installer.remove_hook(installer.add_hook(existing, CMD)), existing)
        self.assertEqual(installer.remove_hook(installer.add_hook({}, CMD)), {"hooks": {}})


class OtherAgentHookTests(unittest.TestCase):
    def test_agy_block_is_added_beside_other_hooks_and_removed(self):
        cmd = installer.hook_command("/app/mods/agent-resume/agent_resume.py", "agy")
        existing = {"herdr": {"PreInvocation": [{"command": "herdr", "type": "command"}]}}
        merged = installer.add_agy_hook(existing, cmd)
        self.assertEqual(merged["herdr"], existing["herdr"])
        self.assertIn("hook agy", merged["agent-resume"]["SessionStart"][0]["command"])
        self.assertEqual(len(merged["agent-resume"]["PreInvocation"]), 1)
        self.assertEqual(installer.add_agy_hook(merged, cmd), merged)
        moved = installer.add_agy_hook(merged, installer.hook_command("/elsewhere/agent_resume.py", "agy"))
        self.assertIn("/elsewhere/", moved["agent-resume"]["SessionStart"][0]["command"])
        self.assertEqual(installer.remove_agy_hook(moved), existing)
        with self.assertRaisesRegex(ValueError, "isn't this mod's"):
            installer.add_agy_hook({"agent-resume": {"SessionStart": [{"command": "mine"}]}}, cmd)

    def test_kiro_entries_keep_the_other_hooks(self):
        cmd = installer.hook_command("/app/agent_resume.py", "kiro")
        existing = {"version": "v1", "hooks": [{"name": "other", "trigger": "Stop", "action": {"type": "command", "command": "x"}}]}
        merged = installer.add_kiro_hook(existing, cmd)
        self.assertEqual(merged["hooks"][0]["name"], "other")
        self.assertEqual([hook["trigger"] for hook in merged["hooks"][1:]], ["SessionStart", "UserPromptSubmit"])
        again = installer.add_kiro_hook(merged, installer.hook_command("/moved/agent_resume.py", "kiro"))
        self.assertEqual(len(again["hooks"]), 3)
        self.assertIn("/moved/", again["hooks"][1]["action"]["command"])
        self.assertEqual(installer.remove_kiro_hook(again)["hooks"], existing["hooks"])

    def test_install_update_uninstall_never_change_kiro_profiles_or_settings(self):
        for default in (None, "kiro", "work"):
            for preexisting in (False, True):
                with self.subTest(default=default, preexisting=preexisting), tempfile.TemporaryDirectory() as directory:
                    home = Path(directory)
                    app = home / "app"
                    app.mkdir()
                    (app / "keys.json").write_text('{}')
                    settings = home / ".kiro/settings/cli.json"
                    settings.parent.mkdir(parents=True)
                    original = json.dumps({"chat.defaultAgent": default, "other": 42})
                    settings.write_text(original)
                    agent = home / ".kiro/agents/kiro.json"
                    if preexisting:
                        agent.parent.mkdir()
                        agent.write_text('{"name":"kiro","prompt":"mine"}')
                    agent_before = agent.read_bytes() if agent.exists() else None
                    base = ["install.py", "--home", str(home), "--app-home", str(app), "--no-adopt"]
                    with mock.patch.object(installer.subprocess, "run") as run:
                        for flag in ([], ["--update"], ["--uninstall"]):
                            with mock.patch("sys.argv", base + flag), redirect_stdout(StringIO()):
                                installer.main()
                            self.assertEqual(settings.read_text(), original)
                            self.assertEqual(agent.read_bytes() if agent.exists() else None, agent_before)
                        self.assertTrue(all(call.args[0][0] == "herdr-app" for call in run.call_args_list))
                    self.assertFalse((home / ".kiro/hooks/agent-resume.json").exists())

    def test_pi_extension_points_at_the_script(self):
        text = installer.pi_extension("/app/mods/agent-resume/agent_resume.py")
        self.assertIn('"/app/mods/agent-resume/agent_resume.py"', text)
        self.assertNotIn("__SCRIPT__", text)
        self.assertIn("hook\", \"pi\"", text)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / ".pi" / "agent").mkdir(parents=True)
            added = installer.pi_changes(home, "/app/mods/agent-resume/agent_resume.py", False)
            installer.apply_shell(added)
            path = home / ".pi" / "agent" / "extensions" / "herdr-agent-resume.js"
            self.assertEqual(path.read_text(), text)
            self.assertEqual(installer.pi_changes(home, "/app/mods/agent-resume/agent_resume.py", False), [])
            removed = installer.pi_changes(home, "/app/mods/agent-resume/agent_resume.py", True)
            installer.apply_shell(removed)
            self.assertFalse(path.exists())

    def test_only_agents_set_up_on_this_machine(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / ".grok").mkdir()
            (home / ".gemini" / "config").mkdir(parents=True)
            (home / ".kiro").mkdir()
            found = {name: kind for name, _, _, kind, _ in installer.agent_configs(home)}
            self.assertEqual(found, {"grok": "group", "agy": "agy", "kiro": "kiro"})


class ShellTests(unittest.TestCase):
    SCRIPT = "/app/mods/agent-resume/agent_resume.py"

    def test_block_is_added_once_and_removed_cleanly(self):
        block = installer.snippet("bash", self.SCRIPT)
        for original in ("", "alias ll='ls -l'\n", "export A=1"):
            added = installer.with_block(original, block)
            self.assertEqual(added.count(installer.BEGIN), 1)
            self.assertEqual(installer.with_block(added, block), added)
            self.assertEqual(installer.without_block(added), original if original.endswith("\n") or not original else original + "\n")

    def test_an_older_block_is_replaced_in_place(self):
        text = "a\n\n" + installer.snippet("zsh", "/old/agent_resume.py") + "b\n"
        new = installer.with_block(text, installer.snippet("zsh", self.SCRIPT))
        self.assertTrue(new.startswith("a\n\n" + installer.BEGIN))
        self.assertTrue(new.endswith(installer.END + "\nb\n"))
        self.assertNotIn("/old/", new)

    def test_a_broken_block_changes_nothing(self):
        with self.assertRaisesRegex(ValueError, "not their end"):
            installer.without_block("x\n" + installer.BEGIN + "\nfoo\n")

    def test_reports_a_failed_resume(self):
        for shell, code in (("fish", "$status"), ("bash", "$?"), ("zsh", "$?")):
            self.assertIn(f"here || command python3 '{self.SCRIPT}' after {code}" if shell != "fish"
                          else f"here; or command python3 '{self.SCRIPT}' after {code}", installer.snippet(shell, self.SCRIPT))

    def test_refuses_a_path_with_a_quote(self):
        with self.assertRaises(ValueError):
            installer.snippet("fish", "/it's/agent_resume.py")

    def test_changes_per_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / ".config" / "fish").mkdir(parents=True)
            (home / ".bashrc").write_text("export A=1\n")
            self.assertEqual(installer.shell_changes(home, self.SCRIPT, "refresh"), [])
            self.assertEqual(installer.shell_changes(home, self.SCRIPT, "remove"), [])
            added = installer.shell_changes(home, self.SCRIPT, "add")
            self.assertEqual([p.name for p, _ in added], ["agent-resume.fish", ".bashrc"])
            installer.apply_shell(added)
            self.assertIn("fish_prompt", (home / ".config/fish/conf.d/agent-resume.fish").read_text())
            self.assertEqual(installer.shell_changes(home, self.SCRIPT, "add"), [])
            self.assertEqual(len(installer.shell_changes(home, "/moved/agent_resume.py", "refresh")), 2)
            installer.apply_shell(installer.shell_changes(home, self.SCRIPT, "remove"))
            self.assertFalse((home / ".config/fish/conf.d/agent-resume.fish").exists())
            self.assertEqual((home / ".bashrc").read_text(), "export A=1\n")


def run_installer(home, app, *flags):
    """Run main() against a temp home; returns what it printed."""
    out = StringIO()
    argv = ["install.py", "--home", str(home), "--app-home", str(app), "--no-adopt", *flags]
    with mock.patch.object(installer.subprocess, "run"), mock.patch("sys.argv", argv), redirect_stdout(out):
        installer.main()
    return out.getvalue()


def make_home(directory):
    home = Path(directory)
    app = home / "app"
    app.mkdir()
    (app / "keys.json").write_text("{}")
    return home, app


def snapshot(root, skip=None):
    """Every file, folder and link under `root` (but `skip`): what a refused install must leave alone."""
    out = {}
    for path in sorted(Path(root).rglob("*")):
        if skip is not None and (path == skip or skip in path.parents):
            continue
        if path.is_symlink():
            out[str(path)] = ("link", os.readlink(path))
        elif path.is_file():
            out[str(path)] = path.read_bytes()
        else:
            out[str(path)] = "dir"
    return out


class SymlinkTests(unittest.TestCase):
    def test_writes_go_through_a_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "dotfiles").mkdir()
            target = root / "dotfiles" / "zshrc"
            target.write_text("old\n")
            target.chmod(0o600)
            link = root / ".zshrc"
            link.symlink_to("dotfiles/zshrc")
            installer.write_text(link, "new\n")
            self.assertTrue(link.is_symlink())
            self.assertEqual(target.read_text(), "new\n")
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            settings = root / "settings.json"
            settings.symlink_to(link)  # a chain of links
            installer.atomic_json(settings, {"a": 1})
            self.assertTrue(settings.is_symlink() and link.is_symlink())
            self.assertEqual(json.loads(target.read_text()), {"a": 1})
            self.assertEqual(sorted(p.name for p in (root / "dotfiles").iterdir()), ["zshrc"])
            installer.write_text(root / "fresh", "x")
            self.assertEqual((root / "fresh").stat().st_mode & 0o777, 0o644)

    def test_a_dangling_symlink_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            link = Path(directory) / "settings.json"
            link.symlink_to("missing/settings.json")
            with self.assertRaisesRegex(ValueError, "doesn't exist"):
                installer.write_text(link, "x")
            self.assertFalse((Path(directory) / "missing").exists())

    def test_install_refuses_a_dangling_settings_link_before_any_change(self):
        with tempfile.TemporaryDirectory() as directory:
            home, app = make_home(directory)
            (home / ".claude").mkdir()
            (home / ".claude/settings.json").symlink_to(home / "dotfiles/settings.json")
            before = snapshot(home)
            with self.assertRaisesRegex(ValueError, "No files changed"):
                run_installer(home, app)
            self.assertEqual(snapshot(home), before)

    def test_restore_puts_a_removed_link_back(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "real.fish"
            target.write_text("mine\n")
            saved = root / "saved"
            saved.write_text("mine\n")
            link = root / "agent-resume.fish"
            link.symlink_to("real.fish")
            installer.apply_shell([(link, None)])
            self.assertFalse(link.exists() or link.is_symlink())
            self.assertEqual(target.read_text(), "mine\n")
            target.write_text("changed\n")
            installer.restore(link, saved, "real.fish")
            self.assertTrue(link.is_symlink())
            self.assertEqual(target.read_text(), "mine\n")

    def test_install_keeps_symlinked_files_and_a_failed_install_restores_them(self):
        with tempfile.TemporaryDirectory() as directory:
            home, app = make_home(directory)
            dots = home / "dotfiles"
            dots.mkdir()
            (dots / "zshrc").write_text("export A=1\n")
            (dots / "settings.json").write_text('{"model": "x"}')
            (dots / "keys.json").write_text("{}")
            (home / ".zshrc").symlink_to("dotfiles/zshrc")
            (home / ".claude").mkdir()
            (home / ".claude/settings.json").symlink_to(dots / "settings.json")
            (app / "keys.json").unlink()
            (app / "keys.json").symlink_to(dots / "keys.json")
            (home / ".codex").mkdir()
            real = installer.write_hook
            calls = []

            def fail_second(path, config):
                calls.append(path)
                if len(calls) == 2:
                    raise OSError("disk full")
                real(path, config)
            before = snapshot(home, skip=app)
            with mock.patch.object(installer, "write_hook", fail_second), mock.patch.dict(os.environ, {"ZDOTDIR": ""}):
                with self.assertRaisesRegex(OSError, "disk full"):
                    run_installer(home, app, "--auto")
            self.assertEqual(len(calls), 2)
            self.assertEqual(snapshot(home, skip=app), before)
            self.assertTrue((app / "keys.json").is_symlink())
            self.assertEqual((dots / "keys.json").read_text(), "{}")

            with mock.patch.dict(os.environ, {"ZDOTDIR": ""}):
                run_installer(home, app, "--auto")
            for link in (home / ".zshrc", home / ".claude/settings.json", app / "keys.json"):
                self.assertTrue(link.is_symlink(), link)
            self.assertIn(installer.BEGIN, (dots / "zshrc").read_text())
            self.assertIn("hook claude", (dots / "settings.json").read_text())
            self.assertIn("ctrl-shift-r", (dots / "keys.json").read_text())


class ClaudeProfileTests(unittest.TestCase):
    def test_finds_profiles_claude_has_run_in(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / ".claude").mkdir()
            (home / ".claude.json").write_text("{}")
            (home / ".claude-hz").mkdir()
            (home / ".claude-hz/history.jsonl").write_text("")
            (home / ".claude-work/projects").mkdir(parents=True)
            (home / ".claude-empty").mkdir()
            (home / ".claude-alias").symlink_to(home / ".claude")
            (home / ".claude/settings.json").write_text("{}")
            other = home / "elsewhere"
            other.mkdir()
            names = [p.name for p in installer.claude_dirs(home, [str(other), str(home / ".claude-hz")])]
            self.assertEqual(names, [".claude", ".claude-hz", ".claude-work", "elsewhere"])
            with self.assertRaisesRegex(ValueError, "not a folder"):
                installer.claude_dirs(home, [str(home / "nope")])

    def test_backup_names_never_collide(self):
        taken = {"keys.json"}
        names = [installer.backup_name("claude", Path(p), taken) for p in (
            "/h/.claude/settings.json", "/h/.claude-hz/settings.json", "/x/.claude-hz/settings.json", "/y/.claude/settings.json")]
        self.assertEqual(names[:2], ["claude-settings.json", "claude-claude-hz-settings.json"])
        self.assertEqual(len(set(names)), 4)

    def test_every_profile_is_hooked_backed_up_and_cleaned(self):
        with tempfile.TemporaryDirectory() as directory:
            home, app = make_home(directory)
            (home / ".claude").mkdir()
            (home / ".claude-hz").mkdir()
            (home / ".claude-hz/settings.json").write_text('{"model": "hz"}')
            other = home / "work-profile"
            other.mkdir()
            (other / "settings.json").write_text('{"model": "work"}')
            printed = run_installer(home, app, "--claude-dir", str(other))
            files = [home / ".claude/settings.json", home / ".claude-hz/settings.json", other / "settings.json"]
            for path in files:
                self.assertIn(f"Hook: {path}", printed)
                self.assertIn("hook claude", path.read_text())
            self.assertEqual(json.loads(files[1].read_text())["model"], "hz")
            backup = next((app / "backups/agent-resume").iterdir())
            self.assertEqual(sorted(p.name for p in backup.iterdir()),
                             ["claude-claude-hz-settings.json", "claude-work-profile-settings.json", "keys.json"])
            # --update and --uninstall remember the --claude-dir folder.
            run_installer(home, app, "--update")
            run_installer(home, app, "--uninstall")
            for path in files:
                self.assertNotIn("hook claude", path.read_text())
            self.assertEqual(json.loads(files[2].read_text())["model"], "work")

    def test_a_failed_install_restores_every_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            home, app = make_home(directory)
            (home / ".claude").mkdir()
            (home / ".claude/settings.json").write_text('{"a": 1}')
            (home / ".claude-hz/projects").mkdir(parents=True)
            before = snapshot(home, skip=app)
            with mock.patch.object(installer, "apply_shell", side_effect=OSError("boom")):
                with self.assertRaises(OSError):
                    run_installer(home, app)
            self.assertEqual(snapshot(home, skip=app), before)
            self.assertFalse((app / "mods/agent-resume").exists())


class RefuseTests(unittest.TestCase):
    def test_hook_command_refuses_a_quote(self):
        with self.assertRaisesRegex(ValueError, "quote"):
            installer.hook_command("/it's/agent_resume.py", "claude")

    def test_a_quoted_app_home_changes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            app = home / "it's app"
            app.mkdir()
            (app / "keys.json").write_text("{}")
            (home / ".claude").mkdir()
            before = snapshot(home)
            with self.assertRaisesRegex(ValueError, "No files changed"):
                run_installer(home, app)
            self.assertEqual(snapshot(home), before)

    def test_someone_elses_pi_extension_is_left_alone(self):
        with tempfile.TemporaryDirectory() as directory:
            home, app = make_home(directory)
            ext = home / ".pi/agent/extensions/herdr-agent-resume.js"
            ext.parent.mkdir(parents=True)
            ext.write_text("// mine\n")
            before = snapshot(home)
            with self.assertRaisesRegex(ValueError, "not this mod's Pi extension"):
                run_installer(home, app)
            self.assertEqual(snapshot(home), before)
            ext.write_text("// herdr-agent-resume pi session hook\n// older\n")
            run_installer(home, app)
            self.assertEqual(ext.read_text(), installer.pi_extension(app.resolve() / "mods/agent-resume/agent_resume.py"))


class HomeRelativeTests(unittest.TestCase):
    HOME = Path("/home/you")
    SCRIPT = HOME / ".config/herdr-app/mods/agent-resume/agent_resume.py"

    def test_a_script_under_home_is_written_with_home(self):
        for shell in ("fish", "bash", "zsh"):
            text = installer.snippet(shell, self.SCRIPT, self.HOME)
            self.assertIn('python3 "$HOME/.config/herdr-app/mods/agent-resume/agent_resume.py" here', text)
            self.assertNotIn("/home/you", text)
        self.assertIn("python3 '/opt/agent_resume.py' here", installer.snippet("bash", "/opt/agent_resume.py", self.HOME))

    def test_refuses_what_double_quotes_would_change(self):
        for bad in ("$x", "a`b", 'a"b', "a!b"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "No files changed"):
                installer.snippet("zsh", self.HOME / bad / "agent_resume.py", self.HOME)
        self.assertIn("'/opt/$x/agent_resume.py'", installer.snippet("zsh", "/opt/$x/agent_resume.py", self.HOME))
        for bad in ("/a\\b/agent_resume.py", "/a\nb/agent_resume.py"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                installer.snippet("bash", bad, self.HOME)

    def test_shells_expand_it_to_the_script(self):
        word = installer.shell_word(Path("/h/my dir/agent_resume.py"), Path("/h"))
        self.assertEqual(word, '"$HOME/my dir/agent_resume.py"')
        for shell in ("bash", "zsh", "fish"):
            if not shutil.which(shell):
                continue
            with self.subTest(shell=shell):
                out = subprocess.run([shell, "-c", f"printf %s {word}"], capture_output=True, text=True,
                                     env={"HOME": "/h", "PATH": os.environ["PATH"]})
                self.assertEqual(out.stdout, "/h/my dir/agent_resume.py")

    def test_blocks_parse_in_each_shell(self):
        for shell in ("bash", "zsh", "fish"):
            if not shutil.which(shell):
                continue
            with self.subTest(shell=shell):
                out = subprocess.run([shell, "-n"], input=installer.snippet(shell, self.SCRIPT, self.HOME),
                                     capture_output=True, text=True)
                self.assertEqual(out.returncode, 0, out.stderr)

    def test_an_older_absolute_block_is_refreshed_and_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            script = home / ".config/herdr-app/mods/agent-resume/agent_resume.py"
            old_block = installer.snippet("bash", script)
            self.assertIn(f"'{script}'", old_block)
            (home / ".bashrc").write_text("export A=1\n\n" + old_block)
            [(path, text)] = installer.shell_changes(home, script, "refresh")
            self.assertIn('"$HOME/.config/', text)
            self.assertNotIn(str(home), text)
            self.assertEqual(text.count(installer.BEGIN), 1)
            installer.apply_shell(installer.shell_changes(home, script, "remove"))
            self.assertEqual((home / ".bashrc").read_text(), "export A=1\n")


class ShortcutOwnershipTests(unittest.TestCase):
    def test_uninstall_keeps_a_shortcut_that_was_there_before(self):
        with tempfile.TemporaryDirectory() as directory:
            home, app = make_home(directory)
            (app / "keys.json").write_text(json.dumps(KEY))
            run_installer(home, app)
            run_installer(home, app, "--update")
            run_installer(home, app, "--uninstall")
            self.assertEqual(json.loads((app / "keys.json").read_text()), KEY)

    def test_uninstall_removes_the_shortcut_it_added(self):
        with tempfile.TemporaryDirectory() as directory:
            home, app = make_home(directory)
            run_installer(home, app)
            self.assertEqual(json.loads((app / "keys.json").read_text()), KEY)
            run_installer(home, app, "--update")
            run_installer(home, app, "--uninstall")
            self.assertEqual(json.loads((app / "keys.json").read_text()), {"global": {}})


class UpdateTests(unittest.TestCase):
    def test_update_refuses_edited_or_extra_files(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory)
            (destination / "main.js").write_text("original")
            marker = {"package": installer.PACKAGE, "files": {"main.js": installer.digest(destination / "main.js")}}
            (destination / "jsconfig.json").write_text("generated by Herdr")
            (destination / "__pycache__").mkdir()
            installer.verify_installed(destination, marker)
            (destination / "main.js").write_text("edited")
            with self.assertRaisesRegex(ValueError, "was edited"):
                installer.verify_installed(destination, marker)
            (destination / "main.js").write_text("original")
            (destination / "notes.md").write_text("mine")
            with self.assertRaisesRegex(ValueError, "Extra installed file"):
                installer.verify_installed(destination, marker)


if __name__ == "__main__":
    unittest.main()
