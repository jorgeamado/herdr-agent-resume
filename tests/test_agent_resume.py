import importlib.util
import json
import multiprocessing
import os
from io import StringIO
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location("agent_resume", Path(__file__).parents[1] / "mods/agent-resume/agent_resume.py")
ar = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ar)

BOOT = "boot-now"
SID = "4f1c2a9e-7b3d-4e8a-9c51-2d6f0a8b3e17"
SID2 = "019a2b7c-3d4e-7f10-8a2b-c3d4e5f60718"


def label(agent="claude", session=SID, shell=100, boot=BOOT, at=1, cwd="/work", pid=200):
    return {"agent": agent, "session": session, "cwd": cwd, "transcript": f"/t/{session}.jsonl",
            "pid": pid, "shell": shell, "boot": boot, "at": at}


def terminal(address="t1", pid=300, fg_pid=None, fg_name="fish", lbl=None, state="live", where="api / 1"):
    labels = {"where": where}
    if lbl is not None:
        labels[ar.LABEL] = json.dumps(lbl)
    return {"address": address, "state": state, "pid": pid, "labels": labels,
            "foreground": {"pid": pid if fg_pid is None else fg_pid, "name": fg_name}}


def run_plan(terminals, boot=BOOT, folder_ok=lambda p: True, file_ok=lambda p: True):
    return ar.plan(terminals, boot, folder_ok=folder_ok, file_ok=file_ok)


def paused_claim(runtime, ready, finish_write, finish_process, result):
    """Hold a real claim writer before its PID is published, then keep it alive."""
    original_stamp = ar._stamp

    def stamp(pid):
        if pid == os.getpid():
            ready.set()
            if not finish_write.wait(10):
                raise RuntimeError("claim writer was not released")
        return original_stamp(pid)

    with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime}), \
         mock.patch.object(ar, "_stamp", side_effect=stamp):
        result.send(ar.claim("claude", SID))
        finish_process.wait(10)


class LabelTests(unittest.TestCase):
    def test_reads_a_valid_label(self):
        self.assertEqual(ar.read_label({ar.LABEL: json.dumps(label())})["session"], SID)

    def test_ignores_broken_or_foreign_labels(self):
        for raw in ("not json", json.dumps([1]), json.dumps(label(agent="vim")),
                    json.dumps(label(session="x; rm -rf ~")), json.dumps(label(session="short"))):
            self.assertIsNone(ar.read_label({ar.LABEL: raw}), raw)
        self.assertIsNone(ar.read_label({}))
        self.assertIsNone(ar.read_label(None))

    def test_rejects_missing_or_invalid_fields(self):
        bad_fields = {
            "agent": [None, [], {}],
            "session": [None, [], SID + "\n"],
            "cwd": [None, "", 3, True, [], {}, "relative", "/bad\0path"],
            "transcript": [None, "", 3, True, [], {}, "relative", "/bad\0path"],
            "pid": [None, "200", 0, -1, True, [], {}],
            "shell": [None, "100", 0, -1, True, [], {}],
            "at": ["yesterday", -1, True, [], {}, float("nan"), float("inf")],
            "boot": [1, True, [], {}],
        }
        for field, values in bad_fields.items():
            if field not in ("at", "boot"):
                missing = label()
                del missing[field]
                with self.subTest(field=field, missing=True):
                    self.assertIsNone(ar.read_label({ar.LABEL: json.dumps(missing)}))
            for value in values:
                with self.subTest(field=field, value=value):
                    self.assertIsNone(ar.read_label({ar.LABEL: json.dumps({**label(), field: value})}))

    def test_rejects_non_json_label_values(self):
        for raw in (3, True, [], {"agent": "claude"}):
            with self.subTest(raw=raw):
                self.assertIsNone(ar.read_label({ar.LABEL: raw}))

    def test_optional_metadata_and_quoted_paths_still_work(self):
        saved = label(cwd="/it's/a\\folder")
        del saved["at"]
        del saved["boot"]
        self.assertIsNotNone(ar.read_label({ar.LABEL: json.dumps(saved)}))
        self.assertIsNotNone(ar.read_label({ar.LABEL: json.dumps({**saved, "at": None, "boot": None})}))


class ConfigFolderTests(unittest.TestCase):
    """A session started under CLAUDE_CONFIG_DIR / CODEX_HOME (a second account) must
    come back under the same folder, or the agent can't find it."""
    HOME = "/home/u/.claude2"

    def test_label_keeps_only_the_agents_own_variable(self):
        found, problem = ar.parse_label({ar.LABEL: json.dumps({**label(), "env": {"CLAUDE_CONFIG_DIR": self.HOME}})})
        self.assertIsNone(problem)
        self.assertEqual(found["env"], {"CLAUDE_CONFIG_DIR": self.HOME})
        bad = [{"CODEX_HOME": self.HOME}, {"CLAUDE_CONFIG_DIR": "rel/dir"}, {"CLAUDE_CONFIG_DIR": 3},
               {"CLAUDE_CONFIG_DIR": self.HOME, "PATH": "/bin"}, "CLAUDE_CONFIG_DIR=/x", []]
        for env in bad:
            found, problem = ar.parse_label({ar.LABEL: json.dumps({**label(), "env": env})})
            self.assertIsNone(found, repr(env))
            self.assertIn("env", problem)
        found, problem = ar.parse_label({ar.LABEL: json.dumps({**label(agent="grok"), "env": {"CLAUDE_CONFIG_DIR": self.HOME}})})
        self.assertIsNone(found)

    def test_resume_runs_under_the_same_folder(self):
        lbl = {**label(), "env": {"CLAUDE_CONFIG_DIR": self.HOME}, "args": ["--model", "opus"]}
        self.assertEqual(ar.command(lbl), f"cd '/work' && env CLAUDE_CONFIG_DIR={self.HOME} claude --resume {SID} --model opus")
        self.assertEqual(ar.resume_argv(lbl)[:3], ["env", f"CLAUDE_CONFIG_DIR={self.HOME}", "claude"])
        codex = {**label(agent="codex"), "env": {"CODEX_HOME": "/a b/.codex2"}}
        self.assertEqual(ar.command(codex), f"cd '/work' && env 'CODEX_HOME=/a b/.codex2' codex resume {SID}")

    def test_never_types_a_resume_that_drops_the_folder(self):
        self.assertIsNone(ar.command({**label(), "env": {"CLAUDE_CONFIG_DIR": "/it's"}}))

    def test_hook_reads_the_variable(self):
        self.assertEqual(ar.agent_home("claude", {"CLAUDE_CONFIG_DIR": "/x/.claude2"}), "/x/.claude2")
        self.assertEqual(ar.agent_home("claude", {"CLAUDE_CONFIG_DIR": "~/.claude2"}), os.path.expanduser("~/.claude2"))
        self.assertEqual(ar.agent_home("codex", {"CODEX_HOME": "/x/.codex2"}), "/x/.codex2")
        for agent, env in (("claude", {}), ("claude", {"CLAUDE_CONFIG_DIR": ""}), ("claude", {"CLAUDE_CONFIG_DIR": "rel"}),
                           ("claude", {"CODEX_HOME": "/x"}), ("grok", {"CLAUDE_CONFIG_DIR": "/x"})):
            self.assertIsNone(ar.agent_home(agent, env), (agent, env))

    def test_remember_writes_it_on_the_label(self):
        with mock.patch.object(ar, "hc") as hc, mock.patch.object(ar, "proc_argv", return_value=None), \
             mock.patch.object(ar, "boot_id", return_value=BOOT):
            ar.remember("t7", "claude", SID, "/work", "/t/x.jsonl", 40, 30, watcher=False, home=self.HOME)
            ar.remember("t8", "claude", SID2, "/work", "/t/y.jsonl", 41, 31, watcher=False)
        saved = [json.loads(call.args[0][2].split("=", 1)[1]) for call in hc.call_args_list]
        self.assertEqual(saved[0]["env"], {"CLAUDE_CONFIG_DIR": self.HOME})
        self.assertNotIn("env", saved[1])
        self.assertEqual(ar.read_label({ar.LABEL: json.dumps(saved[0])})["env"], {"CLAUDE_CONFIG_DIR": self.HOME})


