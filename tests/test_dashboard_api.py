"""Offline tests for dashboard /api/code_tasks and /api/usage antigravity passthrough."""
import _env  # noqa: F401  (must come first)
import http.client
import json
import os
import tempfile
import threading
import unittest
from unittest import mock

import code_task
import dashboard
import usage


class DashboardCodeTasksAndUsageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = dashboard.make_server(0)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def get(self, path, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            headers = {"Host": host} if host else {}
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, dict(resp.getheaders()), body
        finally:
            conn.close()

    def test_code_tasks_missing_and_empty_dir(self):
        with tempfile.TemporaryDirectory() as base:
            missing = os.path.join(base, "does-not-exist")
            with mock.patch.object(code_task, "state_log_dir", return_value=missing):
                status, _, body = self.get("/api/code_tasks")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), [])

            empty = os.path.join(base, "empty")
            os.makedirs(empty)
            with mock.patch.object(code_task, "state_log_dir", return_value=empty):
                status, _, body = self.get("/api/code_tasks")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), [])

    def test_code_tasks_ordering_limit_and_skips_bad_files(self):
        with tempfile.TemporaryDirectory() as d:
            entries = [
                ("a-old.json", {"ts": "2026-12-10T10:00:00Z", "project": "p1", "status": "ok"}),
                ("z-mid.json", {"ts": "2026-12-12T10:00:00Z", "project": "p2", "status": "refused"}),
                ("m-new.json", {"ts": "2026-12-15T12:30:00Z", "project": "p3", "status": "timeout"}),
            ]
            for fname, payload in entries:
                with open(os.path.join(d, fname), "w", encoding="utf-8") as f:
                    json.dump(payload, f)
            # Non-JSON log file, invalid JSON, and non-dict JSON should all be skipped
            with open(os.path.join(d, "run.log"), "w", encoding="utf-8") as f:
                f.write("raw log\n")
            with open(os.path.join(d, "broken.json"), "w", encoding="utf-8") as f:
                f.write("{not valid json")
            with open(os.path.join(d, "list.json"), "w", encoding="utf-8") as f:
                f.write("[1, 2, 3]")

            with mock.patch.object(code_task, "state_log_dir", return_value=d):
                status, _, body = self.get("/api/code_tasks")
                self.assertEqual(status, 200)
                rows = json.loads(body)
                self.assertEqual([r["project"] for r in rows], ["p3", "p2", "p1"])

                status2, _, body2 = self.get("/api/code_tasks?limit=2")
                self.assertEqual(status2, 200)
                rows2 = json.loads(body2)
                self.assertEqual([r["project"] for r in rows2], ["p3", "p2"])

                # Invalid limit falls back cleanly
                status3, _, body3 = self.get("/api/code_tasks?limit=notanumber")
                self.assertEqual(status3, 200)
                self.assertEqual(len(json.loads(body3)), 3)

    def test_usage_passthrough_of_antigravity_snapshot(self):
        fake_ag = {
            "ts": 1765760000,
            "ok": True,
            "available": True,
            "limits": [
                {
                    "group": "Gemini Models",
                    "window": "Five Hour Limit Remaining",
                    "label": "Gemini Models - Five Hour Limit Remaining",
                    "remaining_pct": 95,
                    "used_pct": 5,
                    "resets": "2026-12-15T05:00:00Z",
                },
                {
                    "group": "Gemini Models",
                    "window": "Weekly Limit Remaining",
                    "label": "Gemini Models - Weekly Limit Remaining",
                    "remaining_pct": 88,
                    "used_pct": 12,
                    "resets": "2026-12-21T20:00:00Z",
                },
                {
                    "group": "Claude and GPT models",
                    "window": "Five Hour Limit Remaining",
                    "label": "Claude and GPT models - Five Hour Limit Remaining",
                    "remaining_pct": 100,
                    "used_pct": 0,
                    "resets": "2026-12-15T05:00:00Z",
                },
                {
                    "group": "Claude and GPT models",
                    "window": "Weekly Limit Remaining",
                    "label": "Claude and GPT models - Weekly Limit Remaining",
                    "remaining_pct": 97,
                    "used_pct": 3,
                    "resets": "2026-12-21T20:00:00Z",
                },
            ],
        }
        fake_snap = {
            "generated_at": 1765760000,
            "workers": [
                {"provider": "antigravity", "ready": True, "auth": "cli", "today_requests": 2,
                 "today_failed": 0, "today_tokens_in": 100, "today_tokens_out": 50,
                 "today_tokens_think": 0, "last_minute_requests": 0,
                 "source": "agy CLI (local counter; see Antigravity section)", "quota": None},
            ],
            "antigravity": fake_ag,
            "claude": {"today_sessions": 0, "by_model": {}, "totals": {}, "live": {"ok": False, "limits": []}},
            "efficiency": {"jobs": 0, "free": 0, "gemini": 0, "cache_hits": 0, "tokens_saved": 0, "think_tokens": 0, "free_pct": 0},
            "fallback_order": ["groq", "gemini", "openrouter", "antigravity"],
            "roles": [{"name": "consultant", "provider": "antigravity", "model": "gemini-4-neon-high", "fallback_order": ["gemini", "openrouter"]}],
        }
        with mock.patch.object(usage, "snapshot", return_value=fake_snap):
            status, _, body = self.get("/api/usage")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["antigravity"], fake_ag)
        self.assertEqual(data["fallback_order"], ["groq", "gemini", "openrouter", "antigravity"])
        self.assertEqual(data["roles"][0]["name"], "consultant")

    def test_usage_snapshot_includes_antigravity_fallback_and_consultant_role(self):
        with mock.patch.object(usage, "antigravity_usage", return_value={
            "ts": 1, "ok": False, "available": False, "error": "agy CLI not found", "limits": [],
        }), mock.patch.object(usage, "claude_usage", return_value={
            "today_sessions": 0, "by_model": {}, "totals": {}, "live": {"ok": False, "limits": []},
        }):
            snap = usage.snapshot()
        self.assertEqual(snap["antigravity"]["available"], False)
        self.assertEqual(snap["fallback_order"], ["groq", "gemini", "openrouter", "antigravity"])
        role_map = {r["name"]: r for r in snap["roles"]}
        self.assertIn("consultant", role_map)
        self.assertEqual(role_map["consultant"]["provider"], "antigravity")
        self.assertEqual(role_map["consultant"]["model"], "gemini-4-neon-high")
        self.assertEqual(role_map["consultant"]["fallback_order"], ["gemini", "openrouter"])
        ag_worker = {w["provider"]: w for w in snap["workers"]}["antigravity"]
        self.assertEqual(ag_worker["auth"], "cli")


if __name__ == "__main__":
    unittest.main()
