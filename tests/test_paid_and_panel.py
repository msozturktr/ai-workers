"""Offline tests for paid OpenRouter budget, cost tracking, parallel panel, and dashboard usage."""
import _env  # noqa: F401  (must come first)
import http.client
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest import mock

import activity as A
import cache as C
import dashboard
import providers as P
import server
import usage as U


def _ok(text="ok", pt=100, ct=50, cost=None, finish="stop"):
    u = {"prompt_tokens": pt, "completion_tokens": ct}
    if cost is not None:
        u["cost"] = cost
    return ({"choices": [{"message": {"content": text}, "finish_reason": finish}], "usage": u}, {})


def _http(code, body="", headers=None):
    return urllib.error.HTTPError("http://x", code, "err", headers or {}, io.BytesIO(body.encode()))


class _FakeURLResp:
    def __init__(self, obj):
        self._data = json.dumps(obj).encode("utf-8")

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class PaidCostAndBudgetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ai-workers-paid-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ledger = os.path.join(self.tmp, "ledger.jsonl")
        self.cfg_file = os.path.join(self.tmp, "config.json")
        self.prices_file = os.path.join(self.tmp, "openrouter_prices.json")
        self.rl_file = os.path.join(self.tmp, "ratelimit.json")
        self.state_file = os.path.join(self.tmp, "state.json")
        for attr, val in (
            ("CONFIG_DIR", self.tmp),
            ("LEDGER", self.ledger),
            ("CONFIG_FILE", self.cfg_file),
            ("OPENROUTER_PRICES_FILE", self.prices_file),
            ("RATELIMIT_SNAPSHOT", self.rl_file),
            ("STATE_FILE", self.state_file),
        ):
            p = mock.patch.object(P, attr, val)
            p.start()
            self.addCleanup(p.stop)
        P._state_loaded = True
        P._cooldown.clear()
        P._cpt.clear()
        P._buckets.clear()
        P._itpm.clear()
        P._prices_mem = None
        shutil.rmtree(C.CACHE_DIR, ignore_errors=True)
        self.addCleanup(P._cooldown.clear)
        self.addCleanup(lambda: setattr(P, "_prices_mem", None))

    def test_openrouter_payload_includes_usage_and_reads_real_cost(self):
        seen_payloads = []

        def fake_post(url, key, payload, timeout=180):
            seen_payloads.append(dict(payload))
            return _ok("reviewed", pt=1000, ct=200, cost=0.00125)

        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k-or"}), \
                mock.patch.object(P, "_post", side_effect=fake_post):
            with A.span("call", tool="delegate") as call:
                with A.span("job", label="j1"):
                    res = P.chat("openrouter", "review this", model="deepseek/deepseek-v4.1-flash", role="reviewer")

        self.assertTrue(res["ok"])
        self.assertEqual(seen_payloads[0].get("usage"), {"include": True})
        self.assertAlmostEqual(res["cost_usd"], 0.00125, places=8)

        with open(self.ledger, encoding="utf-8") as f:
            row = json.loads(f.readline())
        self.assertAlmostEqual(row["cost_usd"], 0.00125, places=8)

        reader = A.Reader()
        reader.refresh()
        detail = reader.detail(call.id)
        att = detail["children"][0]["children"][0]
        self.assertAlmostEqual(att["cost_usd"], 0.00125, places=8)

    def test_estimate_cost_from_cached_prices_when_usage_cost_absent(self):
        with open(self.prices_file, "w", encoding="utf-8") as f:
            json.dump({
                "ts": time.time(),
                "prices": {
                    "deepseek/deepseek-v4.1-flash": {"prompt": 0.000001, "completion": 0.000002},
                },
            }, f)

        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k-or"}), \
                mock.patch.object(P, "_post", return_value=_ok("hi", pt=1000, ct=500, cost=None)), \
                mock.patch.object(P.urllib.request, "urlopen") as mopen:
            res = P.chat("openrouter", "hello", model="deepseek/deepseek-v4.1-flash", role="reviewer")

        mopen.assert_not_called()  # used disk cache, no network call
        self.assertTrue(res["ok"])
        # 1000 * 1e-6 + 500 * 2e-6 = 0.001 + 0.001 = 0.002
        self.assertAlmostEqual(res["cost_usd"], 0.002, places=8)

    def test_fetches_and_caches_prices_when_cache_missing_or_stale(self):
        models_resp = {
            "data": [
                {"id": "meta/muse-spark-1.3", "pricing": {"prompt": "0.000003", "completion": "0.000006"}},
            ]
        }
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k-or"}), \
                mock.patch.object(P, "_post", return_value=_ok("hi", pt=100, ct=50, cost=None)), \
                mock.patch.object(P.urllib.request, "urlopen", return_value=_FakeURLResp(models_resp)) as mopen:
            res = P.chat("openrouter", "hello", model="meta/muse-spark-1.3")

        self.assertEqual(mopen.call_count, 1)
        # 100 * 3e-6 + 50 * 6e-6 = 0.0006
        self.assertAlmostEqual(res["cost_usd"], 0.0006, places=8)
        self.assertTrue(os.path.exists(self.prices_file))

    def test_free_model_always_costs_zero(self):
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k-or"}), \
                mock.patch.object(P, "_post", return_value=_ok("hi", pt=500, ct=200, cost=0.5)), \
                mock.patch.object(P.urllib.request, "urlopen") as mopen:
            res = P.chat("openrouter", "hello", model="nvidia/nemotron-3.5-super-vl:free")

        mopen.assert_not_called()
        self.assertTrue(res["ok"])
        self.assertEqual(res["cost_usd"], 0.0)
        with open(self.ledger, encoding="utf-8") as f:
            row = json.loads(f.readline())
        self.assertEqual(row["cost_usd"], 0.0)

    def test_budget_skips_paid_model_but_never_blocks_free(self):
        with open(self.cfg_file, "w", encoding="utf-8") as f:
            json.dump({"paid_daily_usd": 0.5, "paid_monthly_usd": 10.0}, f)
        now = int(time.time())
        with open(self.ledger, "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "ts": now, "provider": "openrouter", "model": "deepseek/deepseek-v4.1-flash",
                "role": "reviewer", "ok": True, "in": 100, "out": 50, "cost_usd": 0.55,
            }) + "\n")

        sp = P.paid_spend()
        self.assertAlmostEqual(sp["today_usd"], 0.55, places=6)
        self.assertAlmostEqual(sp["month_usd"], 0.55, places=6)
        self.assertEqual(sp["cap_today_usd"], 0.5)
        self.assertEqual(sp["cap_month_usd"], 10.0)
        self.assertEqual(sp["calls_today"], 1)
        self.assertAlmostEqual(sp["by_model_today"]["deepseek/deepseek-v4.1-flash"], 0.55, places=6)

        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k-or"}), \
                mock.patch.object(P, "_post", return_value=_ok("free answer")) as mpost:
            # Paid model skipped without network call
            r_paid = P.chat("openrouter", "hi", model="deepseek/deepseek-v4.1-flash")
            self.assertFalse(r_paid["ok"])
            self.assertTrue(r_paid["skipped"])
            self.assertIn("paid budget exhausted", r_paid["error"])
            self.assertIn("today", r_paid["error"])
            mpost.assert_not_called()

            # Free model is NOT blocked
            r_free = P.chat("openrouter", "hi", model="nvidia/nemotron-3.5-super-vl:free")
            self.assertTrue(r_free["ok"])
            self.assertEqual(mpost.call_count, 1)

            # Reviewer routes around exhausted paid primary straight to free fallback
            rev_spec = P.load_roles()["reviewer"]
            r_rev = P.run(rev_spec, "check this", role="reviewer", no_cache=True)
            self.assertTrue(r_rev["ok"])
            self.assertEqual(r_rev["provider"], "openrouter")
            self.assertEqual(r_rev["model"], "nvidia/nemotron-3.5-super-vl:free")
            self.assertIn("paid budget exhausted", r_rev["route"][0]["error"])

    def test_monthly_budget_cap_skips_paid_model(self):
        with open(self.cfg_file, "w", encoding="utf-8") as f:
            json.dump({"paid_daily_usd": 5.0, "paid_monthly_usd": 2.0}, f)
        lt = time.localtime()
        month0 = int(time.mktime((lt.tm_year, lt.tm_mon, 1, 0, 0, 10, 0, 0, -1)))
        with open(self.ledger, "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "ts": month0, "provider": "openrouter", "model": "meta/muse-spark-1.3",
                "role": "consultant", "ok": True, "in": 100, "out": 50, "cost_usd": 2.1,
            }) + "\n")

        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k-or"}), \
                mock.patch.object(P, "_post") as mpost:
            r = P.chat("openrouter", "hi", model="meta/muse-spark-1.3")
        self.assertFalse(r["ok"])
        self.assertTrue(r["skipped"])
        self.assertIn("paid budget exhausted", r["error"])
        mpost.assert_not_called()