class LostTests(unittest.TestCase):
    def test_same_program_same_boot_is_not_lost(self):
        self.assertFalse(ar.lost({"pid": 100}, label(shell=100), BOOT))

    def test_another_program_is_lost(self):
        self.assertTrue(ar.lost({"pid": 101}, label(shell=100), BOOT))

    def test_another_boot_is_lost_even_with_a_reused_pid(self):
        self.assertTrue(ar.lost({"pid": 100}, label(shell=100, boot="old"), BOOT))

    def test_unknown_boot_falls_back_to_the_pid(self):
        self.assertFalse(ar.lost({"pid": 100}, label(shell=100, boot=None), None))
        self.assertTrue(ar.lost({"pid": None}, label(shell=100), BOOT))


class ShellTests(unittest.TestCase):
    def test_idle_shells(self):
        for name in ("fish", "-fish", "bash", "/bin/zsh", "sh"):
            self.assertTrue(ar.at_shell(terminal(fg_name=name)), name)

    def test_busy_terminals(self):
        self.assertFalse(ar.at_shell(terminal(fg_name="claude", fg_pid=301)))
        self.assertFalse(ar.at_shell(terminal(fg_name="bash", fg_pid=301)))  # a nested shell
        self.assertFalse(ar.at_shell(terminal(fg_name="vim")))
        self.assertFalse(ar.at_shell({"pid": 300}))
        self.assertFalse(ar.at_shell(terminal(pid=None)))


class CommandTests(unittest.TestCase):
    def test_claude_and_codex(self):
        self.assertEqual(ar.command(label(cwd="/a b/c")), f"cd '/a b/c' && claude --resume {SID}")
        self.assertEqual(ar.command(label(agent="codex", session=SID2)), f"cd '/work' && codex resume {SID2}")

    def test_grok_agy_pi_and_kiro(self):
        self.assertEqual(ar.command(label(agent="grok")), f"cd '/work' && grok --resume {SID}")
        self.assertEqual(ar.command(label(agent="agy")), f"cd '/work' && agy --conversation {SID}")
        self.assertEqual(ar.command(label(agent="pi")), f"cd '/work' && pi --session {SID}")
        self.assertTrue(ar.command(label(agent="kiro", session="sess_0123abcd")).endswith("launch-kiro sess_0123abcd"))
        self.assertTrue(ar.valid_session("custom.id_1"))

    def test_refuses_folders_that_cannot_be_typed_safely(self):
        for cwd in ("/it's", "/back\\slash", "/new\nline", "relative", "", None):
            self.assertIsNone(ar.command(label(cwd=cwd)), repr(cwd))


class FlagTests(unittest.TestCase):
    def test_keeps_claude_launch_flags_only(self):
        argv = ["--model", "opus", "--dangerously-skip-permissions", "--resume", SID, "fix the bug",
                "--add-dir", "/a", "/b", "--verbose", "-p", "--worktree", "w", "--permission-mode=plan", "--session-id", SID2]
        self.assertEqual(ar.launch_flags("claude", argv), [["--model", "opus"], ["--dangerously-skip-permissions"],
                                                           ["--add-dir", "/a", "/b"], ["--verbose"], ["--permission-mode=plan"]])

    def test_keeps_flags_codex_resume_accepts(self):
        argv = ["-m", "gpt-5", "-c", "model_reasoning_effort=high", "resume", SID2, "--full-auto",
                "-s", "workspace-write", "--model=o3", "-i", "shot.png", "--cd", "/x"]
        self.assertEqual(ar.launch_flags("codex", argv), [["-m", "gpt-5"], ["-c", "model_reasoning_effort=high"],
                                                          ["-s", "workspace-write"], ["--model=o3"]])

    def test_edge_cases(self):
        self.assertEqual(ar.launch_flags("claude", ["--model"]), [])                     # no value
        self.assertEqual(ar.launch_flags("claude", ["--model", "--verbose"]), [["--verbose"]])
        self.assertEqual(ar.launch_flags("claude", ["--add-dir", "--verbose"]), [["--verbose"]])
        self.assertEqual(ar.launch_flags("claude", ["--", "--model", "x"]), [])
        self.assertEqual(ar.launch_flags("claude", ["--model", "x" * 5000]), [])
        self.assertEqual(ar.launch_flags("claude", None), [])
        self.assertEqual(len(ar.flat(ar.launch_flags("claude", ["--add-dir", *["/d"] * 200]))), 0)

    def test_a_label_can_only_carry_kept_flags(self):
        raw = label()
        raw["args"] = ["--model", "x", "; rm -rf ~", "--evil", "--verbose"]
        self.assertEqual(ar.read_label({ar.LABEL: json.dumps(raw)})["args"], ["--model", "x", "--verbose"])
        raw["args"] = "--verbose"
        self.assertEqual(ar.read_label({ar.LABEL: json.dumps(raw)})["args"], [])

    def test_resume_command_with_flags(self):
        lbl = {**label(), "args": ["--model", "opus", "--append-system-prompt", "be brief", "--dangerously-skip-permissions"]}
        self.assertEqual(ar.command(lbl), f"cd '/work' && claude --resume {SID} --model opus "
                                          "--append-system-prompt 'be brief' --dangerously-skip-permissions")
        lbl["args"] = ["--append-system-prompt", "don't", "--model", "opus"]
        self.assertEqual(ar.command(lbl), f"cd '/work' && claude --resume {SID} --model opus")  # can't be typed: left out
        self.assertEqual(ar.resume_argv(lbl), ["claude", "--resume", SID, "--append-system-prompt", "don't", "--model", "opus"])
        codex = {**label(agent="codex", session=SID2), "args": ["-c", "a=b", "-s", "workspace-write"]}
        self.assertEqual(ar.command(codex), f"cd '/work' && codex resume {SID2} -c a=b -s workspace-write")

    def test_keeps_flags_the_other_resume_commands_accept(self):
        self.assertEqual(ar.launch_flags("grok", ["--resume", SID, "--model", "grok-4", "--always-approve",
                                                  "-c", "--permission-mode", "plan", "--worktree", "feat", "-p", "fix"]),
                         [["--model", "grok-4"], ["--always-approve"], ["--permission-mode", "plan"]])
        self.assertEqual(ar.launch_flags("agy", ["--conversation", SID, "--continue", "--model", "gemini",
                                                 "--dangerously-skip-permissions", "-p", "fix it"]),
                         [["--model", "gemini"], ["--dangerously-skip-permissions"]])
        self.assertEqual(ar.launch_flags("pi", ["--continue", "--model", "gpt-5", "--session", SID,
                                                "--thinking", "high", "--no-session", "-p", "hi"]),
                         [["--model", "gpt-5"], ["--thinking", "high"]])
        self.assertEqual(ar.launch_flags("kiro", ["chat", "--resume-id", SID, "--model", "claude",
                                                  "--trust-all-tools", "--no-interactive", "hello"]),
                         [["--model", "claude"], ["--trust-all-tools"]])


