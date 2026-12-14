"""Offline tests for the antigravity CLI provider, consultant role, and agy usage reporting."""
import _env  # noqa: F401  (must come first)
import datetime, json, os, shutil, subprocess, tempfile, time, unittest
from unittest import mock

import cache as C
import providers as P
import usage as U


def _proc(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess(args=["agy"], returncode=returncode,
                                       stdout=stdout, stderr=stderr)


def _ok_http(text="http-answer", pt=20, ct=10):
    return ({"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": pt, "completion_tokens": ct}}, {})


class AntigravityProviderTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("AI_WORKERS_NO_CLI", None)
        self.addCleanup(os.environ.__setitem__, "AI_WORKERS_NO_CLI", "1")
        P._state_loaded = True
        P._cooldown.clear()
        P._cpt.clear()
        P._buckets.clear()
        P._itpm.clear()
        shutil.rmtree(C.CACHE_DIR, ignore_errors=True)
        self.addCleanup(P._cooldown.clear)
        self.addCleanup(P._cpt.clear)
        self.addCleanup(lambda: os.path.exists(P.STATE_FILE) and os.remove(P.STATE_FILE))

    def test_availability_depends_on_which_agy(self):
        self.assertIsNone(P.api_key("antigravity"))
        self.assertEqual(P.PROVIDERS["antigravity"]["default_model"], "gemini-4-neon-high")
        self.assertEqual(P.PROVIDERS["antigravity"]["light_model"], "gemini-4-hydrogen-medium")
        with mock.patch.object(P.shutil, "which", return_value="/usr/local/bin/agy"):
            self.assertTrue(P.is_available("antigravity"))
            self.assertIn("antigravity", P.available_providers())
        with mock.patch.object(P.shutil, "which", return_value=None):
            self.assertFalse(P.is_available("antigravity"))
            self.assertNotIn("antigravity", P.available_providers())

    def test_argv_construction_temp_dir_cwd_and_cleanup(self):
        seen = {}

        def fake_run(argv, **kw):
            seen["argv"] = list(argv)
            seen["cwd"] = kw["cwd"]
            seen["stdin"] = kw["stdin"]
            seen["cwd_exists"] = os.path.isdir(kw["cwd"])
            seen["cwd_contents"] = os.listdir(kw["cwd"])
            return _proc(stdout="  Clear answer.  \n")

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(P, "LEDGER", os.path.join(d, "ledger.jsonl")), \
                mock.patch.object(P, "CONFIG_DIR", d), \
                mock.patch.object(P.shutil, "which", return_value="/fake/bin/agy"), \
                mock.patch.object(P.subprocess, "run", side_effect=fake_run):
            res = P.chat("antigravity", "Explain Raft.", system="Be concise.",
                         timeout=90, role="consultant")
            with open(P.LEDGER) as f:
                rows = [json.loads(l) for l in f]

        self.assertTrue(res["ok"])
        self.assertEqual(res["provider"], "antigravity")
        self.assertEqual(res["model"], "gemini-4-neon-high")
        self.assertEqual(res["text"], "Clear answer.")
        self.assertEqual(res["finish_reason"], "stop")
        self.assertFalse(res["truncated"])
        self.assertGreater(res["tokens"]["in"], 0)
        self.assertGreater(res["tokens"]["out"], 0)
        self.assertEqual(res["tokens"]["think"], 0)

        self.assertEqual(seen["argv"], [
            "/fake/bin/agy", "-p",
            "Answer directly in your reply. Do not create or edit files and do not write a plan."
            "\n\nBe concise.\n\nExplain Raft.",
            "--model", "gemini-4-neon-high", "--print-timeout", "90s",
            "--settings", P.AGY_READONLY_SETTINGS,
        ])
        self.assertEqual(seen["stdin"], subprocess.DEVNULL)
        self.assertTrue(seen["cwd_exists"])
        self.assertEqual(seen["cwd_contents"], [])
        self.assertNotEqual(os.path.realpath(seen["cwd"]), os.path.realpath(_env.ROOT))
        # Temp dir must be deleted after the call finishes.
        self.assertFalse(os.path.exists(seen["cwd"]))

        # Ledger row recorded using standard conventions.
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["provider"], "antigravity")
        self.assertEqual(rows[0]["model"], "gemini-4-neon-high")
        self.assertEqual(rows[0]["role"], "consultant")
        self.assertTrue(rows[0]["ok"])
        self.assertEqual(rows[0]["in"], res["tokens"]["in"])
        self.assertEqual(rows[0]["out"], res["tokens"]["out"])

    def test_large_input_uses_temp_file_in_fresh_cwd(self):
        big_prompt = "A" * (P.AGY_MAX_ARGV_BYTES + 20_000)
        seen = {}

        def fake_run(argv, **kw):
            seen["argv"] = list(argv)
            seen["cwd"] = kw["cwd"]
            seen["files"] = os.listdir(kw["cwd"])
            fpath = os.path.join(kw["cwd"], "input.txt")
            with open(fpath, encoding="utf-8") as f:
                seen["file_content"] = f.read()
            return _proc(stdout="big answer")

        with mock.patch.object(P.shutil, "which", return_value="/fake/agy"), \
                mock.patch.object(P.subprocess, "run", side_effect=fake_run):
            res = P.chat("antigravity", big_prompt, system="SYS", model="gemini-4-hydrogen-medium")

        self.assertTrue(res["ok"])
        self.assertEqual(res["model"], "gemini-4-hydrogen-medium")
        p_idx = seen["argv"].index("-p") + 1
        cli_prompt = seen["argv"][p_idx]
        self.assertLess(len(cli_prompt.encode("utf-8")), 1000)
        self.assertIn("input.txt", cli_prompt)
        self.assertEqual(seen["files"], ["input.txt"])
        self.assertEqual(seen["file_content"], f"SYS\n\n{big_prompt}")
        self.assertFalse(os.path.exists(seen["cwd"]))

    def test_large_multibyte_input_checks_utf8_byte_size(self):
        # 40,000 3-byte UTF-8 chars = 120,000 bytes > 100 KB even though len(str) < 100K.
        big_utf8 = "\u2603" * 40_000
        seen = {}

        def fake_run(argv, **kw):
            seen["argv"] = list(argv)
            seen["files"] = os.listdir(kw["cwd"])
            return _proc(stdout="ok")

        with mock.patch.object(P.shutil, "which", return_value="/fake/agy"), \
                mock.patch.object(P.subprocess, "run", side_effect=fake_run):
            res = P.chat("antigravity", big_utf8)

        self.assertTrue(res["ok"])
        self.assertEqual(seen["files"], ["input.txt"])
        self.assertLess(len(seen["argv"][seen["argv"].index("-p") + 1].encode("utf-8")), 1000)

    def test_quota_and_auth_errors_trigger_cooldown(self):
        future = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=2)
        iso = future.strftime("%Y-%m-%dT%H:%M:%SZ")
        with mock.patch.object(P.shutil, "which", return_value="/fake/agy"), \
                mock.patch.object(P.subprocess, "run",
                                  return_value=_proc(stderr=f"Weekly limit reached, resets {iso}", returncode=1)):
            r1 = P.chat("antigravity", "hi")
        self.assertFalse(r1["ok"])
        self.assertIn(("antigravity", "gemini-4-neon-high"), P._cooldown)
        until, reason = P._cooldown[("antigravity", "gemini-4-neon-high")]
        self.assertEqual(reason, "quota exhausted")
        self.assertAlmostEqual(until, future.timestamp(), delta=5)

        # Subsequent call skips without invoking subprocess.
        with mock.patch.object(P.shutil, "which", return_value="/fake/agy"), \
                mock.patch.object(P.subprocess, "run") as mrun:
            r2 = P.chat("antigravity", "hi")
        self.assertTrue(r2["skipped"])
        self.assertIn("cooling down", r2["error"])
        mrun.assert_not_called()

        # Auth error on another model sets auth cooldown.
        with mock.patch.object(P.shutil, "which", return_value="/fake/agy"), \
                mock.patch.object(P.subprocess, "run",
                                  return_value=_proc(stderr="Error: not logged in, please sign in", returncode=1)):
            r3 = P.chat("antigravity", "hi", model="gemini-4-hydrogen-medium")
        self.assertFalse(r3["ok"])
        self.assertEqual(P._cooldown[("antigravity", "gemini-4-hydrogen-medium")][1], "auth error")

    def test_timeout_cleans_up_temp_dir(self):
        captured = {}

        def boom(argv, **kw):
            captured["cwd"] = kw["cwd"]
            raise subprocess.TimeoutExpired(argv, 10)

        with mock.patch.object(P.shutil, "which", return_value="/fake/agy"), \
                mock.patch.object(P.subprocess, "run", side_effect=boom):
            r = P.chat("antigravity", "hi", timeout=10)
        self.assertFalse(r["ok"])
        self.assertIn("TimeoutExpired", r["error"])
        self.assertFalse(os.path.exists(captured["cwd"]))

    def test_list_models_cli(self):
        out = "gemini-4-neon-high\tdefault\ngemini-4-hydrogen-medium\tfast\n"
        with mock.patch.object(P.shutil, "which", return_value="/fake/agy"), \
                mock.patch.object(P.subprocess, "run", return_value=_proc(stdout=out)):
            r = P.list_models("antigravity")
        self.assertTrue(r["ok"])
        self.assertEqual(r["models"], ["gemini-4-hydrogen-medium", "gemini-4-neon-high"])

        with mock.patch.object(P.shutil, "which", return_value=None):
            r2 = P.list_models("antigravity")
        self.assertFalse(r2["ok"])
        self.assertIn("cli not found", r2["error"])


class ConsultantRoleAndFallbackTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("AI_WORKERS_NO_CLI", None)
        self.addCleanup(os.environ.__setitem__, "AI_WORKERS_NO_CLI", "1")
        P._state_loaded = True
        P._cooldown.clear()
        P._cpt.clear()
        P._buckets.clear()
        P._itpm.clear()
        shutil.rmtree(C.CACHE_DIR, ignore_errors=True)
        self.addCleanup(P._cooldown.clear)
        self.addCleanup(lambda: os.path.exists(P.STATE_FILE) and os.remove(P.STATE_FILE))

    def test_consultant_role_config_and_existing_roles_preserved(self):
        c = P.DEFAULT_ROLES["consultant"]
        self.assertEqual(c["provider"], "antigravity")
        self.assertEqual(c["model"], "gemini-4-neon-high")
        self.assertTrue(c["whole_files"])
        self.assertGreaterEqual(c["max_tokens"], 8192)
        self.assertEqual(c["fallback_order"], ["gemini", "openrouter"])

        for r in ("researcher", "summarizer", "coder", "reviewer", "translator", "classifier", "extractor"):
            self.assertIn(r, P.DEFAULT_ROLES)
        self.assertEqual(P.FALLBACK_ORDER, ["groq", "gemini", "openrouter", "antigravity"])

    def test_fallback_when_agy_missing_goes_gemini_then_openrouter_not_groq(self):
        spec = P.load_roles()["consultant"]
        calls = []

        def fake_post(url, key, payload, timeout=180):
            calls.append((url, payload))
            if payload.get("model") == "meta/muse-spark-1.3":
                raise RuntimeError("panel openrouter down")
            return _ok_http("from gemini")

        with mock.patch.dict(os.environ, {
            "GROQ_API_KEY": "k-groq", "GEMINI_API_KEY": "k-gem", "OPENROUTER_API_KEY": "k-or",
        }), mock.patch.object(P.shutil, "which", return_value=None), \
                mock.patch.object(P, "_post", side_effect=fake_post), \
                mock.patch.object(P.time, "sleep"):
            res = P.run(spec, "Review architecture", role="consultant", no_cache=True)

        self.assertTrue(res["ok"])
        self.assertEqual(res["provider"], "gemini")
        self.assertTrue(res.get("panel_fallback"))
        self.assertTrue(any("generativelanguage" in u for u, _ in calls))
        self.assertFalse(any("groq" in u for u, _ in calls))
        self.assertEqual([x["provider"] for x in res["route"]], ["antigravity", "openrouter"])
        self.assertIn("cli not found", res["route"][0]["error"])

    def test_fallback_when_agy_fails_and_gemini_missing_goes_openrouter(self):
        spec = P.load_roles()["consultant"]
        calls = []

        def fake_post(url, key, payload, timeout=180):
            calls.append((url, payload))
            if payload.get("model") == "meta/muse-spark-1.3":
                raise RuntimeError("panel openrouter down")
            return _ok_http("from openrouter")

        with mock.patch.dict(os.environ, {
            "GROQ_API_KEY": "k-groq", "OPENROUTER_API_KEY": "k-or",
        }), mock.patch.object(P.shutil, "which", return_value="/fake/agy"), \
                mock.patch.object(P.subprocess, "run",
                                  return_value=_proc(stderr="429 quota exceeded", returncode=1)), \
                mock.patch.object(P, "_post", side_effect=fake_post), \
                mock.patch.object(P.time, "sleep"):
            os.environ.pop("GEMINI_API_KEY", None)
            os.environ.pop("GOOGLE_API_KEY", None)
            res = P.run(spec, "Compare designs", role="consultant", no_cache=True)

        self.assertTrue(res["ok"])
        self.assertEqual(res["provider"], "openrouter")
        self.assertTrue(res["model"].endswith(":free"))
        self.assertEqual([x["provider"] for x in res["route"]], ["antigravity", "openrouter", "gemini"])
        self.assertIn(("antigravity", "gemini-4-neon-high"), P._cooldown)


