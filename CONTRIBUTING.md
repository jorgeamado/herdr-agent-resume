# Contributing

Bug reports, test runs on macOS, and small focused changes are all welcome.
Agent resume is a community mod, not part of Herdr: problems in Herdr's own
windows, terminals or mod API belong upstream, and problems in how Claude Code
or Codex resume a session belong to those tools.

## Reporting a problem

Open an issue with the bug form. It asks for your Herdr, agent and shell
versions, and for the output of
`python3 ~/.config/herdr-app/mods/agent-resume/agent_resume.py status`.
Session ids are fine to share; leave out conversation text, and mask folder
names you'd rather not show.

On macOS? The code paths there (`ps`, `sysctl`, polling instead of `pidfd`)
have never run. A "Tried it on my machine" report, even when everything
worked, helps a lot.

## Setting up

You need Python 3.8 or newer (standard library only; keep to 3.8 syntax and APIs) and Node 22 or newer for
the toast tests. No packages, no build step. To try a change in the app,
install your checkout over the current one:

```sh
python3 scripts/install.py --dry-run --update
python3 scripts/install.py --update          # add --auto to try automatic resume
```

The installer refuses to overwrite installed files that differ from its
record, so edit in `mods/agent-resume/` and reinstall rather than editing the
installed copy.

### Trying it without touching your own sessions

Run a second herdr-core with its own session name and app home, and
stand-in `claude`/`codex` scripts that pipe a SessionStart payload into
`agent_resume.py hook` the way the real agents do:

```sh
HC_SESSION=agres-test HERDR_APP_HOME=/tmp/agres-app hc server start
HC_SESSION=agres-test hc run --keep --bg -- /bin/fish
HC_SESSION=agres-test hc server stop     # then start again: the terminal comes back as a shell
```

Unset `HC_TERMINAL_ID`, `HC_TERMINAL_SOCKET` and `HC_SCOPE` first when you run
these from inside a Herdr terminal, or `hc` talks to your real core.

## Where things live

- `mods/agent-resume/agent_resume.py`: the hook, the watcher, the resume pass
  and `here` (automatic resume). Decisions are pure functions (`plan`,
  `decide_here`, `lost`, `at_shell`, `command`, `placement`); keep new ones
  that way so they can be tested without herdr-core.
- `mods/agent-resume/main.js`: the Ctrl+Shift+R popup.
- `mods/agent-resume/summary.js`: the toast text, no `herdr` imports.
- `scripts/install.py`: the installer, including the shell startup lines for
  `--auto`. Its `FILES` list must name every file in `mods/agent-resume/`
  (CI checks this).
- `RECIPE.md`, `preview.png`: the herdr.dev listing. Keep them in step with
  what the mod does.

## Before opening a pull request

```sh
npm test                           # node toast tests + Python unit tests
herdr-app check mods/agent-resume
```

CI runs on every push and pull request: the tests on Node 22/24 and Python
3.8/3.10/3.13 on Linux, 3.9/3.13 on macOS (including an upgrade from upstream
v0.4.2, which needs the full git history); the fish, bash and zsh startup lines
in both forms (absolute and `"$HOME/..."`), syntax-checked and run at a first
prompt, on Linux and on macOS (zsh and bash 3.2; fish on Linux only); and the
JSON, file lists and versions. It can't run Herdr or the agents, so say in the PR what you tried
for real, on which OS, shell and versions.

Some guidelines:

- A behavior change comes with a test in `tests/`.
- The hook must never get in the agent's way: no output, short timeouts,
  every error swallowed into the log. The same goes for `here` and the shell
  that runs it.
- Nothing typed or run may come from unchecked input: session ids match
  `SESSION_RE`, folders match `TYPABLE_PATH_RE` before they're typed.
- No network requests, and no changes to files outside the app home,
  `settings.json` in `~/.claude`, in each other Claude Code profile it finds
  (`~/.claude*/`, not named like a copy) and in each `--claude-dir` folder,
  `~/.codex/hooks.json`, `~/.grok/hooks/agent-resume.json`,
  `~/.gemini/config/hooks.json`, `~/.kiro/hooks/agent-resume.json`,
  `~/.pi/agent/extensions/herdr-agent-resume.js` and (with `--auto`) the
  shell startup files (`~/.bashrc`, `~/.zshrc` or `$ZDOTDIR/.zshrc`, fish's
  `conf.d/agent-resume.fish`), always backed up first. A symlinked file is
  written through its link.
- Update `README.md` and `RECIPE.md` when users would notice the change.

By contributing you agree your work is released under the [MIT License](LICENSE).