class FailureTests(unittest.TestCase):
    def test_last_words(self):
        self.assertEqual(ar.last_words("$ claude --resume x\nNo conversation found with session ID: x\n\nuser@host ~> \n"),
                         "No conversation found with session ID: x")
        self.assertIsNone(ar.last_words("user@host ~>"))
        self.assertIsNone(ar.last_words(""))

    def test_start_failed(self):
        back = terminal(pid=300, lbl=label(shell=100))
        self.assertTrue(ar.start_failed(back, ar.read_label(back["labels"]), BOOT))
        running = terminal(pid=300, fg_pid=301, fg_name="claude", lbl=label(shell=100))
        self.assertFalse(ar.start_failed(running, ar.read_label(running["labels"]), BOOT))
        noted = terminal(pid=300, lbl=label(shell=300))  # the hook noted it, then it was quit
        self.assertFalse(ar.start_failed(noted, ar.read_label(noted["labels"]), BOOT))

    def test_after(self):
        env = {"HC_TERMINAL_ID": "t1"}
        self.assertIsNone(ar.after("0", env=env))
        self.assertIsNone(ar.after("130", env=env))  # Ctrl+C: quit on purpose
        self.assertIsNone(ar.after("1", env={}))
        with tempfile.TemporaryDirectory() as run, mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": run}), \
             mock.patch.object(ar, "boot_id", return_value=BOOT):
            lost_term = terminal(pid=300, lbl=label(shell=100))
            with mock.patch.object(ar, "hc_json", return_value=lost_term):
                self.assertIsNone(ar.after("1", env=env))                 # no claim: `here` didn't start it
                Path(ar._claim_path("claude", SID)).write_text("999999999 1")
                self.assertIn("exited right away (code 1)", ar.after("1", env=env))
                self.assertFalse(os.path.exists(ar._claim_path("claude", SID)))
                Path(ar._claim_path("claude", SID)).write_text("999999999 1")
                old = time.time() - 60
                os.utime(ar._claim_path("claude", SID), (old, old))
                self.assertIsNone(ar.after("1", env=env))                 # ran a minute: not a failed resume
            Path(ar._claim_path("claude", SID)).write_text("999999999 1")
            with mock.patch.object(ar, "hc_json", return_value=terminal(pid=300, lbl=label(shell=300))):
                self.assertIsNone(ar.after("1", env=env))                 # the hook noted it


class PlanTests(unittest.TestCase):
    def test_bad_labels_are_reported_without_blocking_valid_terminals(self):
        with tempfile.TemporaryDirectory() as folder:
            transcript = Path(folder, "session.jsonl")
            transcript.write_text("{}\n")
            good = {**label(cwd=folder), "transcript": str(transcript)}
            missing_cwd = dict(good)
            del missing_cwd["cwd"]
            broken = terminal("bad-json")
            broken["labels"][ar.LABEL] = "{"
            terms = [terminal("missing-cwd", lbl=missing_cwd),
                     terminal("bad-date", lbl={**good, "at": "yesterday"}),
                     terminal("bad-transcript", lbl={**good, "transcript": []}),
                     broken, terminal("good", lbl=good)]
            todo, skipped = ar.plan(terms, BOOT)
        self.assertEqual([item["terminal"] for item in todo], ["good"])
        self.assertEqual({item["terminal"] for item in skipped},
                         {"missing-cwd", "bad-date", "bad-transcript", "bad-json"})
        for item in skipped:
            self.assertTrue(item["reason"].startswith("invalid session label:"), item)
            self.assertIn("agent", item)  # resume's skip logger accepts every item
            self.assertIn("session", item)

    def test_resumes_a_lost_agent_at_an_idle_shell(self):
        todo, skipped = run_plan([terminal(lbl=label(shell=100))])
        self.assertEqual(skipped, [])
        self.assertEqual(todo, [{"terminal": "t1", "where": "api / 1", "agent": "claude", "session": SID,
                                 "cwd": "/work", "command": f"cd '/work' && claude --resume {SID}"}])

    def test_leaves_running_and_unlabeled_terminals_alone(self):
        todo, skipped = run_plan([terminal(lbl=label(shell=300)), terminal("t2"), terminal("t3", state="finished", lbl=label())])
        self.assertEqual((todo, skipped), ([], []))

    def test_skips_a_session_still_open_elsewhere(self):
        todo, skipped = run_plan([terminal("t1", lbl=label(shell=100)), terminal("t2", pid=400, lbl=label(shell=400))])
        self.assertEqual(todo, [])
        self.assertEqual([(s["terminal"], s["reason"]) for s in skipped], [("t1", "open in another terminal")])

    def test_resumes_one_session_once_newest_first(self):
        todo, skipped = run_plan([terminal("t1", lbl=label(shell=1, at=5)), terminal("t2", pid=301, lbl=label(shell=2, at=9))])
        self.assertEqual([t["terminal"] for t in todo], ["t2"])
        self.assertEqual([(s["terminal"], s["reason"]) for s in skipped], [("t1", "resumed in another terminal")])

    def test_reasons(self):
        cases = [
            (terminal(pid=None, lbl=label()), {}, ar.NOT_STARTED),
            (terminal(fg_name="vim", lbl=label()), {}, "something else is running there"),
            (terminal(lbl=label()), {"folder_ok": lambda p: False}, "its folder is gone"),
            (terminal(lbl=label()), {"file_ok": lambda p: False}, "no saved conversation to resume"),
            (terminal(lbl=label(cwd="/it's")), {}, "its folder name can't be typed safely"),
        ]
        for term, checks, reason in cases:
            todo, skipped = run_plan([term], **checks)
            self.assertEqual(todo, [])
            self.assertEqual([s["reason"] for s in skipped], [reason])

    def test_claude_and_codex_with_the_same_id_are_different_sessions(self):
        todo, _ = run_plan([terminal("t1", lbl=label(shell=1)), terminal("t2", pid=301, lbl=label(agent="codex", shell=2))])
        self.assertEqual(sorted(t["agent"] for t in todo), ["claude", "codex"])


    def test_a_terminal_whose_shell_brought_the_agent_back(self):
        for fg in ({"name": "claude"}, {"name": "node-MainThread", "argv": ["node", "/usr/bin/codex"]},
                   {"name": "python3", "argv": ["python3", "/m/agent_resume.py", "here"]}):
            agent = "codex" if "codex" in str(fg) else "claude"
            term = terminal(lbl=label(agent=agent))
            term["foreground"] = {"pid": 301, **fg}
            _, skipped = run_plan([term])
            self.assertEqual([s["reason"] for s in skipped], [ar.BY_SHELL], fg)


