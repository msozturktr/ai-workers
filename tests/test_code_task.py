"""Offline tests for code_task.py (no real agy/opencode/git calls)."""
import _env  # noqa: F401  (must come first)
import io
import json
import os
import signal
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import code_task as CT


def _cp(args, stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess(
        args=args, returncode=returncode, stdout=stdout, stderr=stderr
    )


class _FakePopen:
    """Minimal Popen double that writes scripted output to stdout file."""

    def __init__(self, *, pid=42424, returncode=0, output="",
                 timeout_count=0, kill_timeout=False):
        self.pid = pid
        self._returncode = returncode
        self._output = output
        self._timeout_count = timeout_count
        self._kill_timeout = kill_timeout
        self.wait_calls = []
        self.terminated = False
        self.killed = False
        self.captured_cmd = None
        self.captured_kw = None

    def __call__(self, cmd, **kw):
        self.captured_cmd = list(cmd)
        self.captured_kw = dict(kw)
        out_f = kw.get("stdout")
        if out_f is not None and self._output:
            out_f.write(self._output)
            out_f.flush()
        return self

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        if self._timeout_count > 0:
            self._timeout_count -= 1
            raise subprocess.TimeoutExpired(self.captured_cmd or ["agy"], timeout)
        return self._returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


class AllowListDetectionTest(unittest.TestCase):
    def test_empty_project_has_only_always_allow(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(CT.detect_project_commands(d), [])
            self.assertEqual(CT.build_allow_list(d), list(CT.ALWAYS_ALLOW))

    def test_auto_detects_each_ecosystem(self):
        cases = [
            (["MyApp.csproj"], ["dotnet"]),
            (["project.godot"], ["godot-dotnet"]),
            (["package.json"], ["npm", "npx", "node"]),
            (["pyproject.toml"], ["python3"]),
            (["requirements.txt"], ["python3"]),
            (["src/main.py"], ["python3"]),
            (["Cargo.toml"], ["cargo"]),
            (["build.gradle"], ["./gradlew", "gradle"]),
            (["build.gradle.kts"], ["./gradlew", "gradle"]),
        ]
        for rel_files, expected in cases:
            with self.subTest(files=rel_files), tempfile.TemporaryDirectory() as d:
                for rel in rel_files:
                    full = os.path.join(d, rel)
                    os.makedirs(os.path.dirname(full), exist_ok=True)
                    with open(full, "w", encoding="utf-8") as f:
                        f.write("")
                self.assertEqual(CT.detect_project_commands(d), expected)

    def test_skips_vendor_and_hidden_dirs_during_detection(self):
        with tempfile.TemporaryDirectory() as d:
            for rel in (".venv/lib/x.py", "node_modules/pkg/package.json", ".git/hooks/a.py"):
                full = os.path.join(d, rel)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with open(full, "w", encoding="utf-8") as f:
                    f.write("")
            self.assertEqual(CT.detect_project_commands(d), [])

    def test_extra_allow_and_settings_json(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "app.py"), "w", encoding="utf-8") as f:
                f.write("pass\n")
            allowed = CT.build_allow_list(d, ["pytest", "python3", "ruff"])
            self.assertIn("python3", allowed)
            self.assertIn("pytest", allowed)
            self.assertIn("ruff", allowed)
            self.assertEqual(allowed.count("python3"), 1)
            settings = json.loads(CT.build_agy_settings(allowed))
            self.assertEqual(
                settings,
                {"permissions": {"allow": [f"command({c})" for c in allowed]}},
            )

    def test_forbidden_allow_commands_refused(self):
        for bad in ("git", "rm", "curl", "wget", "sudo", "ssh", "scp",
                    "/usr/bin/git", "RM", "sudo apt"):
            with self.subTest(cmd=bad):
                cmds, err = CT.validate_extra_allow([bad])
                self.assertEqual(cmds, [])
                self.assertIsNotNone(err)
                self.assertIn("forbidden", err)


class PrivacyRulesTest(unittest.TestCase):
    def test_private_paths_file_and_overrides(self):
        with tempfile.TemporaryDirectory() as d:
            priv_root = os.path.join(d, "work", "secret")
            proj_inside = os.path.join(priv_root, "app")
            proj_sibling = os.path.join(d, "work", "secret2")
            os.makedirs(proj_inside)
            os.makedirs(proj_sibling)
            cfg = os.path.join(d, "private_paths")
            with open(cfg, "w", encoding="utf-8") as f:
                f.write(f"# comment\n\n{priv_root}\n")

            self.assertTrue(CT.is_private_project(proj_inside, paths_file=cfg))
            self.assertFalse(CT.is_private_project(proj_sibling, paths_file=cfg))
            self.assertFalse(
                CT.is_private_project(proj_inside, force_public=True, paths_file=cfg)
            )
            self.assertTrue(
                CT.is_private_project(proj_sibling, force_private=True, paths_file=cfg)
            )
            self.assertFalse(
                CT.is_private_project(proj_inside, paths_file=os.path.join(d, "missing"))
            )

    def test_private_opencode_refuses_contributor_and_free_models(self):
        with tempfile.TemporaryDirectory() as d:
            for bad_model in (
                "openrouter/qwen/qwen3:free",
                "openrouter/meta/model-contributor-v1",
                "provider/Model:FREE",
            ):
                err = CT.check_privacy(d, "opencode", bad_model, force_private=True)
                self.assertIsNotNone(err)
                self.assertIn("train", err.lower())

            # Allowed cases: paid opencode model, agy backend, or --public override
            self.assertIsNone(
                CT.check_privacy(
                    d, "opencode", "openrouter/meta/muse-spark-1.3", force_private=True
                )
            )
            self.assertIsNone(
                CT.check_privacy(d, "agy", "gemini-4-neon-high", force_private=True)
            )
            self.assertIsNone(
                CT.check_privacy(
                    d, "opencode", "openrouter/qwen/qwen3:free", force_public=True
                )
            )


class EndToEndMockedRunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.proj = os.path.join(self.tmp.name, "myproj")
        os.makedirs(self.proj)
        with open(os.path.join(self.proj, "main.py"), "w", encoding="utf-8") as f:
            f.write("print('hi')\n")
        self.spec = os.path.join(self.tmp.name, "spec-a2.md")
        with open(self.spec, "w", encoding="utf-8") as f:
            f.write("# Spec\nDo something.\n")

    def _run_cli(self, argv, *, fake_run=None, fake_popen=None, killpg=None):
        out, err = io.StringIO(), io.StringIO()
        patches = []
        if fake_run is not None:
            patches.append(mock.patch.object(CT.subprocess, "run", side_effect=fake_run))
        if fake_popen is not None:
            patches.append(mock.patch.object(CT.subprocess, "Popen", side_effect=fake_popen))
        if killpg is not None:
            patches.append(mock.patch.object(CT.os, "killpg", side_effect=killpg))

        for p in patches:
            p.start()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                rc = CT.main(argv)
        finally:
            for p in reversed(patches):
                p.stop()
        return rc, out.getvalue(), err.getvalue()

    def test_refuses_forbidden_allow_via_cli(self):
        popen = mock.MagicMock()
        rc, _, err = self._run_cli(
            ["--dir", self.proj, "--spec", self.spec, "--allow", "pytest", "git"],
            fake_popen=popen,
        )
        self.assertEqual(rc, CT.EXIT_REFUSED)
        self.assertIn("git", err)
        popen.assert_not_called()

    def test_refuses_non_git_project_unless_allow_no_git(self):
        popen = _FakePopen(output="done\n")

        def fake_run(cmd, **kw):
            if cmd[0] == "git" and "rev-parse" in cmd:
                return _cp(cmd, stdout="", stderr="not a git repo", returncode=128)
            if cmd[:2] == ["agy", "usage"]:
                return _cp(cmd, stdout="Gemini Models\tWeekly\t99%\t2026-12-21Z\n")
            raise AssertionError(f"unexpected subprocess.run: {cmd}")

        rc, _, err = self._run_cli(
            ["--dir", self.proj, "--spec", self.spec],
            fake_run=fake_run,
            fake_popen=popen,
        )
        self.assertEqual(rc, CT.EXIT_REFUSED)
        self.assertIn("git work tree", err)
        self.assertIsNone(popen.captured_cmd)

        # With --allow-no-git, it proceeds.
        rc2, out2, _ = self._run_cli(
            ["--dir", self.proj, "--spec", self.spec, "--allow-no-git"],
            fake_run=fake_run,
            fake_popen=popen,
        )
        self.assertEqual(rc2, CT.EXIT_OK)
        self.assertIsNotNone(popen.captured_cmd)
        self.assertIn("skipped: not a git work tree", out2)

    def test_refuses_private_path_with_free_opencode_model(self):
        cfg_dir = os.path.join(_env.HOME, ".config", "ai-workers")
        os.makedirs(cfg_dir, exist_ok=True)
        priv_file = os.path.join(cfg_dir, "private_paths")
        self.addCleanup(lambda: os.path.exists(priv_file) and os.remove(priv_file))
        with open(priv_file, "w", encoding="utf-8") as f:
            f.write(self.tmp.name + "\n")

        popen = mock.MagicMock()
        rc, _, err = self._run_cli(
            [
                "--dir", self.proj, "--spec", self.spec,
                "--backend", "opencode", "--model", "openrouter/foo/bar:free",
            ],
            fake_popen=popen,
        )
        self.assertEqual(rc, CT.EXIT_REFUSED)
        self.assertIn("train", err.lower())
        popen.assert_not_called()

        # --public overrides private_paths
        def fake_run(cmd, **kw):
            if cmd[0] == "git" and "rev-parse" in cmd:
                return _cp(cmd, stdout="true\n")
            if cmd[0] == "git" and "status" in cmd:
                return _cp(cmd, stdout="")
            if cmd[0] == "git" and "diff" in cmd:
                return _cp(cmd, stdout="")
            raise AssertionError(f"unexpected subprocess.run: {cmd}")

        fp = _FakePopen(output="all done\n")
        rc2, out2, _ = self._run_cli(
            [
                "--dir", self.proj, "--spec", self.spec,
                "--backend", "opencode", "--model", "openrouter/foo/bar:free",
                "--public",
            ],
            fake_run=fake_run,
            fake_popen=fp,
        )
        self.assertEqual(rc2, CT.EXIT_OK)
        self.assertEqual(
            fp.captured_cmd[:4],
            ["opencode", "run", "-m", "openrouter/foo/bar:free"],
        )
        self.assertNotIn("agy usage", out2)

    def test_agy_success_dirty_warning_add_dir_untracked_and_log(self):
        status_calls = [0]

        def fake_run(cmd, **kw):
            if cmd[0] == "git" and "rev-parse" in cmd:
                return _cp(cmd, stdout="true\n")
            if cmd[0] == "git" and "status" in cmd:
                status_calls[0] += 1
                if status_calls[0] == 1:
                    return _cp(cmd, stdout=" M main.py\n?? pre_existing.txt\n")
                return _cp(
                    cmd,
                    stdout=" M main.py\n?? pre_existing.txt\n?? new_file.py\n",
                )
            if cmd[0] == "git" and "diff" in cmd:
                return _cp(cmd, stdout=" main.py | 4 ++++\n 1 file changed, 4 insertions(+)\n")
            if cmd[:2] == ["agy", "usage"]:
                return _cp(
                    cmd,
                    stdout="\x1b[32mGemini Models\tWeekly\t98%\t2026-12-21Z\x1b[0m\n",
                )
            raise AssertionError(f"unexpected subprocess.run: {cmd}")

        # 20 lines of output so we can verify only last 15 are printed, full 20 logged.
        agent_out = "\n".join(f"line-{i}" for i in range(1, 21)) + "\n"
        fp = _FakePopen(output=agent_out, returncode=0)

        rc, out, err = self._run_cli(
            ["--dir", self.proj, "--spec", self.spec, "--allow", "pytest"],
            fake_run=fake_run,
            fake_popen=fp,
        )
        self.assertEqual(rc, CT.EXIT_OK)

        # Dirty working tree warning printed to stderr
        self.assertIn("dirty", err.lower())
        self.assertIn("pre_existing.txt", err)

        # Verify agy argv, settings, cwd, start_new_session, --add-dir
        cmd = fp.captured_cmd
        self.assertEqual(cmd[0], "agy")
        self.assertIn("--mode", cmd)
        self.assertEqual(cmd[cmd.index("--mode") + 1], "accept-edits")
        self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-4-neon-high")
        self.assertEqual(cmd[cmd.index("--add-dir") + 1], os.path.dirname(self.spec))
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        allow = settings["permissions"]["allow"]
        self.assertIn("command(python3)", allow)
        self.assertIn("command(pytest)", allow)
        self.assertIn("command(cat)", allow)
        self.assertEqual(fp.captured_kw["cwd"], self.proj)
        self.assertTrue(fp.captured_kw["start_new_session"])

        # Prompt format check
        prompt = cmd[cmd.index("-p") + 1]
        self.assertEqual(prompt, CT.build_prompt(self.spec, self.proj))
        self.assertIn(f"Implement the spec in {self.spec}.", prompt)
        self.assertIn(f"Work only inside {self.proj}. Do not commit or push.", prompt)
        self.assertIn("run each command on its own", prompt)

        # Report checks: last 15 lines, diff stat, new untracked only, agy usage, log path
        self.assertIn("backend: agy", out)
        self.assertIn("model: gemini-4-neon-high", out)
        self.assertIn("status: ok (exit 0)", out)
        self.assertNotIn("line-5\n", out)
        self.assertIn("line-6", out)
        self.assertIn("line-20", out)
        self.assertIn("1 file changed", out)
        self.assertIn("new_file.py", out)
        self.assertNotIn("pre_existing.txt", out)
        self.assertIn("Gemini Models\tWeekly\t98%\t2026-12-21Z", out)

        # Verify full output was written to log file
        log_line = [l for l in out.splitlines() if l.startswith("log: ")][0]
        log_path = log_line.split("log: ", 1)[1].strip()
        self.assertTrue(os.path.isfile(log_path))
        with open(log_path, encoding="utf-8") as f:
            self.assertEqual(f.read(), agent_out)

    def test_agy_omits_add_dir_when_spec_inside_project(self):
        in_spec = os.path.join(self.proj, "SPEC.md")
        with open(in_spec, "w", encoding="utf-8") as f:
            f.write("# In-repo spec\n")

        def fake_run(cmd, **kw):
            if cmd[0] == "git" and "rev-parse" in cmd:
                return _cp(cmd, stdout="true\n")
            if cmd[0] == "git":
                return _cp(cmd, stdout="")
            if cmd[:2] == ["agy", "usage"]:
                return _cp(cmd, stdout="ok\n")
            raise AssertionError(f"unexpected subprocess.run: {cmd}")

        fp = _FakePopen(output="ok\n")
        rc, _, _ = self._run_cli(
            ["--dir", self.proj, "--spec", in_spec],
            fake_run=fake_run,
            fake_popen=fp,
        )
        self.assertEqual(rc, CT.EXIT_OK)
        self.assertNotIn("--add-dir", fp.captured_cmd)

    def test_jetski_permission_denied_exits_3_even_if_agent_rc_0(self):
        def fake_run(cmd, **kw):
            if cmd[0] == "git" and "rev-parse" in cmd:
                return _cp(cmd, stdout="true\n")
            if cmd[0] == "git":
                return _cp(cmd, stdout="")
            if cmd[:2] == ["agy", "usage"]:
                return _cp(cmd, stdout="Gemini Models\tWeekly\t98%\t2026Z\n")
            raise AssertionError(f"unexpected subprocess.run: {cmd}")

        jetski_msg = (
            'jetski: no output produced — a tool required the "command" '
            'permission for "pytest"\n'
        )
        fp = _FakePopen(output=jetski_msg, returncode=0)

        rc, out, _ = self._run_cli(
            ["--dir", self.proj, "--spec", self.spec],
            fake_run=fake_run,
            fake_popen=fp,
        )
        self.assertEqual(rc, CT.EXIT_AGENT_ERROR)
        self.assertIn("permission denied: needs --allow", out)

    def test_timeout_kills_process_group_and_exits_4(self):
        def fake_run(cmd, **kw):
            if cmd[0] == "git" and "rev-parse" in cmd:
                return _cp(cmd, stdout="true\n")
            if cmd[0] == "git":
                return _cp(cmd, stdout="")
            if cmd[:2] == ["agy", "usage"]:
                return _cp(cmd, stdout="Gemini Models\tWeekly\t97%\t2026Z\n")
            raise AssertionError(f"unexpected subprocess.run: {cmd}")

        # First wait (main timeout) times out; second wait (after SIGTERM) times out -> SIGKILL; third succeeds.
        fp = _FakePopen(pid=55555, output="working...\n", timeout_count=2)
        signals = []

        def fake_killpg(pgid, sig):
            signals.append((pgid, sig))

        rc, out, _ = self._run_cli(
            ["--dir", self.proj, "--spec", self.spec, "--timeout", "10"],
            fake_run=fake_run,
            fake_popen=fp,
            killpg=fake_killpg,
        )
        self.assertEqual(rc, CT.EXIT_TIMEOUT)
        self.assertEqual(signals, [(55555, signal.SIGTERM), (55555, signal.SIGKILL)])
        self.assertIn("timeout", out.lower())
        self.assertEqual(fp.wait_calls[0], 10.0)

    def test_agent_nonzero_exit_returns_3(self):
        def fake_run(cmd, **kw):
            if cmd[0] == "git" and "rev-parse" in cmd:
                return _cp(cmd, stdout="true\n")
            if cmd[0] == "git":
                return _cp(cmd, stdout="")
            raise AssertionError(f"unexpected subprocess.run: {cmd}")

        fp = _FakePopen(output="boom\n", returncode=1)
        rc, out, _ = self._run_cli(
            ["--dir", self.proj, "--spec", self.spec, "--backend", "opencode"],
            fake_run=fake_run,
            fake_popen=fp,
        )
        self.assertEqual(rc, CT.EXIT_AGENT_ERROR)
        self.assertEqual(
            fp.captured_cmd[:4],
            ["opencode", "run", "-m", "openrouter/meta/muse-spark-1.3"],
        )
        self.assertIn("agent failed", out)

    def test_private_paths_tilde_expansion_and_contributor_refusal(self):
        priv_proj = os.path.join(_env.HOME, "clients", "acme")
        os.makedirs(priv_proj, exist_ok=True)
        cfg_dir = os.path.join(_env.HOME, ".config", "ai-workers")
        os.makedirs(cfg_dir, exist_ok=True)
        priv_file = os.path.join(cfg_dir, "private_paths")
        self.addCleanup(lambda: os.path.exists(priv_file) and os.remove(priv_file))
        with open(priv_file, "w", encoding="utf-8") as f:
            f.write("~/clients\n")

        popen = mock.MagicMock()
        rc, _, err = self._run_cli(
            [
                "--dir", priv_proj, "--spec", self.spec,
                "--backend", "opencode", "--model", "openrouter/org/contributor-1",
            ],
            fake_popen=popen,
        )
        self.assertEqual(rc, CT.EXIT_REFUSED)
        self.assertIn("contributor", err)
        popen.assert_not_called()

    def test_script_is_executable_with_shebang(self):
        script = os.path.join(_env.ROOT, "code_task.py")
        self.assertTrue(os.access(script, os.X_OK))
        with open(script, encoding="utf-8") as f:
            self.assertEqual(f.readline().strip(), "#!/usr/bin/env python3")

    def test_summary_json_written_for_ok_path(self):
        status_calls = [0]

        def fake_run(cmd, **kw):
            if cmd[0] == "git" and "rev-parse" in cmd:
                return _cp(cmd, stdout="true\n")
            if cmd[0] == "git" and "status" in cmd:
                status_calls[0] += 1
                return _cp(cmd, stdout="" if status_calls[0] == 1 else "?? added.py\n")
            if cmd[0] == "git" and "diff" in cmd:
                return _cp(cmd, stdout=" main.py | 2 ++\n 1 file changed, 2 insertions(+)\n")
            if cmd[:2] == ["agy", "usage"]:
                return _cp(cmd, stdout="Gemini Models\tWeekly\t98%\t2026-12-21Z\n")
            raise AssertionError(f"unexpected subprocess.run: {cmd}")

        with tempfile.TemporaryDirectory() as log_dir, \
                mock.patch.object(CT, "state_log_dir", return_value=log_dir):
            rc, out, _ = self._run_cli(
                ["--dir", self.proj, "--spec", self.spec],
                fake_run=fake_run,
                fake_popen=_FakePopen(output="done\n", returncode=0),
            )
            self.assertEqual(rc, CT.EXIT_OK)
            log_path = [l for l in out.splitlines() if l.startswith("log: ")][0].split("log: ", 1)[1].strip()
            json_path = CT.summary_path_for(log_path)
            self.assertTrue(os.path.isfile(json_path))
            with open(json_path, encoding="utf-8") as f:
                summary = json.load(f)

        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["exit_code"], CT.EXIT_OK)
        self.assertEqual(summary["project"], "myproj")
        self.assertEqual(summary["project_dir"], self.proj)
        self.assertEqual(summary["backend"], "agy")
        self.assertEqual(summary["model"], "gemini-4-neon-high")
        self.assertIsInstance(summary["duration_s"], (int, float))
        self.assertIn("1 file changed", summary["diff_stat"])
        self.assertEqual(summary["new_files"], ["added.py"])
        self.assertEqual(summary["log_path"], log_path)
        self.assertRegex(summary["ts"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

    def test_summary_json_written_for_refused_path(self):
        with tempfile.TemporaryDirectory() as log_dir, \
                mock.patch.object(CT, "state_log_dir", return_value=log_dir):
            rc, _, err = self._run_cli(
                ["--dir", self.proj, "--spec", self.spec, "--allow", "git"],
                fake_popen=mock.MagicMock(),
            )
            self.assertEqual(rc, CT.EXIT_REFUSED)
            self.assertIn("git", err)
            files = sorted(os.listdir(log_dir))
            json_files = [f for f in files if f.endswith(".json")]
            log_files = [f for f in files if f.endswith(".log")]
            self.assertEqual(len(json_files), 1)
            self.assertEqual(len(log_files), 1)
            with open(os.path.join(log_dir, json_files[0]), encoding="utf-8") as f:
                summary = json.load(f)

        self.assertEqual(summary["status"], "refused")
        self.assertEqual(summary["exit_code"], CT.EXIT_REFUSED)
        self.assertEqual(summary["project"], "myproj")
        self.assertEqual(summary["project_dir"], self.proj)
        self.assertEqual(summary["backend"], "agy")
        self.assertEqual(summary["diff_stat"], "")
        self.assertEqual(summary["new_files"], [])
        self.assertEqual(summary["log_path"], os.path.join(log_dir, log_files[0]))
        self.assertRegex(summary["ts"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

    def test_summary_json_written_for_timeout_permission_and_agent_error_paths(self):
        def fake_run(cmd, **kw):
            if cmd[0] == "git" and "rev-parse" in cmd:
                return _cp(cmd, stdout="true\n")
            if cmd[0] == "git":
                return _cp(cmd, stdout="")
            if cmd[:2] == ["agy", "usage"]:
                return _cp(cmd, stdout="Gemini Models\tWeekly\t97%\t2026Z\n")
            raise AssertionError(f"unexpected subprocess.run: {cmd}")

        cases = [
            ("timeout", CT.EXIT_TIMEOUT, [], _FakePopen(pid=61111, output="slow\n", timeout_count=2)),
            ("permission", CT.EXIT_AGENT_ERROR, [], _FakePopen(
                output='jetski: no output produced — required the "command" permission\n', returncode=0
            )),
            ("agent_error", CT.EXIT_AGENT_ERROR, ["--backend", "opencode"], _FakePopen(output="boom\n", returncode=1)),
        ]
        for expected_status, expected_rc, extra_args, popen in cases:
            with self.subTest(status=expected_status), \
                    tempfile.TemporaryDirectory() as log_dir, \
                    mock.patch.object(CT, "state_log_dir", return_value=log_dir):
                rc, out, _ = self._run_cli(
                    ["--dir", self.proj, "--spec", self.spec, "--timeout", "5", *extra_args],
                    fake_run=fake_run,
                    fake_popen=popen,
                    killpg=lambda pgid, sig: None,
                )
                self.assertEqual(rc, expected_rc)
                log_path = [l for l in out.splitlines() if l.startswith("log: ")][0].split("log: ", 1)[1].strip()
                json_path = CT.summary_path_for(log_path)
                self.assertTrue(os.path.isfile(json_path))
                with open(json_path, encoding="utf-8") as f:
                    summary = json.load(f)
                self.assertEqual(summary["status"], expected_status)
                self.assertEqual(summary["exit_code"], expected_rc)
                self.assertEqual(summary["log_path"], log_path)


if __name__ == "__main__":
    unittest.main()
