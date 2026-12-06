#!/usr/bin/env python3
"""Install Agent resume: the mod, its shortcut and the SessionStart hooks.

- copies mods/agent-resume into the Herdr app's mods folder;
- adds Ctrl+Shift+R (`mod.open:agent-resume`) to keys.json, refusing a key already in use;
- appends a SessionStart hook next to the hooks already there, backing each file up first:
  Claude Code (settings.json in ~/.claude, each other ~/.claude*/ profile with a .claude.json
  or settings.json that isn't named like a copy, and each --claude-dir), Codex (~/.codex/hooks.json),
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
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
MOD_NAME = "agent-resume"
PACKAGE = "herdr-agent-resume"
VERSION = "0.4.2+gl.2"
MARKER = ".agent-resume-install.json"
FILES = ("main.js", "summary.js", "mod.json", "agent_resume.py")
GENERATED = {"gpui-kit.d.ts", "jsconfig.json", "__pycache__"}
# Our hook command names the script in single quotes (an absolute path) or in double
# quotes ("$HOME/..."); both are recognised, so an older install is updated in place.
HOOK_TAGS = ("agent_resume.py' hook ", 'agent_resume.py" hook ')
# Agents that run a hook command through a shell, so "$HOME/..." in it is expanded.
# The others get the absolute path.
# Claude Code, Grok and Antigravity: `sh -c`; Codex: `$SHELL -lc` (from their docs, source or
# binary). Kiro V3 is closed source and its docs don't say, so it keeps the absolute form.
SHELL_HOOKS = {"claude", "codex", "grok", "agy"}
PI_TAG = "herdr-agent-resume pi session hook"
# A ~/.claude*/ folder with one of these is a Claude Code profile (CLAUDE_CONFIG_DIR)...
CLAUDE_SIGNS = (".claude.json", "settings.json")
# ...unless what follows ".claude" looks like a copy: it has backup, bak, old, orig or copy in
# it (any case), ends with "~", or ends with a date or timestamp (.claude-2026-01-31, .claude.20260131T1200).
COPY_RE = re.compile(r"backup|bak|old|orig|copy|~$|\d{4}-?\d\d-?\d\d[\dT_.:-]*$", re.I)
KIRO_TRIGGERS = ("SessionStart", "UserPromptSubmit")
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


def unchanged(path, saved, link):
    """True when `path` is still what `restore` would make it."""
    if (os.readlink(path) if path.is_symlink() else None) != link:
        return False
    if saved is None:
        return link is not None or not os.path.lexists(path)
    return path.is_file() and path.read_bytes() == saved.read_bytes()


def restore(path, saved, link):
    """Put `path` back from its backup `saved` (None: it didn't exist), as the symlink to
    `link` it was (None: it wasn't one), writing the content through the link. A file that
    wasn't changed is left alone (it may be read-only)."""
    if unchanged(path, saved, link):
        return
    if link is not None and not path.is_symlink():
        path.unlink(missing_ok=True)
        os.symlink(link, path)
    if saved is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(saved, path)
    elif link is None:
        path.unlink(missing_ok=True)


def restore_all(saved, links):
    """Restore each (path, backup or None), carrying on past a failure; the failures."""
    failures = []
    for path, backup in saved:
        try:
            restore(path, backup, links.get(path))
        except OSError as error:
            failures.append(f"{path}: {error}")
    return failures


def with_failures(error, failures, backup):
    """`error`, its message followed by what couldn't be put back."""
    message = f"{error}\nCouldn't put these back (copies are in {backup}):\n  " + "\n  ".join(failures)
    try:
        return type(error)(message)
    except Exception:
        return OSError(message)


def read_only(path, delete=False):
    """The file or folder that stops `path` from being written (through its symlink, as a
    temp file renamed over it) or, with `delete`, removed; None when nothing does."""
    if delete:
        folder = path.parent
    else:
        target = Path(os.path.realpath(path))
        if target.exists() and not os.access(target, os.W_OK):
            return target
        folder = target.parent
    while not folder.exists() and folder != folder.parent:
        folder = folder.parent
    return None if os.access(folder, os.W_OK | os.X_OK) else folder


def refuse_read_only(path, blocker, why=""):
    if blocker == path:
        what = f"{path} is read-only."
    elif blocker.is_dir():
        what = f"{path} can't be written: the folder {blocker} is read-only."
    else:
        what = f"{path} links to {blocker}, which is read-only."
    return ValueError(f"{what}{why} No files changed.")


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


def under(path, home):
    """`path` relative to `home`, or None when it isn't below it."""
    if home is None:
        return None
    try:
        rest = Path(path).relative_to(home)
    except ValueError:
        return None
    return None if str(rest) == "." else rest


def hook_command(script, agent, home=None):
    """The hook's command. With `home` (the agent runs it through a shell) a script below it
    is written as "$HOME/...", so a settings file shared between machines works on each."""
    if under(script, home) is not None:
        return f"python3 {shell_word(script, home)} hook {agent}"
    if "'" in str(script):
        raise ValueError(f"Can't write a hook command for a path with a quote: {script}. No files changed.")
    return f"python3 '{script}' hook {agent}"


def our_command(command):
    return any(tag in str(command) for tag in HOOK_TAGS)


def is_ours(group):
    return any(our_command(h.get("command", "")) for h in group.get("hooks", []) if isinstance(h, dict))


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
                if isinstance(h, dict) and our_command(h.get("command", "")):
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
    """`script` as one shell word that fish, bash, zsh and sh read alike. Under `home` it is
    "$HOME/...", so a file shared between machines (a dotfiles repo) works on each."""
    script = str(script)
    if "'" in script or any(c == "\\" or ord(c) < 32 or ord(c) == 127 for c in script):
        raise ValueError(f"Can't write a startup line or hook for a path with a quote, a backslash "
                         f"or a control character: {script}. No files changed.")
    rest = under(script, home)
    if rest is not None:
        # Between double quotes, so none of the characters special there.
        if any(c in str(rest) for c in '"$`!'):
            raise ValueError(f'Can\'t write a startup line or hook for a path with ", $, ` or !: {script}. '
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


def env_dir(name, home):
    """The folder in environment variable `name`, when `home` is this user's own home."""
    value = os.environ.get(name, "")
    if value and os.path.isabs(value) and home == Path.home().resolve():
        return Path(value).resolve()
    return None


def shell_files(home, mode="add"):
    """(shell, startup file) for each shell set up here. fish gets a file of its own, in
    $XDG_CONFIG_HOME/fish when that is set (for your own home), as fish does. `mode` "add"
    also names a new ~/.zshrc when $SHELL is zsh; the other modes also look in
    ~/.config/fish, in case XDG_CONFIG_HOME changed since."""
    out = []
    xdg = env_dir("XDG_CONFIG_HOME", home)
    fishes = [(xdg or home / ".config") / "fish"]
    if mode != "add" and home / ".config" / "fish" not in fishes:
        fishes.append(home / ".config" / "fish")
    for fish in fishes:
        if fish.is_dir():
            out.append(("fish", fish / "conf.d" / "agent-resume.fish"))
    if (home / ".bashrc").is_file():
        out.append(("bash", home / ".bashrc"))
    zshrc = (env_dir("ZDOTDIR", home) or home) / ".zshrc"
    login_zsh = home == Path.home().resolve() and Path(os.environ.get("SHELL", "")).name == "zsh"
    if zshrc.is_file() or (mode == "add" and login_zsh and not os.path.lexists(zshrc)):
        out.append(("zsh", zshrc))
    return out


def bash_login_note(home):
    """A note when bash login shells (macOS Terminal's default) won't read ~/.bashrc."""
    for name in (".bash_profile", ".bash_login", ".profile"):
        path = home / name
        if path.is_file():
            if ".bashrc" in path.read_text(errors="replace"):
                return None
            return (f"Note: a bash login shell reads {path}, which doesn't mention .bashrc, so it won't "
                    "run the startup lines. Source ~/.bashrc from it if your terminals start login shells.")
    return None


def shell_changes(home, script, mode, var_home=None, created=()):
    """(path, new text or None to delete) for the startup files. `mode`: "add", "remove",
    or "refresh" (update lines already there, add none). The script is written as "$HOME/..."
    when it is under `var_home`. A file this mod created (`created`) left empty is deleted."""
    changes = []
    for shell, path in shell_files(home, mode):
        old = path.read_text() if path.exists() else ""
        if mode == "remove" or (mode == "refresh" and BEGIN not in old):
            new = without_block(old)
        else:
            new = with_block(old, snippet(shell, script, var_home))
        if new == old:
            continue
        if (shell == "fish" or str(path) in created) and not new.strip():
            new = None
        changes.append((path if new is None else check_link(path), new))
    return changes


def removes(path, config, created=()):
    """True when writing `config` removes `path` instead: a dedicated agent-resume.json, or a
    file this mod created (`created`), that no longer has hooks."""
    return (path.name == "agent-resume.json" or str(path) in created) and vacant(config)


def write_hook(path, config, created=()):
    """Write a hook file, or remove it (see `removes`)."""
    if removes(path, config, created):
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
            if isinstance(handler, dict) and our_command(handler.get("command", "")):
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
    return isinstance(action, dict) and our_command(action.get("command", ""))


def _kiro_entry(trigger, command):
    return {
        "name": f"agent-resume-{trigger}",
        "trigger": trigger,
        "action": {"type": "command", "command": command},
        "timeout": 10,
    }


def add_kiro_hook(config, command):
    """Kiro V3 global hooks apply to every profile, including the built-in agent. Entries
    already there are updated where they are."""
    merged = json.loads(json.dumps(config))
    hooks = merged.get("hooks")
    if hooks is None:
        hooks = []
    elif not isinstance(hooks, list):
        raise ValueError("Kiro hooks file `hooks` is not a list. No files changed.")
    kept, placed = [], set()
    for hook in hooks:
        if not _kiro_ours(hook):
            kept.append(hook)
            continue
        trigger = hook.get("trigger")
        if trigger in KIRO_TRIGGERS and trigger not in placed:
            kept.append(_kiro_entry(trigger, command))
            placed.add(trigger)
    kept += [_kiro_entry(trigger, command) for trigger in KIRO_TRIGGERS if trigger not in placed]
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


def pi_extension(script, var_home=None):
    """The Pi extension naming `script`; under `var_home`, as HOME + the rest."""
    template = (ROOT / "scripts" / "pi_extension.js").read_text()
    if "__SCRIPT__" not in template:
        raise ValueError("pi extension template has no __SCRIPT__ placeholder")
    rest = under(script, var_home)
    value = json.dumps(str(script)) if rest is None else "process.env.HOME + " + json.dumps("/" + rest.as_posix())
    return template.replace("__SCRIPT__", value)


def pi_changes(home, script, remove, var_home=None):
    """(path, new text or None to delete) for Pi's extension, when Pi is set up here."""
    agent = home / ".pi" / "agent"
    if not agent.is_dir():
        return []
    path = agent / "extensions" / "herdr-agent-resume.js"
    if remove:
        if path.is_file() and PI_TAG in path.read_text():
            return [(path, None)]
        return []
    text = pi_extension(script, var_home)
    if check_link(path).exists():
        old = path.read_text()
        if old == text:
            return []
        if PI_TAG not in old:
            raise ValueError(f"{path} is not this mod's Pi extension. Move it away to install. No files changed.")
    return [(path, text)]


def looks_like_copy(folder):
    return bool(COPY_RE.search(folder.name[len(".claude"):]))


def claude_dirs(home, extra=(), discover=True):
    """Claude Code's config folders as (folder, found), each folder once: ~/.claude; with
    `discover`, each other ~/.claude*/ with a .claude.json or settings.json (a profile used
    with CLAUDE_CONFIG_DIR) not named like a copy (found=True); and `extra`. Also returns the
    folders passed over as copies."""
    found = [(home / ".claude", False)] if (home / ".claude").is_dir() else []
    copies = []
    if discover:
        for path in sorted(home.glob(".claude?*")):
            if not path.is_dir() or not any(os.path.lexists(path / name) for name in CLAUDE_SIGNS):
                continue
            if looks_like_copy(path):
                copies.append(path)
            else:
                found.append((path, True))
    named = {Path(p).resolve() for p in extra}
    out, seen = [], set()
    for path, auto in found + [(Path(p), False) for p in extra]:
        if not path.is_dir():
            raise ValueError(f"{path} is not a folder. No files changed.")
        if path.resolve() not in seen:
            seen.add(path.resolve())
            out.append((path, auto and path.resolve() not in named))
    return out, [p for p in copies if p.resolve() not in named]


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


def read_config(path):
    path = check_link(path)
    config = json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(config, dict):
        raise ValueError(f"{path} is not a JSON object")
    return config


def agent_configs(home, extra_claude=(), discover=True):
    """(name, path, existing config, kind, backup filename) for each agent that is set up on
    this machine, and notes on what was passed over. Each Claude Code profile is one entry;
    a profile found by itself whose settings.json can't be used is skipped with a note
    (~/.claude and a --claude-dir folder stop the install instead).

    `kind` is how that file lists hooks: "group" (Claude's SessionStart groups),
    "agy" (a named block) or "kiro" (a list of trigger entries)."""
    folders, copies = claude_dirs(home, extra_claude, discover)
    notes = [f"Skipped {p}: its name looks like a copy. Name it with --claude-dir to hook it." for p in copies]
    specs = [("claude", folder, "settings.json", "group", found) for folder, found in folders]
    specs += [(name, home / folder, file, kind, False) for name, folder, file, kind in (
        ("codex", ".codex", "hooks.json", "group"),
        ("grok", ".grok", "hooks/agent-resume.json", "group"),
        ("agy", ".gemini", "config/hooks.json", "agy"),
        ("kiro", ".kiro", "hooks/agent-resume.json", "kiro"),
    )]
    out, taken = [], {"keys.json"}
    for name, folder, file, kind, found in specs:
        if not folder.is_dir():
            continue
        path = folder / file
        try:
            config = read_config(path)
            if found and not isinstance(config.get("hooks", {}), dict):
                raise ValueError("`hooks` is not an object")
        except (ValueError, OSError) as error:
            if not found:
                raise
            reason = str(error).replace(" No files changed.", "").rstrip(".")
            notes.append(f"Skipped {folder}: can't use its {path.name} ({reason}).")
            continue
        out.append((name, path, config, kind, backup_name(name, path, taken)))
    return out, notes, [folder for folder, found in folders if found]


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
                             "~/.claude and the other ~/.claude*/ profiles are found by themselves")
    parser.add_argument("--no-discover", action="store_true",
                        help="hook only ~/.claude and each --claude-dir, not the other ~/.claude*/ profiles "
                             "(--uninstall looks in them all anyway)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.auto and args.no_auto:
        raise ValueError("--auto and --no-auto can't go together")
    app = args.app_home.expanduser().resolve()
    home = args.home.expanduser().resolve()
    env = {**os.environ, "HERDR_APP_HOME": str(app)}
    keys_path = app / "keys.json"
    snippet = json.loads((ROOT / "keys.json").read_text())
    source = ROOT / "mods" / MOD_NAME
    destination = app / "mods" / MOD_NAME
    script = destination / "agent_resume.py"
    # "$HOME/..." only where $HOME will be this home: installing for your own home, with the
    # script below it. Anything else gets the absolute path.
    real = Path.home().resolve()
    var_home = real if home == real and under(script, real) is not None else None
    marker_path = destination / MARKER
    marker = json.loads(marker_path.read_text()) if marker_path.is_file() else {}
    # Files an earlier install created, removed again on --uninstall when left empty.
    created = [p for p in marker.get("created", []) if os.path.lexists(p)]
    # Claude folders named with --claude-dir, now or by an earlier install (so --update and
    # --uninstall still find them).
    extra = []
    for folder in args.claude_dir + [d for d in marker.get("claude_dirs", []) if Path(d).is_dir()]:
        folder = str(Path(os.path.expanduser(folder)).resolve())
        if folder not in extra:
            extra.append(folder)
    configs, notes, found = agent_configs(home, extra, args.uninstall or not args.no_discover)
    mode = "remove" if args.uninstall or args.no_auto else "add" if args.auto else "refresh"
    shells = shell_changes(home, script, mode, var_home, created)
    pi = pi_changes(home, script, args.uninstall, var_home)

    old_keys = json.loads(check_link(keys_path).read_text())
    if args.uninstall:
        # Leave the shortcut alone when it was there before this mod (older installs didn't say).
        keys = remove_keys(old_keys, snippet) if marker.get("keys_added", True) else old_keys
        edited = [(path, hook_edit(kind, config, None, True)) for _, path, config, kind, _ in configs]
    else:
        keys = merge_keys(old_keys, snippet)
        keys_added = keys != old_keys or (marker.get("keys_added", True) if marker else False)
        edited = [(path, hook_edit(kind, config, hook_command(script, name, var_home if name in SHELL_HOOKS else None), False))
                  for name, path, config, kind, _ in configs]
        if destination.exists():
            if not args.update or not marker_path.exists():
                raise ValueError(f"{destination} already exists. Use --update only for this installer's own files.")
            verify_installed(destination, marker)
        subprocess.run(["herdr-app", "check", str(source)], env=env, check=True)
    changes = [(path, new) for (path, new), (_, _, old, _, _) in zip(edited, configs)
               if new != old or (args.uninstall and str(path) in created and vacant(new) and os.path.lexists(path))]
    if not args.uninstall:
        for path in [path for path, _ in changes] + [path for path, text in shells if text is not None]:
            if not os.path.lexists(path) and str(path) not in created:
                created.append(str(path))
    touched = [keys_path] + [path for _, path, _, _, _ in configs] + [path for path, _ in pi + shells]
    links = {path: os.readlink(path) for path in touched if path.is_symlink()}

    print(f"Mod: {destination}\nShortcut: Ctrl+Shift+R")
    for name, path, _, _, _ in configs:
        if name == "claude":
            how = " (found by itself)" if path.parent in found else "" if path.parent == home / ".claude" else " (--claude-dir)"
            print(f"Claude Code profile: {path.parent}{how}")
    for note in notes:
        print(note)
    for path, _ in changes:
        print(f"Hook: {path}")
    for path, text in pi:
        print(f"{'Pi extension removed' if text is None else 'Pi extension'}: {path}")
    for path, text in shells:
        print(f"{'Startup lines removed' if text is None or BEGIN not in text else 'Startup lines'}: {path}")
    if mode == "add":
        files = shell_files(home, mode)
        if not files:
            print("No fish, bash or zsh startup file found, so --auto added no startup lines.")
        elif not shells:
            print("Startup lines already up to date.")
        note = bash_login_note(home) if any(shell == "bash" for shell, _ in files) else None
        if note:
            print(note)
    if not args.uninstall and shutil.which("python3") is None:
        print("Warning: python3 isn't on PATH. The hooks and Ctrl+Shift+R run python3, "
              "so they will fail silently until it is.")

    # Refuse a read-only target now, before anything is written.
    others = ([keys_path] if keys != old_keys else []) + [path for path, _ in changes + pi]
    written = others + [path for path, _ in shells]
    deleting = {path for path, config in changes if removes(path, config, created)}
    deleting |= {path for path, text in pi if text is None}
    for path in others:
        blocker = read_only(path, path in deleting)
        if blocker:
            raise refuse_read_only(path, blocker)
    for path, text in shells:
        blocker = read_only(path, text is None)
        if not blocker:
            continue
        if mode == "remove":
            why = f" Take its agent-resume lines out by hand (from {BEGIN} to {END})."
        else:
            print(f"\nThe lines for {path}:\n\n{text[text.find(BEGIN):text.find(END) + len(END)]}\n")
            why = (" Add the lines above to it by hand, or run without --auto." if mode == "add"
                   else " Replace its agent-resume lines by hand with the lines above.")
        raise refuse_read_only(path, blocker, why)
    for path in [app / "backups" / MOD_NAME / "new", app / ".agent-resume-stage"] + ([destination] if destination.exists() else []):
        blocker = read_only(path)
        if blocker:
            raise refuse_read_only(path, blocker)
    if args.dry_run:
        print("Dry run: no files changed.")
        return

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    backup = app / "backups" / MOD_NAME / stamp
    backup.mkdir(parents=True)
    names = {keys_path: "keys.json"}
    names.update({path: saved for _, path, _, _, saved in configs})
    names.update({path: f"pi-{path.name}" for path, _ in pi})
    names.update({path: f"shell-{path.name.lstrip('.')}" for path, _ in shells})
    for path, name in names.items():
        if path.exists():
            shutil.copy2(path, backup / name)
    if destination.exists():
        shutil.copytree(destination, backup / MOD_NAME, ignore=shutil.ignore_patterns("__pycache__"))

    def put_back(error, failures):
        """Restore each file written, then raise `error` with whatever couldn't be restored."""
        saved = [(path, backup / names[path] if (backup / names[path]).exists() else None) for path in written]
        failures += restore_all(saved, links)
        if failures:
            raise with_failures(error, failures, backup) from error

    def write_all():
        if keys != old_keys:
            atomic_json(keys_path, keys)
        for path, config in changes:
            write_hook(path, config, created)
        apply_shell(pi)
        apply_shell(shells)

    if args.uninstall:
        try:
            write_all()
        except Exception as error:
            put_back(error, [])
            raise
        if destination.exists():
            shutil.rmtree(destination)
        print(f"Uninstalled. Backup: {backup}")
        return

    stage = Path(tempfile.mkdtemp(prefix=".agent-resume-stage-", dir=app))
    previous = app / f".agent-resume-previous-{stamp}"
    replaced = keep_previous = False
    try:
        for filename in FILES:
            shutil.copy2(source / filename, stage / filename)
        atomic_json(stage / MARKER, {
            "package": PACKAGE, "version": VERSION,
            "files": {filename: digest(source / filename) for filename in FILES},
            "keys_added": keys_added, "claude_dirs": extra, "created": created,
        })
        if destination.exists():
            destination.replace(previous)
        destination.parent.mkdir(parents=True, exist_ok=True)
        stage.replace(destination)
        replaced = True
        write_all()
    except Exception as error:
        failures = []
        try:
            if replaced and destination.exists():
                shutil.rmtree(destination)
            if previous.exists():
                previous.replace(destination)
        except OSError as problem:
            keep_previous = previous.exists()
            failures.append(f"{destination}: {problem}" + (f" (the old mod is in {previous})" if keep_previous else ""))
        put_back(error, failures)
        raise
    finally:
        if stage.exists():
            shutil.rmtree(stage)
        if previous.exists() and not keep_previous:
            shutil.rmtree(previous)
    print(f"Installed. Backup: {backup}")

    if not args.no_adopt:
        adopted = subprocess.run([sys.executable, str(script), "adopt"], env={k: v for k, v in env.items() if k not in ("HC_TERMINAL_ID", "HC_SCOPE")},
                                 capture_output=True, text=True)
        try:
            for item in json.loads(adopted.stdout).get("adopted", []):
                print(f"Noted the running Claude Code session in {item['where'] or item['terminal']}")
        except ValueError:
            print(f"Couldn't note running sessions: {(adopted.stderr or adopted.stdout).strip()}")
    hooked = {name for name, _, _, _, _ in configs}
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