class HereTests(unittest.TestCase):
    def decide(self, term, shell=300, **checks):
        return ar.decide_here(term, shell, BOOT, **{"folder_ok": lambda p: True, "file_ok": lambda p: True, **checks})

    def test_brings_back_a_lost_agent(self):
        found, why = self.decide(terminal(lbl=label(shell=100)))
        self.assertIsNone(why)
        self.assertEqual(found["session"], SID)
        found, why = self.decide(terminal(lbl=label(shell=300, boot="old")))
        self.assertIsNone(why)

    def test_leaves_everything_else(self):
        cases = [
            (terminal(lbl=label(shell=100)), {"shell": 301}, "not the terminal's own shell"),  # a nested shell
            (terminal(lbl=label(shell=100), state="finished"), {}, "not the terminal's own shell"),
            (terminal(), {}, "no session noted"),
            (terminal(lbl=label(shell=300)), {}, "agent not lost"),
            (terminal(lbl=label(shell=100)), {"folder_ok": lambda p: False}, "its folder is gone"),
            (terminal(lbl=label(shell=100)), {"file_ok": lambda p: False}, "no saved conversation to resume"),
        ]
        for term, extra, why in cases:
            self.assertEqual(self.decide(term, **extra), (None, why))

    def test_guards(self):
        self.assertEqual(ar.here(env={}), "not in a Herdr terminal")
        self.assertEqual(ar.here(env={"HC_TERMINAL_ID": "t1", "AGENT_RESUME_AUTO": "0"}), "turned off")

    def test_bad_label_is_reported_without_starting_an_agent(self):
        bad = label()
        del bad["cwd"]
        env = {"HC_TERMINAL_ID": "t1"}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(ar, "hc_json", return_value=terminal(lbl=bad)), \
             mock.patch.object(ar.os, "getppid", return_value=300), \
             mock.patch.object(ar, "claim") as claim, \
             mock.patch.object(ar, "log") as log, \
             mock.patch("sys.stderr", new_callable=StringIO) as err:
            self.assertEqual(ar.main(["agent_resume.py", "here"]), 0)
        claim.assert_not_called()
        self.assertIn("invalid session label: cwd", err.getvalue())
        log.assert_called_once()

    def test_concurrent_claim_and_cleanup_cannot_steal_an_unwritten_claim(self):
        ctx = multiprocessing.get_context("spawn")
        for stale in (False, True):
            with self.subTest(stale=stale), tempfile.TemporaryDirectory() as run, \
                 mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": run}):
                path = Path(ar._claim_path("claude", SID))
                if stale:
                    path.write_text("999999999 1")
                ready, finish_write, finish_process = ctx.Event(), ctx.Event(), ctx.Event()
                received, sent = ctx.Pipe(duplex=False)
                writer = ctx.Process(target=paused_claim,
                                     args=(run, ready, finish_write, finish_process, sent))
                writer.start()
                sent.close()
                try:
                    self.assertTrue(ready.wait(5), "writer never reached the claim file")
                    # Custom ids may end in '.lock'; cleaning up a different
                    # session must not remove this writer's guard file either.
                    for session in (SID, SID + ".lock"):
                        with mock.patch.object(ar, "hc_json", return_value=terminal(lbl=label(session=session))), \
                             mock.patch.object(ar, "boot_id", return_value=BOOT), \
                             mock.patch.object(ar, "log"):
                            self.assertIsNone(ar.after("1", env={"HC_TERMINAL_ID": "t1"}))
                        self.assertFalse(ar.claim("claude", SID))
                    self.assertTrue(path.exists(), "cleanup removed the active writer's claim")
                    finish_write.set()
                    self.assertTrue(received.poll(5), "writer did not finish its claim")
                    self.assertTrue(received.recv())
                    self.assertEqual(ar.claim_holder("claude", SID), writer.pid)
                    self.assertFalse(ar.claim("claude", SID))
                finally:
                    finish_write.set()
                    finish_process.set()
                    writer.join(5)
                    if writer.is_alive():
                        writer.terminate()
                        writer.join(5)
                    received.close()
                self.assertEqual(writer.exitcode, 0)
                self.assertTrue(ar.claim("claude", SID))  # stale ownership is reclaimable

    def test_claims_a_session_once(self):
        with tempfile.TemporaryDirectory() as run, mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": run}):
            self.assertIsNone(ar.claim_holder("claude", SID))
            self.assertTrue(ar.claim("claude", SID))
            self.assertEqual(ar.claim_holder("claude", SID), os.getpid())
            self.assertFalse(ar.claim("claude", SID))
            self.assertTrue(ar.claim("codex", SID))
            Path(ar._claim_path("claude", SID)).write_text("999999999 1")  # a gone process
            self.assertIsNone(ar.claim_holder("claude", SID))
            self.assertTrue(ar.claim("claude", SID))

    def test_failed_claim_write_releases_the_lock_for_retry(self):
        with tempfile.TemporaryDirectory() as run, mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": run}):
            with mock.patch.object(ar, "_stamp", side_effect=OSError("cannot read process")):
                with self.assertRaises(OSError):
                    ar.claim("claude", SID)
            self.assertTrue(ar.claim("claude", SID))


class ProcessTreeTests(unittest.TestCase):
    # 50 hook sh -> 40 claude -> 30 fish (the terminal) -> 20 herdr-core -> 1
    TREE = {50: (40, {"sh"}), 40: (30, {"claude"}), 30: (20, {"fish"}), 20: (1, {"herdr-core"}),
            # 90 claude -p -> 80 bash (a tool) -> 40 claude
            90: (80, {"claude"}), 80: (40, {"bash"}),
            # 70 codex -> 60 node (codex.js) -> 30 fish
            70: (60, {"codex"}), 60: (30, {"node"}),
            # 15 claude in tmux -> 10 tmux server -> 1
            15: (10, {"claude"}), 10: (1, {"tmux: server"}),
            # Kiro's own launcher: 110 helper -> bun -> kiro-cli-chat -> kiro-cli -> fish
            85: (30, {"kiro-cli"}), 95: (85, {"kiro-cli-chat"}), 100: (95, {"bun"}), 110: (100, {"kiro-cli-chat"}),
            # The same launcher under grok, which is a different agent.
            46: (30, {"grok"}), 86: (46, {"kiro-cli"}), 96: (86, {"kiro-cli-chat"}),
            101: (96, {"bun"}), 111: (101, {"kiro-cli-chat"})}

    def lookup(self, pid):
        if pid not in self.TREE:
            return None
        ppid, names = self.TREE[pid]
        return {"ppid": ppid, "names": names, "start": None}

    def test_finds_the_nearest_agent(self):
        self.assertEqual(ar.find_agent("claude", 50, self.lookup), 40)
        self.assertEqual(ar.find_agent("codex", 70, self.lookup), 70)
        self.assertIsNone(ar.find_agent("codex", 50, self.lookup))

    def test_placement(self):
        self.assertEqual(ar.placement(40, 30, self.lookup), "direct")
        self.assertEqual(ar.placement(70, 30, self.lookup), "direct")  # through codex's node wrapper
        self.assertEqual(ar.placement(90, 30, self.lookup), "nested")
        self.assertEqual(ar.placement(15, 30, self.lookup), "outside")
        self.assertEqual(ar.placement(30, 30, self.lookup), "direct")  # the agent is the terminal's program
        self.assertEqual(ar.placement(110, 30, self.lookup), "nested")  # parent kiro-cli counts as another agent
        self.assertEqual(ar.placement(ar.kiro_launcher(110, self.lookup), 30, self.lookup), "direct")
        self.assertEqual(ar.placement(ar.kiro_launcher(111, self.lookup), 30, self.lookup), "nested")  # grok is in between