class AntigravityUsageTest(unittest.TestCase):
    SAMPLE = (
        "Gemini Models\tWeekly Limit Remaining\t99%\t2026-12-21T20:01:37Z\n"
        "Gemini Models\tFive Hour Limit Remaining\t99%\t2026-12-15T01:01:37Z\n"
        "Claude and GPT models\tWeekly Limit Remaining\t98%\t2026-12-21T20:01:37Z\n"
    )

    def test_parse_antigravity_usage(self):
        parsed = U.parse_antigravity_usage("\x1b[32m" + self.SAMPLE + "\x1b[0m")
        lims = parsed["limits"]
        self.assertEqual(len(lims), 3)
        self.assertEqual(lims[0]["group"], "Gemini Models")
        self.assertEqual(lims[0]["window"], "Weekly Limit Remaining")
        self.assertEqual(lims[0]["remaining_pct"], 99)
        self.assertEqual(lims[0]["used_pct"], 1)
        self.assertEqual(lims[0]["resets"], "2026-12-21T20:01:37Z")
        self.assertEqual(lims[1]["window"], "Five Hour Limit Remaining")
        self.assertEqual(lims[1]["resets"], "2026-12-15T01:01:37Z")
        self.assertEqual(lims[2]["group"], "Claude and GPT models")
        self.assertEqual(lims[2]["remaining_pct"], 98)

    def test_antigravity_usage_runs_in_temp_dir_and_formats_report(self):
        seen = {}

        def fake_run(argv, **kw):
            seen["argv"] = list(argv)
            seen["cwd"] = kw["cwd"]
            return _proc(stdout=self.SAMPLE)

        with mock.patch.object(U.shutil, "which", return_value="/fake/agy"), \
                mock.patch.object(U.subprocess, "run", side_effect=fake_run):
            ag = U.antigravity_usage()

        self.assertTrue(ag["ok"])
        self.assertTrue(ag["available"])
        self.assertEqual(seen["argv"], ["/fake/agy", "usage"])
        self.assertFalse(os.path.exists(seen["cwd"]))

        report = U.format_report({"workers": [], "antigravity": ag, "claude": {}})
        self.assertIn("## Antigravity (agy usage)", report)
        self.assertIn("Gemini Models | Weekly Limit Remaining: REMAINING 99%, resets 2026-12-21T20:01:37Z", report)
        self.assertIn("Gemini Models | Five Hour Limit Remaining: REMAINING 99%, resets 2026-12-15T01:01:37Z", report)
        self.assertIn("Claude and GPT models | Weekly Limit Remaining: REMAINING 98%, resets 2026-12-21T20:01:37Z", report)

    def test_antigravity_usage_does_not_crash_when_agy_missing(self):
        with mock.patch.object(U.shutil, "which", return_value=None):
            ag = U.antigravity_usage()
        self.assertFalse(ag["ok"])
        self.assertFalse(ag["available"])
        self.assertEqual(ag["limits"], [])
        report = U.format_report({"workers": [], "antigravity": ag, "claude": {}})
        self.assertIn("## Antigravity (agy usage)", report)
        self.assertIn("agy CLI not found", report)

    def test_antigravity_usage_handles_nonzero_and_timeout(self):
        with mock.patch.object(U.shutil, "which", return_value="/fake/agy"), \
                mock.patch.object(U.subprocess, "run",
                                  return_value=_proc(stderr="not logged in", returncode=1)):
            ag = U.antigravity_usage()
        self.assertFalse(ag["ok"])
        self.assertIn("not logged in", ag["error"])

        with mock.patch.object(U.shutil, "which", return_value="/fake/agy"), \
                mock.patch.object(U.subprocess, "run",
                                  side_effect=subprocess.TimeoutExpired(["agy", "usage"], 5)):
            ag2 = U.antigravity_usage(timeout=5)
        self.assertFalse(ag2["ok"])
        self.assertIn("timeout", ag2["error"])


if __name__ == "__main__":
    unittest.main()