class RoleConfigTest(unittest.TestCase):
    def test_reviewer_summarizer_researcher_and_consultant_config(self):
        rev = P.DEFAULT_ROLES["reviewer"]
        self.assertEqual(rev["provider"], "openrouter")
        self.assertEqual(rev["model"], "deepseek/deepseek-v4.1-flash")
        self.assertEqual(rev["fallback_models"]["openrouter"], "nvidia/nemotron-3.5-super-vl:free")
        self.assertGreaterEqual(rev["max_tokens"], 8192)

        for name, exp_prov in (("summarizer", "groq"), ("researcher", "gemini")):
            spec = P.DEFAULT_ROLES[name]
            self.assertEqual(spec["provider"], exp_prov)
            self.assertEqual(spec["fallback_models"]["openrouter"], "deepseek/deepseek-v4.1-flash")

        cons = P.DEFAULT_ROLES["consultant"]
        panel = cons["panel"]
        self.assertEqual(len(panel), 2)
        self.assertEqual(panel[0], {"provider": "antigravity", "model": "gemini-4-neon-high", "label": "Gemini 4 Neon"})
        self.assertEqual(panel[1], {"provider": "openrouter", "model": "meta/muse-spark-1.3", "label": "Muse Spark 1.3"})
        self.assertNotIn("contributor", panel[1]["model"])
        self.assertEqual(cons["fallback_order"], ["gemini", "openrouter"])

    def test_summarizer_big_input_falls_back_to_paid_openrouter_when_gemini_fails(self):
        P._state_loaded = True
        P._cooldown.clear()
        P._buckets.clear()
        shutil.rmtree(C.CACHE_DIR, ignore_errors=True)
        calls = []

        def fake_post(url, key, payload, timeout=180):
            calls.append((url, payload["model"]))
            if "generativelanguage" in url:
                raise _http(402, "payment required")
            return _ok("big summary", pt=10000, ct=200, cost=0.003)

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(P, "LEDGER", os.path.join(d, "ledger.jsonl")), \
                mock.patch.object(P, "CONFIG_FILE", os.path.join(d, "config.json")), \
                mock.patch.dict(os.environ, {"GROQ_API_KEY": "k1", "GEMINI_API_KEY": "k2", "OPENROUTER_API_KEY": "k3"}), \
                mock.patch.object(P, "_post", side_effect=fake_post):
            res = P.run(P.load_roles()["summarizer"], "x" * 40_000, role="summarizer", no_cache=True)

        self.assertTrue(res["ok"])
        self.assertEqual(res["provider"], "openrouter")
        self.assertEqual(res["model"], "deepseek/deepseek-v4.1-flash")


class ParallelPanelTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("AI_WORKERS_NO_CLI", None)
        self.addCleanup(os.environ.__setitem__, "AI_WORKERS_NO_CLI", "1")
        self.tmp = tempfile.mkdtemp(prefix="ai-workers-panel-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for attr, fname in (
            ("CONFIG_DIR", None),
            ("LEDGER", "ledger.jsonl"),
            ("CONFIG_FILE", "config.json"),
            ("RATELIMIT_SNAPSHOT", "rl.json"),
            ("STATE_FILE", "state.json"),
        ):
            val = self.tmp if fname is None else os.path.join(self.tmp, fname)
            p = mock.patch.object(P, attr, val)
            p.start()
            self.addCleanup(p.stop)
        P._state_loaded = True
        P._cooldown.clear()
        P._buckets.clear()
        shutil.rmtree(C.CACHE_DIR, ignore_errors=True)
        self.addCleanup(P._cooldown.clear)

    def test_panel_runs_concurrently_and_preserves_order_and_logs_attempts(self):
        # A 2-party barrier proves both panel members execute concurrently in parallel threads;
        # sequential execution would time out with BrokenBarrierError.
        barrier = threading.Barrier(2, timeout=3.0)

        def fake_agy(argv, **kw):
            barrier.wait()
            time.sleep(0.05)  # finish second, yet must appear first in output
            return subprocess.CompletedProcess(argv, 0, stdout="Neon analysis", stderr="")

        def fake_post(url, key, payload, timeout=180):
            barrier.wait()
            return _ok("Muse analysis", pt=100, ct=40, cost=0.004)

        spec = P.load_roles()["consultant"]
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k-or"}), \
                mock.patch.object(P.shutil, "which", return_value="/fake/agy"), \
                mock.patch.object(P.subprocess, "run", side_effect=fake_agy), \
                mock.patch.object(P, "_post", side_effect=fake_post):
            with A.span("call", tool="delegate") as call:
                with A.span("job", label="delegate", role="consultant"):
                    res = P.run(spec, "Should we shard?", role="consultant", no_cache=True)

        self.assertTrue(res["ok"])
        self.assertEqual(res["text"], "### Gemini 4 Neon\nNeon analysis\n\n### Muse Spark 1.3\nMuse analysis")
        self.assertEqual(len(res["panel"]), 2)
        self.assertEqual(res["panel"][0]["provider"], "antigravity")
        self.assertEqual(res["panel"][0]["model"], "gemini-4-neon-high")
        self.assertTrue(res["panel"][0]["ok"])
        self.assertIn("cost_usd", res["panel"][0])
        self.assertIn("seconds", res["panel"][0])
        self.assertEqual(res["panel"][1]["provider"], "openrouter")
        self.assertEqual(res["panel"][1]["model"], "meta/muse-spark-1.3")
        self.assertTrue(res["panel"][1]["ok"])
        self.assertAlmostEqual(res["panel"][1]["cost_usd"], 0.004, places=6)
        self.assertAlmostEqual(res["cost_usd"], 0.004, places=6)

        # Activity log records both panel members as separate attempt spans
        reader = A.Reader()
        reader.refresh()
        detail = reader.detail(call.id)
        atts = detail["children"][0]["children"]
        self.assertEqual(len(atts), 2)
        self.assertEqual({(a["provider"], a["model"]) for a in atts}, {
            ("antigravity", "gemini-4-neon-high"),
            ("openrouter", "meta/muse-spark-1.3"),
        })

    def test_panel_one_member_failing_still_ok(self):
        spec = P.load_roles()["consultant"]
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k-or"}), \
                mock.patch.object(P.shutil, "which", return_value=None), \
                mock.patch.object(P, "_post", return_value=_ok("Muse only", cost=0.002)):
            res = P.run(spec, "Evaluate", role="consultant", no_cache=True)

        self.assertTrue(res["ok"])
        self.assertFalse(res.get("panel_fallback"))
        self.assertIn("### Gemini 4 Neon\n(yanıt yok: cli not found (agy))", res["text"])
        self.assertIn("### Muse Spark 1.3\nMuse only", res["text"])
        self.assertLess(res["text"].index("### Gemini 4 Neon"), res["text"].index("### Muse Spark 1.3"))
        self.assertFalse(res["panel"][0]["ok"])
        self.assertTrue(res["panel"][1]["ok"])

    def test_panel_all_failing_falls_back_to_chain_and_mentions_fallback(self):
        spec = P.load_roles()["consultant"]

        def fake_post(url, key, payload, timeout=180):
            if payload["model"] == "meta/muse-spark-1.3":
                raise _http(500, "upstream down")
            if "generativelanguage" in url:
                raise _http(402, "out of credit")
            return _ok("Free OpenRouter fallback answer", cost=0.0)

        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "k-gem", "OPENROUTER_API_KEY": "k-or"}), \
                mock.patch.object(P.shutil, "which", return_value=None), \
                mock.patch.object(P, "_post", side_effect=fake_post), \
                mock.patch.object(P.time, "sleep"):
            res = P.run(spec, "Evaluate", role="consultant", no_cache=True)

        self.assertTrue(res["ok"])
        self.assertTrue(res.get("panel_fallback"))
        self.assertEqual(res["provider"], "openrouter")
        self.assertTrue(res["model"].endswith(":free"))
        self.assertIn("Panel fallback", res["text"])
        self.assertIn("Free OpenRouter fallback answer", res["text"])
        self.assertEqual(len(res["panel"]), 2)
        self.assertFalse(res["panel"][0]["ok"])
        self.assertFalse(res["panel"][1]["ok"])

    def test_generic_custom_panel_role_works_in_delegate_and_fanout(self):
        custom_roles = P.load_roles()
        custom_roles["duo"] = {
            "panel": [
                {"provider": "groq", "model": "openai/gpt-oss-120b", "label": "Alpha"},
                {"provider": "openrouter", "model": "nvidia/nemotron-3.5-super-vl:free", "label": "Beta"},
            ],
            "fallback_order": ["gemini"],
            "system": "Be brief.",
        }

        def fake_post(url, key, payload, timeout=180):
            return _ok(f"reply from {payload['model']}")

        with mock.patch.dict(os.environ, {"GROQ_API_KEY": "k1", "OPENROUTER_API_KEY": "k2"}), \
                mock.patch.object(server, "_roles", return_value=custom_roles), \
                mock.patch.object(P, "_post", side_effect=fake_post):
            out = server.t_delegate({"role": "duo", "task": "compare", "input": "x", "no_cache": True})
            fout = server.t_fanout({"role": "duo", "task": "compare", "items": ["a", "b"], "no_cache": True})

        self.assertIn("### Alpha\nreply from openai/gpt-oss-120b", out)
        self.assertIn("### Beta\nreply from nvidia/nemotron-3.5-super-vl:free", out)
        self.assertTrue(fout.startswith("# fanout: 2/2 successful"))
        self.assertIn("### Alpha", fout)
        self.assertIn("### Beta", fout)


class UsagePaidAndDashboardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = dashboard.make_server(0)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def test_usage_snapshot_paid_key_and_openrouter_credits(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = os.path.join(d, "ledger.jsonl")
            cfg = os.path.join(d, "config.json")
            with open(cfg, "w", encoding="utf-8") as f:
                json.dump({"paid_daily_usd": 1.0, "paid_monthly_usd": 15.0}, f)
            with open(ledger, "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "ts": int(time.time()), "provider": "openrouter",
                    "model": "deepseek/deepseek-v4.1-flash", "role": "reviewer",
                    "ok": True, "in": 200, "out": 100, "cost_usd": 0.12,
                }) + "\n")

            credits_payload = {"data": {"total_credits": 10.0, "total_usage": 2.35}}
            with mock.patch.object(P, "LEDGER", ledger), \
                    mock.patch.object(P, "CONFIG_FILE", cfg), \
                    mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k-or"}), \
                    mock.patch.object(P, "key_info", return_value={"ok": False, "error": "mock"}), \
                    mock.patch.object(P.urllib.request, "urlopen", return_value=_FakeURLResp(credits_payload)), \
                    mock.patch.object(U, "antigravity_usage", return_value={"ts": 1, "ok": False, "available": False, "limits": []}), \
                    mock.patch.object(U, "claude_usage", return_value={"today_sessions": 0, "by_model": {}, "totals": {}, "live": {"ok": False, "limits": []}}):
                snap = U.snapshot()

            self.assertIn("paid", snap)
            pd = snap["paid"]
            self.assertAlmostEqual(pd["today_usd"], 0.12, places=6)
            self.assertAlmostEqual(pd["month_usd"], 0.12, places=6)
            self.assertEqual(pd["cap_today_usd"], 1.0)
            self.assertEqual(pd["cap_month_usd"], 15.0)
            self.assertEqual(pd["calls_today"], 1)
            self.assertAlmostEqual(pd["balance_usd"], 7.65, places=6)
            self.assertAlmostEqual(pd["by_model_today"]["deepseek/deepseek-v4.1-flash"], 0.12, places=6)

            role_map = {r["name"]: r for r in snap["roles"]}
            self.assertEqual(len(role_map["consultant"]["panel"]), 2)

            # On credits failure, balance_usd is omitted silently
            with mock.patch.object(P, "LEDGER", ledger), \
                    mock.patch.object(P, "CONFIG_FILE", cfg), \
                    mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k-or"}), \
                    mock.patch.object(P.urllib.request, "urlopen", side_effect=OSError("offline")):
                pd2 = U.paid_usage()
            self.assertNotIn("balance_usd", pd2)
            self.assertAlmostEqual(pd2["today_usd"], 0.12, places=6)

    def test_api_usage_passthrough_paid(self):
        fake_snap = {
            "generated_at": 1765760000,
            "workers": [],
            "paid": {
                "today_usd": 0.42, "month_usd": 3.5,
                "cap_today_usd": 1.0, "cap_month_usd": 15.0,
                "by_model_today": {"deepseek/deepseek-v4.1-flash": 0.42},
                "calls_today": 3, "balance_usd": 11.5,
            },
            "antigravity": {"ts": 1, "ok": False, "available": False, "limits": []},
            "claude": {"today_sessions": 0, "by_model": {}, "totals": {}, "live": {"ok": False, "limits": []}},
            "efficiency": {"jobs": 0, "free": 0, "gemini": 0, "cache_hits": 0, "tokens_saved": 0, "think_tokens": 0, "free_pct": 0},
            "fallback_order": ["groq", "gemini", "openrouter", "antigravity"],
            "roles": [
                {"name": "consultant", "provider": "antigravity", "model": "gemini-4-neon-high",
                 "fallback_order": ["gemini", "openrouter"],
                 "panel": [
                     {"provider": "antigravity", "model": "gemini-4-neon-high", "label": "Gemini 4 Neon"},
                     {"provider": "openrouter", "model": "meta/muse-spark-1.3", "label": "Muse Spark 1.3"},
                 ]},
            ],
        }
        with mock.patch.object(U, "snapshot", return_value=fake_snap):
            status, body = self.get("/api/usage")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["paid"], fake_snap["paid"])
        self.assertEqual(data["roles"][0]["panel"][1]["model"], "meta/muse-spark-1.3")


if __name__ == "__main__":
    unittest.main()