class HookTests(unittest.TestCase):
    ENV = {"HC_TERMINAL_ID": "t7"}

    def payload(self, **extra):
        return json.dumps({"hook_event_name": "SessionStart", "session_id": SID, "transcript_path": "/t/x.jsonl",
                           "cwd": "/work", "source": "startup", **extra})

    def test_guards(self):
        self.assertEqual(ar.hook("claude", self.payload(), env={}), "not in a Herdr terminal")
        self.assertEqual(ar.hook("claude", "{", env=self.ENV), "input is not JSON")
        self.assertEqual(ar.hook("claude", self.payload(hook_event_name="Stop"), env=self.ENV), "not SessionStart")
        self.assertEqual(ar.hook("claude", self.payload(agent_id="sub"), env=self.ENV), "subagent")
        self.assertEqual(ar.hook("claude", self.payload(session_id="$(boom)"), env=self.ENV), "no usable session id")
        self.assertEqual(ar.hook("claude", self.payload(transcript_path=None), env=self.ENV),
                         "no transcript: the session can't be resumed")
        self.assertEqual(ar.hook("codex", self.payload(), env={**self.ENV, "CODEX_THREAD_ID": SID2}), "codex sub-thread")

    def test_saves_a_direct_session(self):
        with mock.patch.object(ar, "find_agent", return_value=40), \
             mock.patch.object(ar, "hc_json", return_value={"state": "live", "pid": 30}), \
             mock.patch.object(ar, "placement", return_value="direct"), \
             mock.patch.object(ar, "remember") as remember:
            self.assertEqual(ar.hook("codex", self.payload(), env={**self.ENV, "CODEX_THREAD_ID": SID}), "saved")
        remember.assert_called_once_with("t7", "codex", SID, "/work", "/t/x.jsonl", 40, 30, home=None)
        with mock.patch.object(ar, "find_agent", return_value=40), \
             mock.patch.object(ar, "hc_json", return_value={"state": "live", "pid": 30}), \
             mock.patch.object(ar, "placement", return_value="direct"), \
             mock.patch.object(ar, "remember") as remember:
            self.assertEqual(ar.hook("claude", self.payload(), env={**self.ENV, "CLAUDE_CONFIG_DIR": "/h/.claude2"}), "saved")
        self.assertEqual(remember.call_args.kwargs, {"home": "/h/.claude2"})

    def saved(self, agent, raw, env=None):
        with mock.patch.object(ar, "find_agent", return_value=40), \
             mock.patch.object(ar, "hc_json", return_value={"state": "live", "pid": 30}), \
             mock.patch.object(ar, "placement", return_value="direct"), \
             mock.patch.object(ar, "remember") as remember:
            outcome = ar.hook(agent, raw, env={**self.ENV, **(env or {})})
        return outcome, remember

    def test_grok_agy_pi_and_kiro_payloads(self):
        outcome, remember = self.saved("grok", json.dumps({
            "hookEventName": "session_start", "sessionId": SID, "cwd": "/work", "transcriptPath": "/t/x.jsonl"}))
        self.assertEqual(outcome, "saved")
        remember.assert_called_once_with("t7", "grok", SID, "/work", "/t/x.jsonl", 40, 30, home=None)

        outcome, remember = self.saved("grok", json.dumps({"hook_event_name": "SessionStart", "cwd": "/work"}),
                                       env={"GROK_SESSION_ID": SID})
        self.assertEqual(outcome, "saved")
        self.assertTrue(remember.call_args[0][4].endswith(f"/.grok/sessions/%2Fwork/{SID}/updates.jsonl"))

        outcome, remember = self.saved("agy", json.dumps({
            "conversationId": SID, "workspacePaths": ["/work"], "transcriptPath": "/t/x.jsonl"}))
        self.assertEqual(outcome, "saved")
        remember.assert_called_once_with("t7", "agy", SID, "/work", "/t/x.jsonl", 40, 30, home=None)

        outcome, remember = self.saved("agy", json.dumps({
            "hookEventName": "PreInvocation", "conversationId": SID, "workspacePaths": ["/repo"],
            "transcriptPath": "/t/x.jsonl"}))
        self.assertEqual(outcome, "saved")
        self.assertEqual(remember.call_args[0][3], "/repo")

        outcome, remember = self.saved("pi", self.payload())
        self.assertEqual(outcome, "saved")
        remember.assert_called_once_with("t7", "pi", SID, "/work", "/t/x.jsonl", 40, 30, home=None)

        outcome, remember = self.saved("kiro", json.dumps({
            "hook_event_name": "SessionStart", "session_id": "sess_" + SID, "cwd": "/proj"}))
        self.assertEqual(outcome, "saved")
        self.assertEqual(remember.call_args[0][3], "/proj")
        self.assertTrue(remember.call_args[0][4].endswith(f"/sess_{SID}/session.json"))

        outcome, remember = self.saved("kiro", json.dumps({
            "hook_event_name": "UserPromptSubmit", "session_id": "sess_" + SID, "cwd": "/proj", "prompt": "hi"}))
        self.assertEqual(outcome, "saved")

        self.assertEqual(ar.hook("grok", json.dumps({"hook_event_name": "SessionStart", "session_id": SID,
                                                    "subagentType": "explore", "transcript_path": "/t/x.jsonl",
                                                    "cwd": "/work"}), env=self.ENV), "subagent")
        self.assertIsNone(ar.default_transcript("claude", SID, "/work"))
        self.assertIsNone(ar.default_transcript("pi", SID, "/work"))

    def test_a_repeat_of_the_same_session_does_not_note_it_again(self):
        lbl = label(agent="agy", shell=30, pid=40)
        terminal = {"state": "live", "pid": 30, "labels": {ar.LABEL: json.dumps(lbl)}}
        with mock.patch.object(ar, "find_agent", return_value=40), \
             mock.patch.object(ar, "hc_json", return_value=terminal), \
             mock.patch.object(ar, "placement", return_value="direct"), \
             mock.patch.object(ar, "remember") as remember:
            outcome = ar.hook("agy", json.dumps({"conversationId": SID, "workspacePaths": ["/work"],
                                                 "transcriptPath": lbl["transcript"]}), env=self.ENV)
        self.assertEqual(outcome, "already noted")
        remember.assert_not_called()

    def test_hook_stdout_stays_quiet_except_where_the_agent_requires_it(self):
        with mock.patch.object(ar, "hook", return_value="saved"), \
             mock.patch.object(ar, "log"), \
             mock.patch("sys.stdin", StringIO("{}")):
            for agent, expected in (("claude", ""), ("agy", "{}\n"), ("pi", "saved\n")):
                with mock.patch("sys.stdout", new_callable=StringIO) as out:
                    self.assertEqual(ar.main(["agent_resume.py", "hook", agent]), 0)
                self.assertEqual(out.getvalue(), expected, agent)

    def test_process_ancestry_preserves_outer_session(self):
        # Real find_agent/placement logic; only the OS and label write are mocked.
        for agent, name in (("claude", "claude"), ("codex", "codex"), ("kiro", "kiro-cli")):
            for nested in (False, True):
                tree = {30: {"ppid": 1, "names": {"fish"}},
                        40: {"ppid": 30, "names": {name}},
                        70: {"ppid": 40, "names": {"bash"}},
                        90: {"ppid": 70, "names": {name}},
                        100: {"ppid": 90 if nested else 40, "names": {"sh"}}}
                if agent == "kiro":
                    tree[100]["ppid"] = 110
                    tree[110] = {"ppid": 120, "names": {"kiro-cli-chat"}}
                    tree[120] = {"ppid": 130, "names": {"bun"}}
                    tree[130] = {"ppid": 90 if nested else 40, "names": {"kiro-cli-chat"}}
                terminal = {"state": "live", "pid": 30, "foreground": {"pid": 40, "name": name}}
                sid = "sess_" + SID if agent == "kiro" else SID
                with self.subTest(agent=agent, nested=nested), \
                     mock.patch.object(ar, "_proc_linux", side_effect=tree.get), \
                     mock.patch.object(ar.os.path, "isdir", return_value=True), \
                     mock.patch.object(ar.os, "getppid", return_value=100), \
                     mock.patch.object(ar, "hc_json", return_value=terminal), \
                     mock.patch.object(ar, "remember") as remember:
                    outcome = ar.hook(agent, self.payload(session_id=sid), env=self.ENV)
                if nested:
                    self.assertEqual(outcome, "agent runs nested")
                    remember.assert_not_called()
                else:
                    self.assertEqual(outcome, "saved")
                    self.assertEqual(remember.call_args.args[5], 40)

    def test_kiro_only_accepts_v3_sessions(self):
        self.assertEqual(ar.hook("kiro", self.payload(), env=self.ENV), "Kiro V2 is not supported")
        self.assertIsNone(ar.read_label({ar.LABEL: json.dumps(label(agent="kiro"))}))
        self.assertFalse(ar.is_session_event("kiro", {"hook_event_name": "agentSpawn"}))

    def test_kiro_metadata_location_and_forced_engine(self):
        with tempfile.TemporaryDirectory() as home:
            sid = "sess_" + SID
            predicted = Path(ar.default_transcript("kiro", sid, "/proj", home))
            self.assertEqual(predicted.name, "session.json")
            metadata = Path(home, ".kiro", "sessions", "multiple-roots", sid, "session.json")
            metadata.parent.mkdir(parents=True)
            metadata.write_text('{}')
            self.assertEqual(ar.default_transcript("kiro", sid, "/proj", home), str(metadata))
            saved = {**label(agent="kiro", session=sid), "args": ["--v2", "--agent-engine", "v2", "--mode", "spec"]}
            self.assertEqual(ar.resume_argv(saved), ["kiro-cli", "chat", "--v3", "--resume-id", sid, "--mode", "spec"])

    def test_skips_nested_agents(self):
        with mock.patch.object(ar, "find_agent", return_value=90), \
             mock.patch.object(ar, "hc_json", return_value={"state": "live", "pid": 30}), \
             mock.patch.object(ar, "placement", return_value="nested"), \
             mock.patch.object(ar, "remember") as remember:
            self.assertEqual(ar.hook("claude", self.payload(), env=self.ENV), "agent runs nested")
        remember.assert_not_called()


