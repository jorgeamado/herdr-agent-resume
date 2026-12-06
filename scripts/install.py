#!/usr/bin/env python3
"""Install Agent resume: the mod, its shortcut and the SessionStart hooks.

- copies mods/agent-resume into the Herdr app's mods folder;
- adds Ctrl+Shift+R (`mod.open:agent-resume`) to keys.json, refusing a key already in use;
- appends a SessionStart hook next to the hooks already there, backing each file up first:
  Claude Code (settings.json in ~/.claude, each ~/.claude*/ profile it has run in, and each
  --claude-dir), Codex (~/.codex/hooks.json),
  Grok (~/.grok/hooks/agent-resume.json), Antigravity (~/.gemini/config/hooks.json),
  Kiro V3 (~/.kiro/hooks/agent-resume.json).
  Pi gets an extension in ~/.pi/agent/extensions/;
- notes Claude Code sessions that are already running (`agent_resume.py adopt`);
- with `--auto`, adds a few lines to fish, bash and zsh's startup files so a restored
  terminal starts its agent again by itself (`--no-auto` takes them out).

Files reached through a symlink (a dotfiles repo) are written through it; the link stays.
No layout change is needed. `--uninstall` takes all of it out again.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
MOD_NAME = "agent-resume"
PACKAGE = "herdr-agent-resume"
VERSION = "0.4.2"
MARKER = ".agent-resume-install.json"
FILES = ("main.js", "summary.js", "mod.json", "agent_resume.py")
GENERATED = {"gpui-kit.d.ts", "jsconfig.json", "__pycache__"}
HOOK_TAG = "agent_resume.py' hook "
PI_TAG = "herdr-agent-resume pi session hook"
# Any of these in a ~/.claude*/ folder: Claude Code has run there (CLAUDE_CONFIG_DIR).
CLAUDE_SIGNS = ("settings.json", ".claude.json", "history.jsonl", "projects")
BEGIN, END = "# >>> agent-resume >>>", "# <<< agent-resume <<<"
ABOUT = ("# Agent resume (herdr-agent-resume): a restored Herdr terminal starts its agent again.\n"
         "# Set AGENT_RESUME_AUTO=0 to pause it; `install.py --no-auto` removes these lines.\n")
SNIPPETS = {
    # After config.fish has run (PATH is set), at the first prompt.
    "fish": """if status is-interactive; and set -q HC_TERMINAL_ID
    function __agent_resume --on-event fish_prompt
        functions -e __agent_resume
        if test "$AGENT_RESUME_AUTO" != 0; and test -f {script}
            command python3 {script} here; or command python3 {script} after $status
        end
    end
end
""",
    "bash": """if [[ $- == *i* && -n "$HC_TERMINAL_ID" ]]; then
    __agent_resume() {
        PROMPT_COMMAND="${PROMPT_COMMAND/__agent_resume;/}"
        unset -f __agent_resume
        if [[ "$AGENT_RESUME_AUTO" != 0 && -f {script} ]]; then
            command python3 {script} here || command python3 {script} after $?
        fi
    }
    PROMPT_COMMAND="__agent_resume;${PROMPT_COMMAND}"
fi
""",
    "zsh": """if [[ -o interactive && -n "$HC_TERMINAL_ID" ]]; then
    __agent_resume() {
        add-zsh-hook -d precmd __agent_resume
        unfunction __agent_resume
        if [[ "$AGENT_RESUME_AUTO" != 0 && -f {script} ]]; then
            command python3 {script} here || command python3 {script} after $?
        fi
    }
    autoload -Uz add-zsh-hook && add-zsh-hook precmd __agent_resume