class KiroLifecycleTests(unittest.TestCase):
    def test_exit_without_a_prompt_forgets_session_and_failure_allows_retry(self):
        original = label(agent="kiro", session="sess_" + SID, shell=10, pid=11)
        current = {**original, "shell": 30, "pid": 40}
        terminal = {"pid": 30, "labels": {ar.LABEL: json.dumps(current)}}
        for code, elapsed, restore in ((0, 1, False), (130, 1, False), (1, 1, True), (1, 60, False)):
            with self.subTest(code=code, elapsed=elapsed), \
                 mock.patch.object(ar, "hc_json", return_value=terminal), \
                 mock.patch.object(ar, "hc") as hc:
                ar.kiro_finished("t7", original, 30, 40, code, elapsed)
                value = hc.call_args.args[0][-1]
                if restore:
                    self.assertEqual(json.loads(value.split("=", 1)[1]), original)
                else:
                    self.assertEqual(value, ar.LABEL + "=")

    def test_old_job_cannot_clear_a_replacement(self):
        original = label(agent="kiro", session="sess_" + SID)
        for shell, pid in ((30, 99), (99, 40)):
            terminal = {"pid": shell, "labels": {ar.LABEL: json.dumps({**original, "pid": pid})}}
            with mock.patch.object(ar, "hc_json", return_value=terminal), mock.patch.object(ar, "hc") as hc:
                ar.kiro_finished("t7", original, 30, 40, 0, 60)
                hc.assert_not_called()

    def test_wrapper_records_child_before_waiting_and_keeps_launch_flags(self):
        saved = {**label(agent="kiro", session="sess_" + SID), "args": ["--mode", "spec"]}
        def run(argv, cwd, started):
            self.assertIn("--v3", argv)
            started(40)
            return 0
        with mock.patch.object(ar, "run_as_job", side_effect=run), \
             mock.patch.object(ar, "remember") as remember, \
             mock.patch.object(ar, "kiro_finished") as finish:
            self.assertEqual(ar.run_kiro("t7", saved, 30), 0)
        self.assertEqual(remember.call_args.kwargs, {"watcher": False, "launch_args": ["--mode", "spec"]})
        self.assertEqual(finish.call_args.args[:5], ("t7", saved, 30, 40, 0))


class ClaudeRegistryTests(unittest.TestCase):
    @staticmethod
    def registry(config, pid, session, start=None):
        os.makedirs(os.path.join(config, "sessions"), exist_ok=True)
        os.makedirs(os.path.join(config, "projects", "-work"), exist_ok=True)
        Path(config, "projects", "-work", f"{session}.jsonl").write_text("{}\n")
        info = {"pid": pid, "sessionId": session, "cwd": "/work", "kind": "interactive"}
        if start is not None:
            info["procStart"] = str(start)
        Path(config, "sessions", f"{pid}.json").write_text(json.dumps(info))
        return os.path.join(config, "projects", "-work", f"{session}.jsonl")

    def test_reads_a_session_of_another_config_folder(self):
        with tempfile.TemporaryDirectory() as home:
            other = os.path.join(home, ".claude-hz")
            transcript = self.registry(other, 41, SID2)
            self.assertIsNone(ar.claude_session_of(41, home))                     # not under ~/.claude
            self.assertEqual(ar.claude_session_of(41, home, config=other), (SID2, "/work", transcript))

    def test_a_registry_file_left_by_an_earlier_process_is_not_this_one(self):
        with tempfile.TemporaryDirectory() as home:
            config = os.path.join(home, ".claude")
            self.registry(config, 40, SID, start=1234)
            same = lambda pid: {"ppid": 1, "names": {"claude"}, "start": 1234}
            other = lambda pid: {"ppid": 1, "names": {"claude"}, "start": 9999}
            unknown = lambda pid: {"ppid": 1, "names": {"claude"}, "start": None}   # macOS: no start time
            self.assertIsNotNone(ar.claude_session_of(40, home, lookup=same))
            self.assertIsNone(ar.claude_session_of(40, home, lookup=other))
            self.assertIsNotNone(ar.claude_session_of(40, home, lookup=unknown))
            Path(config, "sessions", "40.json").write_text("[1]")
            self.assertIsNone(ar.claude_session_of(40, home, lookup=same))

    def test_proc_env(self):
        self.assertIsNone(ar.proc_env(999999999, "CLAUDE_CONFIG_DIR"))
        with mock.patch("builtins.open", side_effect=PermissionError("denied")):
            self.assertIsNone(ar.proc_env(1, "CLAUDE_CONFIG_DIR"))
        environ = b"PATH=/bin\0CLAUDE_CONFIG_DIR_X=/no\0CLAUDE_CONFIG_DIR=/h/.claude-hz\0"
        with mock.patch("builtins.open", mock.mock_open(read_data=environ)):
            self.assertEqual(ar.proc_env(5, "CLAUDE_CONFIG_DIR"), "/h/.claude-hz")
            self.assertIsNone(ar.proc_env(5, "CODEX_HOME"))

    def test_adopt_uses_each_sessions_own_config_folder(self):
        with tempfile.TemporaryDirectory() as home:
            default, other = os.path.join(home, ".claude"), os.path.join(home, ".claude-hz")
            t_default = self.registry(default, 40, SID)
            t_other = self.registry(other, 41, SID2)
            terms = [terminal("t1", pid=30, fg_pid=40, fg_name="claude"),
                     terminal("t2", pid=31, fg_pid=41, fg_name="claude"),
                     terminal("t3", pid=32, fg_pid=42, fg_name="claude")]   # environ unreadable, not in ~/.claude
            environ = {40: None, 41: other, 42: None}
            with mock.patch.dict(os.environ, {"HOME": home}), \
                 mock.patch.object(ar, "gather", return_value=terms), \
                 mock.patch.object(ar, "proc_env", side_effect=lambda pid, name: environ[pid]), \
                 mock.patch.object(ar, "placement", return_value="direct"), \
                 mock.patch.object(ar, "log"), \
                 mock.patch.object(ar, "remember") as remember:
                out = ar.adopt()
        self.assertEqual([a["terminal"] for a in out["adopted"]], ["t1", "t2"])
        self.assertEqual([(s["terminal"], s["reason"]) for s in out["skipped"]], [("t3", "session not found")])
        self.assertEqual(remember.call_args_list, [
            mock.call("t1", "claude", SID, "/work", t_default, 40, 30, home=None),
            mock.call("t2", "claude", SID2, "/work", t_other, 41, 31, home=other)])

    def test_adopted_label_carries_the_config_folder(self):
        with mock.patch.object(ar, "hc") as hc, mock.patch.object(ar, "proc_argv", return_value=None), \
             mock.patch.object(ar, "boot_id", return_value=BOOT):
            ar.remember("t2", "claude", SID2, "/work", "/t/y.jsonl", 41, 31, watcher=False, home="/h/.claude-hz")
        saved = ar.read_label({ar.LABEL: hc.call_args.args[0][2].split("=", 1)[1]})
        self.assertEqual(ar.resume_argv(saved)[:2], ["env", "CLAUDE_CONFIG_DIR=/h/.claude-hz"])

    def test_reads_a_running_session(self):
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, ".claude", "sessions"))
            os.makedirs(os.path.join(home, ".claude", "projects", "-work"))
            Path(home, ".claude", "projects", "-work", f"{SID}.jsonl").write_text("{}\n")
            Path(home, ".claude", "sessions", "40.json").write_text(json.dumps(
                {"pid": 40, "sessionId": SID, "cwd": "/work", "kind": "interactive"}))
            self.assertEqual(ar.claude_session_of(40, home), (SID, "/work", os.path.join(home, ".claude", "projects", "-work", f"{SID}.jsonl")))
            self.assertIsNone(ar.claude_session_of(41, home))
            Path(home, ".claude", "sessions", "40.json").write_text(json.dumps(
                {"pid": 40, "sessionId": SID, "cwd": "/work", "kind": "background"}))
            self.assertIsNone(ar.claude_session_of(40, home))


class ResumeRaceTests(unittest.TestCase):
    """A restored shell younger than SHELL_SETTLE is waited for; what's in the terminal is
    checked again after that wait, right before typing."""

    def run_resume(self, after_wait, age=0.5, holders=(None, None)):
        with tempfile.TemporaryDirectory() as run:
            Path(run, "t.jsonl").write_text("{}\n")
            lbl = {**label(shell=100, cwd=run), "transcript": str(Path(run, "t.jsonl"))}
            planned = terminal(lbl=lbl)
            gets = [planned, after_wait(lbl)] if after_wait else [planned]
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": run}), \
                 mock.patch.object(ar, "boot_id", return_value=BOOT), \
                 mock.patch.object(ar, "gather", return_value=[planned]), \
                 mock.patch.object(ar, "hc_json", side_effect=gets) as get, \
                 mock.patch.object(ar, "shell_age", return_value=age), \
                 mock.patch.object(ar, "claim_holder", side_effect=list(holders)), \
                 mock.patch.object(ar.time, "sleep") as sleep, \
                 mock.patch.object(ar, "failed_start", return_value=None), \
                 mock.patch.object(ar, "log"), \
                 mock.patch.object(ar, "hc") as hc:
                out = ar.resume(wait=0)
        return out, get, hc, sleep

    def reasons(self, out):
        return [s["reason"] for s in out["skipped"]]

    def test_types_into_a_settled_shell_without_a_second_look(self):
        out, get, hc, sleep = self.run_resume(None, age=30)
        self.assertEqual(len(out["resumed"]), 1)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(hc.call_args.args[0][:2], ["send", "t1"])

    def test_types_when_the_shell_is_still_idle_after_the_wait(self):
        out, get, hc, sleep = self.run_resume(lambda lbl: terminal(lbl=lbl))
        self.assertEqual(len(out["resumed"]), 1)
        self.assertEqual(get.call_count, 2)
        sleep.assert_any_call(ar.SHELL_SETTLE - 0.5)
        hc.assert_called_once()

    def test_does_not_type_once_something_started_during_the_wait(self):
        cases = [
            # The shell's own `here` brought the agent back meanwhile.
            (lambda lbl: terminal(lbl=lbl, fg_pid=301, fg_name="claude"), (None, None), ar.BY_SHELL),
            (lambda lbl: {**terminal(lbl=lbl, fg_pid=301, fg_name="python3"),
                          "foreground": {"pid": 301, "name": "python3", "argv": ["python3", "/m/agent_resume.py", "here"]}},
             (None, None), ar.BY_SHELL),
            (lambda lbl: terminal(lbl=lbl), (None, 4242), ar.BY_SHELL),          # claimed during the wait
            (lambda lbl: terminal(lbl=lbl, fg_pid=301, fg_name="vim"), (None, None), "something else is running there"),
            (lambda lbl: terminal(pid=301, lbl=lbl), (None, None), "its shell restarted"),
            (lambda lbl: terminal(lbl=lbl, state="finished"), (None, None), "the terminal closed"),
            (lambda lbl: terminal(lbl={**lbl, "shell": 300}), (None, None), "its session changed"),  # noted again
            (lambda lbl: terminal(), (None, None), "its session changed"),                          # forgotten
        ]
        for after_wait, holders, reason in cases:
            with self.subTest(reason=reason):
                out, get, hc, sleep = self.run_resume(after_wait, holders=holders)
                self.assertEqual(out["resumed"], [])
                self.assertEqual(self.reasons(out), [reason])
                hc.assert_not_called()

    def test_first_look_reports_a_shell_bringing_the_agent_back(self):
        out, get, hc, sleep = self.run_resume(None, holders=(4242,))
        self.assertEqual(self.reasons(out), [ar.BY_SHELL])
        hc.assert_not_called()