fi
""",
}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_link(path):
    """Refuse a symlink to a file that isn't there (a dotfiles repo not checked out, say):
    writing through it would create a file somewhere unexpected."""
    if path.is_symlink() and not path.exists():
        raise ValueError(f"{path} is a symlink to {os.readlink(path)}, which doesn't exist. "
                         "Fix or remove the link. No files changed.")
    return path


def atomic_write(path, text, new_mode=None):
    """Replace the file at `path` with `text` in one step. A symlink is written through: the
    file it points to gets the text and the link stays. A new file gets `new_mode`."""
    target = Path(os.path.realpath(check_link(path)))
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=target.parent, prefix=".agent-resume-", delete=False) as stream:
        stream.write(text)
        temp = Path(stream.name)
    if target.exists():
        os.chmod(temp, target.stat().st_mode & 0o777)
    elif new_mode is not None:
        os.chmod(temp, new_mode)
    temp.replace(target)


def atomic_json(path, value):
    atomic_write(path, json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def restore(path, saved, link):
    """Put `path` back from its backup `saved` (None: it didn't exist), as the symlink to
    `link` it was (None: it wasn't one), writing the content through the link."""
    if link is not None and not path.is_symlink():
        path.unlink(missing_ok=True)
        os.symlink(link, path)
    if saved is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(saved, path)
    elif link is None:
        path.unlink(missing_ok=True)


def merge_keys(existing, snippet):
    merged = json.loads(json.dumps(existing))
    for section, bindings in snippet.items():
        target = merged.setdefault(section, {})
        for key, action in bindings.items():
            if key in target and target[key] != action:
                raise ValueError(f"Shortcut conflict in {section}: {key} is {target[key]!r}. No files changed.")
            target[key] = action
    return merged


def remove_keys(existing, snippet):
    merged = json.loads(json.dumps(existing))
    for section, bindings in snippet.items():
        target = merged.get(section, {})
        for key, action in bindings.items():
            if target.get(key) == action:
                del target[key]
    return merged


def hook_command(script, agent):
    if "'" in str(script):
        raise ValueError(f"Can't write a hook command for a path with a quote: {script}. No files changed.")
    return f"python3 '{script}' hook {agent}"


def is_ours(group):
    return any(HOOK_TAG in str(h.get("command", "")) for h in group.get("hooks", []) if isinstance(h, dict))


def add_hook(config, command):
    """`config` with one SessionStart group running `command` at the end; existing groups
    keep their places (Codex remembers which hooks you trusted by position)."""
    merged = json.loads(json.dumps(config))
    hooks = merged.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("`hooks` is not an object")
    groups = hooks.setdefault("SessionStart", [])
    ours = [g for g in groups if isinstance(g, dict) and is_ours(g)]
    if ours:
        for group in ours:
            for h in group.get("hooks", []):
                if HOOK_TAG in str(h.get("command", "")):
                    h["command"] = command
        return merged
    groups.append({"hooks": [{"type": "command", "command": command, "timeout": 10}]})
    return merged


def remove_hook(config):
    merged = json.loads(json.dumps(config))
    groups = merged.get("hooks", {}).get("SessionStart")
    if isinstance(groups, list):
        merged["hooks"]["SessionStart"] = [g for g in groups if not (isinstance(g, dict) and is_ours(g))]
        if not merged["hooks"]["SessionStart"]:
            del merged["hooks"]["SessionStart"]
    return merged


def shell_word(script, home=None):
    """`script` as one shell word that fish, bash and zsh read alike. Under `home` it is
    "$HOME/...", so a startup file shared between machines (a dotfiles repo) works on each."""
    script = str(script)
    if "'" in script or any(c == "\\" or ord(c) < 32 or ord(c) == 127 for c in script):
        raise ValueError(f"Can't write a startup line for a path with a quote, a backslash "
                         f"or a control character: {script}. No files changed.")
    if home is not None:
        try:
            rest = Path(script).relative_to(home)
        except ValueError:
            rest = None
        if rest is not None and str(rest) != ".":
            # Between double quotes, so none of the characters special there.
            if any(c in str(rest) for c in '"$`!'):
                raise ValueError(f'Can\'t write a startup line for a path with ", $, ` or !: {script}. '
                                 "No files changed.")
            return f'"$HOME/{rest.as_posix()}"'
    return f"'{script}'"


def snippet(shell, script, home=None):
    body = SNIPPETS[shell].replace("{script}", shell_word(script, home))
    return f"{BEGIN}\n{ABOUT}{body}{END}\n"


def without_block(text):
    """`text` without our block (and the blank line we put before it)."""
    start = text.find(BEGIN)
    if start < 0:
        return text
    end = text.find(END, start)
    if end < 0:
        raise ValueError("Found the start of agent-resume's startup lines but not their end. No files changed.")
    end += len(END)
    if text[end:end + 1] == "\n":
        end += 1
    head = text[:start]
    if head.endswith("\n\n"):
        head = head[:-1]
    return head + text[end:]


def with_block(text, block):
    """`text` with our block at the end (replacing an older one in place)."""
    start = text.find(BEGIN)
    if start >= 0:
        rest = without_block(text[start:])
        return text[:start] + block + rest
    if text and not text.endswith("\n"):
        text += "\n"
    return text + ("\n" if text else "") + block


def shell_files(home):
    """(shell, startup file) for each shell set up here. fish gets a file of its own."""
    out = []
    fish = home / ".config" / "fish"
    if fish.is_dir():
        out.append(("fish", fish / "conf.d" / "agent-resume.fish"))
    if (home / ".bashrc").is_file():
        out.append(("bash", home / ".bashrc"))
    zdot = Path(os.environ["ZDOTDIR"]) if os.environ.get("ZDOTDIR") and home == Path.home().resolve() else home
    if (zdot / ".zshrc").is_file():
        out.append(("zsh", zdot / ".zshrc"))
    return out


def shell_changes(home, script, mode):
    """(path, new text or None to delete) for the startup files. `mode`: "add", "remove",
    or "refresh" (update lines already there, add none)."""
    changes = []
    for shell, path in shell_files(home):
        old = path.read_text() if path.exists() else ""
        if mode == "remove" or (mode == "refresh" and BEGIN not in old):
            new = without_block(old)
        else:
            new = with_block(old, snippet(shell, script, home))
        if new == old:
            continue
        if shell == "fish" and not new.strip():
            new = None
        changes.append((path if new is None else check_link(path), new))
    return changes


def write_hook(path, config):
    """Write a hook file. A dedicated agent-resume.json that no longer has hooks is removed."""
    if path.name == "agent-resume.json" and vacant(config):
        path.unlink(missing_ok=True)
        return
    atomic_json(path, config)


def write_text(path, text):
    atomic_write(path, text, 0o644)


def apply_shell(changes):
    """Write each (path, text); None deletes the file. Deleting a symlink removes only the
    link, never the file it points to."""
    for path, text in changes:
        if text is None:
            path.unlink(missing_ok=True)
        else:
            write_text(path, text)


def verify_installed(destination, marker):
    if marker.get("package") != PACKAGE:
        raise ValueError("The existing mod belongs to another package")
    known = set(marker["files"]) | GENERATED | {MARKER}
    for path in destination.iterdir():
        if path.name not in known:
            raise ValueError(f"Extra installed file would be replaced: {path}. Preserve it before updating.")
    for filename, expected in marker["files"].items():
        path = destination / filename
        if not path.is_file() or digest(path) != expected:
            raise ValueError(f"Installed file was edited: {path}. Preserve that edit before updating.")


def agy_ours(block):
    if not isinstance(block, dict):
        return False
    for event in ("SessionStart", "PreInvocation"):
        for handler in block.get(event) or []:
            if isinstance(handler, dict) and HOOK_TAG in str(handler.get("command", "")):
                return True
    return False


def add_agy_hook(config, command):
    """Antigravity's hooks.json is a map of hook name to events, not Claude's `hooks` object."""
    merged = json.loads(json.dumps(config))
    current = merged.get("agent-resume")
    if current is not None and not agy_ours(current):
        raise ValueError("hooks.json already has an agent-resume hook that isn't this mod's. No files changed.")
    merged["agent-resume"] = {
        "SessionStart": [{"type": "command", "command": command, "timeout": 10}],
        "PreInvocation": [{"type": "command", "command": command, "timeout": 10}],
    }
    return merged


def remove_agy_hook(config):
    merged = json.loads(json.dumps(config))
    if agy_ours(merged.get("agent-resume")):
        del merged["agent-resume"]
    return merged


def _kiro_ours(hook):
    if not isinstance(hook, dict):
        return False
    if str(hook.get("name", "")).startswith("agent-resume-"):
        return True
    action = hook.get("action")
    return isinstance(action, dict) and HOOK_TAG in str(action.get("command", ""))


def add_kiro_hook(config, command):
    """Kiro V3 global hooks apply to every profile, including the built-in agent."""
    merged = json.loads(json.dumps(config))
    hooks = merged.get("hooks")
    if hooks is None:
        hooks = []
    elif not isinstance(hooks, list):
        raise ValueError("Kiro hooks file `hooks` is not a list. No files changed.")
    kept = [hook for hook in hooks if not _kiro_ours(hook)]
    for trigger in ("SessionStart", "UserPromptSubmit"):
        kept.append({
            "name": f"agent-resume-{trigger}",
            "trigger": trigger,
            "action": {"type": "command", "command": command},
            "timeout": 10,
        })
    merged["hooks"] = kept
    merged.setdefault("version", "v1")
    return merged


def remove_kiro_hook(config):
    merged = json.loads(json.dumps(config))
    hooks = merged.get("hooks")
    if isinstance(hooks, list):
        merged["hooks"] = [hook for hook in hooks if not _kiro_ours(hook)]
    return merged


def hook_edit(kind, config, command, remove):
    if kind == "agy":
        return remove_agy_hook(config) if remove else add_agy_hook(config, command)
    if kind == "kiro":
        return remove_kiro_hook(config) if remove else add_kiro_hook(config, command)
    return remove_hook(config) if remove else add_hook(config, command)


def vacant(config):
    """True when a hook file we created would hold nothing but an empty hooks list."""
    if any(key not in ("hooks", "version") for key in config):
        return False
    hooks = config.get("hooks")
    return hooks in (None, {}, [])


def pi_extension(script):
    template = (ROOT / "scripts" / "pi_extension.js").read_text()
    if "__SCRIPT__" not in template:
        raise ValueError("pi extension template has no __SCRIPT__ placeholder")
    return template.replace("__SCRIPT__", json.dumps(str(script)))


def pi_changes(home, script, remove):
    """(path, new text or None to delete) for Pi's extension, when Pi is set up here."""
    agent = home / ".pi" / "agent"
    if not agent.is_dir():
        return []
    path = agent / "extensions" / "herdr-agent-resume.js"
    if remove:
        if path.is_file() and PI_TAG in path.read_text():
            return [(path, None)]
        return []
    text = pi_extension(script)
    if check_link(path).exists():
        old = path.read_text()
        if old == text:
            return []
        if PI_TAG not in old:
            raise ValueError(f"{path} is not this mod's Pi extension. Move it away to install. No files changed.")
    return [(path, text)]


def claude_dirs(home, extra=()):
    """Claude Code's config folders: ~/.claude, every ~/.claude*/ Claude Code has run in
    (a second profile used with CLAUDE_CONFIG_DIR), and `extra`, each folder once."""
    found = [home / ".claude"] if (home / ".claude").is_dir() else []
    for path in sorted(home.glob(".claude?*")):
        if path.is_dir() and any((path / name).exists() for name in CLAUDE_SIGNS):
            found.append(path)
    out, seen = [], set()
    for path in found + [Path(p) for p in extra]:
        if not path.is_dir():
            raise ValueError(f"{path} is not a folder. No files changed.")
        if path.resolve() not in seen:
            seen.add(path.resolve())
            out.append(path)
    return out


def backup_name(name, path, taken):
    """A backup filename for `path` that no other file in this backup uses."""
    base = f"{name}-{path.name}"
    if name == "claude" and path.parent.name != ".claude":
        base = f"claude-{path.parent.name.lstrip('.') or 'profile'}-{path.name}"
    candidate, n = base, 2
    while candidate in taken:
        candidate, n = f"{n}-{base}", n + 1
    taken.add(candidate)
    return candidate


def agent_configs(home, extra_claude=()):
    """(name, path, existing config, kind, backup filename) for each agent that is set up on
    this machine. Each Claude Code profile is one entry.

    `kind` is how that file lists hooks: "group" (Claude's SessionStart groups),
    "agy" (a named block) or "kiro" (a list of trigger entries)."""
    specs = [("claude", folder, "settings.json", "group") for folder in claude_dirs(home, extra_claude)]
    specs += [(name, home / folder, file, kind) for name, folder, file, kind in (
        ("codex", ".codex", "hooks.json", "group"),
        ("grok", ".grok", "hooks/agent-resume.json", "group"),
        ("agy", ".gemini", "config/hooks.json", "agy"),
        ("kiro", ".kiro", "hooks/agent-resume.json", "kiro"),
    )]
    out, taken = [], {"keys.json"}
    for name, folder, file, kind in specs:
        if not folder.is_dir():
            continue
        path = check_link(folder / file)
        config = json.loads(path.read_text()) if path.exists() else {}
        if not isinstance(config, dict):
            raise ValueError(f"{path} is not a JSON object")
        out.append((name, path, config, kind, backup_name(name, path, taken)))
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--app-home", type=Path, default=Path(os.environ.get("HERDR_APP_HOME", Path.home() / ".config/herdr-app")))
    parser.add_argument("--home", type=Path, default=Path.home(), help="where ~/.claude, ~/.codex, ~/.grok, ~/.gemini, ~/.pi and ~/.kiro live")
    parser.add_argument("--update", action="store_true", help="update files previously installed by this script")
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument("--no-adopt", action="store_true", help="don't note Claude Code sessions already running")
    parser.add_argument("--auto", action="store_true", help="restored terminals start their agent again by themselves (fish, bash, zsh)")
    parser.add_argument("--no-auto", action="store_true", help="take the startup lines --auto added out again")
    parser.add_argument("--claude-dir", action="append", default=[], metavar="PATH",
                        help="another Claude Code config folder (CLAUDE_CONFIG_DIR) to hook; repeatable. "
                             "~/.claude and the ~/.claude*/ folders Claude Code has run in are found by themselves")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    app = args.app_home.expanduser().resolve()
    home = args.home.expanduser().resolve()
    env = {**os.environ, "HERDR_APP_HOME": str(app)}
    keys_path = app / "keys.json"
    snippet = json.loads((ROOT / "keys.json").read_text())
    source = ROOT / "mods" / MOD_NAME
    destination = app / "mods" / MOD_NAME
    script = destination / "agent_resume.py"
    marker_path = destination / MARKER
    marker = json.loads(marker_path.read_text()) if marker_path.is_file() else {}
    # Claude folders named with --claude-dir, now or by an earlier install (so --update and
    # --uninstall still find them).
    extra = [os.path.abspath(os.path.expanduser(d)) for d in args.claude_dir]
    extra += [d for d in marker.get("claude_dirs", []) if d not in extra and Path(d).is_dir()]
    configs = agent_configs(home, extra)
    if args.auto and args.no_auto:
        raise ValueError("--auto and --no-auto can't go together")
    mode = "remove" if args.uninstall or args.no_auto else "add" if args.auto else "refresh"
    shells = shell_changes(home, script, mode)
    pi = pi_changes(home, script, args.uninstall)

    old_keys = json.loads(check_link(keys_path).read_text())
    if args.uninstall:
        # Leave the shortcut alone when it was there before this mod (older installs didn't say).
        keys = remove_keys(old_keys, snippet) if marker.get("keys_added", True) else old_keys
        edited = [(path, hook_edit(kind, config, None, True)) for _, path, config, kind, _ in configs]
    else:
        keys = merge_keys(old_keys, snippet)
        keys_added = keys != old_keys or (marker.get("keys_added", True) if marker else False)
        edited = [(path, hook_edit(kind, config, hook_command(script, name), False)) for name, path, config, kind, _ in configs]
        if destination.exists():
            if not args.update or not marker_path.exists():
                raise ValueError(f"{destination} already exists. Use --update only for this installer's own files.")
            verify_installed(destination, marker)
        subprocess.run(["herdr-app", "check", str(source)], env=env, check=True)
    changes = [(path, new) for (path, new), (_, _, old, _, _) in zip(edited, configs) if new != old]
    touched = [keys_path] + [path for _, path, _, _, _ in configs] + [path for path, _ in pi + shells]
    links = {path: os.readlink(path) for path in touched if path.is_symlink()}

    print(f"Mod: {destination}\nShortcut: Ctrl+Shift+R")
    for path, _ in changes:
        print(f"Hook: {path}")
    for path, text in pi:
        print(f"{'Pi extension removed' if text is None else 'Pi extension'}: {path}")
    for path, text in shells:
        print(f"{'Startup lines removed' if text is None or BEGIN not in text else 'Startup lines'}: {path}")
    hooked = {name for name, _, _, _, _ in configs}
    if args.dry_run:
        print("Dry run: no files changed.")
        return

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    backup = app / "backups" / MOD_NAME / stamp
    backup.mkdir(parents=True)
    shutil.copy2(keys_path, backup / "keys.json")
    for _, path, _, _, saved in configs:
        if path.exists():
            shutil.copy2(path, backup / saved)
    for path, _ in pi:
        if path.exists():
            shutil.copy2(path, backup / f"pi-{path.name}")
    for path, _ in shells:
        if path.exists():
            shutil.copy2(path, backup / f"shell-{path.name.lstrip('.')}")
    if destination.exists():
        shutil.copytree(destination, backup / MOD_NAME, ignore=shutil.ignore_patterns("__pycache__"))

    if args.uninstall:
        for path, config in changes:
            write_hook(path, config)
        atomic_json(keys_path, keys)
        apply_shell(pi)
        apply_shell(shells)
        if destination.exists():
            shutil.rmtree(destination)
        print(f"Uninstalled. Backup: {backup}")
        return

    stage = Path(tempfile.mkdtemp(prefix=".agent-resume-stage-", dir=app))
    previous = app / f".agent-resume-previous-{stamp}"
    replaced = False
    try:
        for filename in FILES:
            shutil.copy2(source / filename, stage / filename)
        atomic_json(stage / MARKER, {
            "package": PACKAGE, "version": VERSION,
            "files": {filename: digest(source / filename) for filename in FILES},
            "keys_added": keys_added, "claude_dirs": extra,
        })
        if destination.exists():
            destination.replace(previous)
        destination.parent.mkdir(parents=True, exist_ok=True)
        stage.replace(destination)
        replaced = True
        atomic_json(keys_path, keys)
        for path, config in changes:
            write_hook(path, config)
        apply_shell(pi)
        apply_shell(shells)
    except Exception:
        if replaced and destination.exists():
            shutil.rmtree(destination)
        if previous.exists():
            previous.replace(destination)
        saved = [(keys_path, "keys.json")] + [(path, name) for _, path, _, _, name in configs]
        saved += [(path, f"pi-{path.name}") for path, _ in pi]
        saved += [(path, f"shell-{path.name.lstrip('.')}") for path, _ in shells]
        for path, name in saved:
            restore(path, backup / name if (backup / name).exists() else None, links.get(path))
        raise
    finally:
        if stage.exists():
            shutil.rmtree(stage)
        if previous.exists():
            shutil.rmtree(previous)
    print(f"Installed. Backup: {backup}")

    if not args.no_adopt:
        adopted = subprocess.run(["python3", str(script), "adopt"], env={k: v for k, v in env.items() if k not in ("HC_TERMINAL_ID", "HC_SCOPE")},
                                 capture_output=True, text=True)
        try:
            for item in json.loads(adopted.stdout).get("adopted", []):
                print(f"Noted the running Claude Code session in {item['where'] or item['terminal']}")
        except ValueError:
            print(f"Couldn't note running sessions: {(adopted.stderr or adopted.stdout).strip()}")
    if "codex" in hooked and any(path.parent.name == ".codex" for path, _ in changes):
        print("Codex asks you to review the new hook the next time it starts: choose to trust it.")
    if "grok" in hooked and any(path.parent.name == "hooks" and path.name == "agent-resume.json" and ".grok" in path.parts for path, _ in changes):
        print("Grok runs the new hook after you trust the folder.")
    print("New sessions pick up the hook when they start; running ones keep their old hooks.")
    if any(text and BEGIN in text for _, text in shells):
        print("Restored terminals now start their agent again by themselves; Ctrl+Shift+R still works for the rest.")
    elif args.no_auto:
        print("Restored terminals no longer start their agent by themselves; press Ctrl+Shift+R.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from error