class HereOutputTests(unittest.TestCase):
    def test_status_line_cannot_carry_escape_sequences(self):
        cwd = "/w\x1b]0;pwned\x07\x9b2J"
        raw = {**label(shell=100, cwd=cwd), "args": ["--append-system-prompt", "a\x1b[2Jb"]}
        saved = ar.read_label({ar.LABEL: json.dumps(raw)})
        with mock.patch.object(ar, "hc_json", return_value=terminal(lbl=raw)), \
             mock.patch.object(ar, "decide_here", return_value=(saved, None)), \
             mock.patch.object(ar, "claim", return_value=True), \
             mock.patch.object(ar, "needs_own_job", return_value=False), \
             mock.patch.object(ar, "_default_signals"), \
             mock.patch.object(ar, "log"), \
             mock.patch.object(ar.os, "chdir") as chdir, \
             mock.patch.object(ar.os, "execvp") as execvp, \
             mock.patch("sys.stderr", new_callable=StringIO) as err:
            ar.here(env={"HC_TERMINAL_ID": "t1"}, shell_pid=300)
        line = err.getvalue()
        self.assertTrue(line.startswith("\033[2magent-resume: ") and line.endswith("\033[0m\n"), repr(line))
        inner = line[len("\033[2m"):-len("\033[0m\n")]
        self.assertFalse([c for c in inner if ord(c) < 0x20 or 0x7f <= ord(c) <= 0x9f], repr(inner))
        self.assertIn("/w?]0;pwned??2J", inner)
        # What runs is unchanged.
        chdir.assert_called_once_with(cwd)
        self.assertEqual(execvp.call_args.args[1], ["claude", "--resume", SID, "--append-system-prompt", "a\x1b[2Jb"])

    def test_printable(self):
        self.assertEqual(ar.printable("plain /a b/ü"), "plain /a b/ü")
        self.assertEqual(ar.printable("a\nb\rc\x00d\x7fe\x85f"), "a?b?c?d?e?f")


class WatchTests(unittest.TestCase):
    def watch(self, stopping, label_pid=200):
        current = terminal(pid=100, lbl=label(shell=100, pid=label_pid))
        with mock.patch.object(ar, "runtime_lock", return_value=99), \
             mock.patch.object(ar, "wait_exit"), \
             mock.patch.object(ar.time, "sleep"), \
             mock.patch.object(ar, "alive", return_value=True), \
             mock.patch.object(ar, "shutting_down", side_effect=list(stopping)), \
             mock.patch.object(ar, "hc_json", return_value=current) as get, \
             mock.patch.object(ar, "hc") as hc:
            return ar.watch("t1", 200, 100), get, hc

    def test_forgets_a_session_the_person_quit(self):
        outcome, get, hc = self.watch([False, False])
        self.assertEqual(outcome, "forgot " + SID)
        hc.assert_called_once_with(["label", "t1", ar.LABEL + "="])

    def test_keeps_the_session_while_the_system_is_stopping(self):
        outcome, get, hc = self.watch([True])
        self.assertEqual(outcome, "kept: the system is stopping")
        get.assert_not_called()   # `hc get` could start the core the shutdown just stopped
        hc.assert_not_called()
        outcome, get, hc = self.watch([False, True])
        self.assertEqual(outcome, "kept: the system is stopping")
        hc.assert_not_called()

    def test_a_newer_session_is_left_alone(self):
        outcome, get, hc = self.watch([False, False], label_pid=201)
        self.assertEqual(outcome, "a newer session took over")
        hc.assert_not_called()

    def test_shutting_down_reads_the_system_and_user_managers(self):
        def states(system, user):
            def run(args, **kwargs):
                state = user if "--user" in args else system
                if isinstance(state, Exception):
                    raise state
                return ar.subprocess.CompletedProcess(args, 0 if state == "running" else 1, stdout=state + "\n")
            return run
        for system, user, expected in (("running", "running", False), ("degraded", "running", False),
                                       ("stopping", "running", True), ("running", "stopping", True),
                                       ("offline", "offline", False),
                                       (FileNotFoundError("systemctl"), FileNotFoundError("systemctl"), False),
                                       (ar.subprocess.TimeoutExpired("systemctl", 3), "stopping", True)):
            with self.subTest(system=system, user=user), \
                 mock.patch.object(ar.subprocess, "run", side_effect=states(system, user)):
                self.assertEqual(ar.shutting_down(), expected)


class RuntimeDirTests(unittest.TestCase):
    def test_refuses_a_folder_someone_else_could_have_made(self):
        with tempfile.TemporaryDirectory() as base, mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": base}):
            folder = Path(base, f"herdr-agent-resume-{os.getuid()}")
            folder.mkdir(mode=0o700)
            os.chmod(folder, 0o777)
            with self.assertRaises(OSError):
                ar.runtime_dir()
            os.chmod(folder, 0o700)
            self.assertEqual(ar.runtime_dir(), str(folder))
            folder.rmdir()
            elsewhere = Path(base, "elsewhere")
            elsewhere.mkdir(mode=0o700)
            folder.symlink_to(elsewhere)
            with self.assertRaises(OSError):
                ar.runtime_dir()

    def test_a_pass_reports_it_as_an_error(self):
        with mock.patch.object(ar, "resume", side_effect=OSError("not private")), \
             mock.patch("sys.stdout", new_callable=StringIO) as out:
            self.assertEqual(ar.main(["agent_resume.py", "resume"]), 1)
        self.assertEqual(json.loads(out.getvalue()), {"error": "not private"})


if __name__ == "__main__":
    unittest.main()
