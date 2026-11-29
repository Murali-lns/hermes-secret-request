"""Requirement tests for Secret Request (store, tool, hooks, router).

Run from the repo root with a Python that has fastapi (the Hermes venv):
    ~/.hermes/hermes-agent/venv/bin/python -m unittest discover -s tests -v
"""

import importlib.util
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load_package():
    spec = importlib.util.spec_from_file_location("secret_request_pkg", ROOT / "__init__.py",
                                                  submodule_search_locations=[str(ROOT)])
    mod = importlib.util.module_from_spec(spec)
    sys.modules["secret_request_pkg"] = mod
    spec.loader.exec_module(mod)
    return mod


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"SECRET_REQUEST_DATA_DIR": self.tmp.name})
        self.env.start()
        self.pkg = load_package()
        self.store = self.pkg._store()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def save(self, name, value):
        rid = self.store.create_request(name, "test")
        self.store.answer(rid, value)


class StoreTests(Base):
    def test_file_and_folder_are_private(self):
        self.save("API_TOKEN", "abc123secret")
        self.assertEqual(stat.S_IMODE(os.stat(self.tmp.name).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(Path(self.tmp.name) / "store.json").st_mode), 0o600)

    def test_pending_never_contains_values(self):
        rid = self.store.create_request("API_TOKEN", "for curl")
        self.assertEqual([r["name"] for r in self.store.pending()], ["API_TOKEN"])
        self.store.answer(rid, "abc123secret")
        self.assertEqual(self.store.pending(), [])
        self.assertNotIn("abc123secret", json.dumps(self.store.names()))

    def test_bad_names_rejected(self):
        for bad in ["", "lower", "A", "1ABC", "A-B", "A" * 65, None, 5]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.store.create_request(bad, "x")

    def test_values_expire_after_24_hours(self):
        now = time.time()
        rid = self.store.create_request("API_TOKEN", "x", now=now)
        self.store.answer(rid, "abc123secret", now=now)
        self.assertTrue(self.store.has("API_TOKEN", now=now + 23 * 3600))
        self.assertFalse(self.store.has("API_TOKEN", now=now + 24 * 3600 + 1))

    def test_answer_twice_or_unknown_id_fails(self):
        rid = self.store.create_request("API_TOKEN", "x")
        self.store.answer(rid, "abc123secret")
        with self.assertRaises(ValueError):
            self.store.answer(rid, "other-value")
        with self.assertRaises(ValueError):
            self.store.answer("nope", "value123")
        with self.assertRaises(ValueError):
            self.store.answer(self.store.create_request("B_TOKEN", "x"), "")

    def test_pending_cap(self):
        for i in range(self.store.MAX_PENDING):
            self.store.create_request(f"K_{i}", "x")
        with self.assertRaises(ValueError):
            self.store.create_request("ONE_MORE", "x")

    def test_resolve_and_scrub(self):
        self.save("API_TOKEN", "abc123secret")
        text, missing = self.store.resolve("curl -H 'X: {{secret:API_TOKEN}}'")
        self.assertEqual((text, missing), ("curl -H 'X: abc123secret'", []))
        self.assertEqual(self.store.resolve("echo {{secret:NOPE_X}}")[1], ["NOPE_X"])
        self.assertEqual(self.store.scrub("got abc123secret back"), "got {{secret:API_TOKEN}} back")

    def test_short_values_not_scrubbed_globally(self):
        self.save("PIN_CODE", "1234")
        self.assertEqual(self.store.scrub("port 1234"), "port 1234")

    def test_forget(self):
        self.save("A_TOKEN", "value-a-123")
        self.save("B_TOKEN", "value-b-123")
        self.assertEqual(self.store.forget("A_TOKEN"), 1)
        self.assertEqual([r["name"] for r in self.store.names()], ["B_TOKEN"])
        self.assertEqual(self.store.forget(), 1)
        self.assertEqual(self.store.names(), [])


class ToolTests(Base):
    def answer_soon(self, value=None, decline=False):
        def run():
            for _ in range(100):
                rows = self.store.pending()
                if rows:
                    if decline:
                        self.store.decline(rows[0]["id"])
                    else:
                        self.store.answer(rows[0]["id"], value)
                    return
                time.sleep(0.05)
        t = threading.Thread(target=run)
        t.start()
        return t

    def test_returns_reference_not_value(self):
        self.store.touch_heartbeat()
        t = self.answer_soon("abc123secret")
        out = self.pkg.request_secret({"name": "API_TOKEN", "reason": "call the API"})
        t.join()
        self.assertNotIn("abc123secret", out)
        self.assertEqual(json.loads(out)["secret_ref"], "{{secret:API_TOKEN}}")

    def test_decline(self):
        self.store.touch_heartbeat()
        t = self.answer_soon(decline=True)
        out = json.loads(self.pkg.request_secret({"name": "API_TOKEN", "reason": "x"}))
        t.join()
        self.assertEqual(out["error"], "declined")

    def test_timeout_closes_request(self):
        self.store.touch_heartbeat()
        with mock.patch.object(self.pkg, "WAIT_S", 0.3):
            out = json.loads(self.pkg.request_secret({"name": "API_TOKEN", "reason": "x"}))
        self.assertEqual(out["error"], "timeout")
        self.assertEqual(self.store.pending(), [])

    def test_no_desktop_fails_fast(self):
        start = time.monotonic()
        out = json.loads(self.pkg.request_secret({"name": "API_TOKEN", "reason": "x"}))
        self.assertEqual(out["error"], "no_dialog")
        self.assertLess(time.monotonic() - start, 1)
        self.assertEqual(self.store.pending(), [])

    def test_existing_secret_reused_unless_replace(self):
        self.save("API_TOKEN", "abc123secret")
        out = json.loads(self.pkg.request_secret({"name": "API_TOKEN", "reason": "x"}))
        self.assertTrue(out["already_saved"])

    def test_invalid_name_is_error_json(self):
        out = json.loads(self.pkg.request_secret({"name": "bad name", "reason": "x"}))
        self.assertEqual(out["error"], "invalid")

    def test_list_secrets_has_no_values(self):
        self.save("API_TOKEN", "abc123secret")
        out = self.pkg.list_secrets({})
        self.assertNotIn("abc123secret", out)
        self.assertEqual(json.loads(out)["secrets"][0]["secret_ref"], "{{secret:API_TOKEN}}")


class HookTests(Base):
    def test_substitutes_in_terminal_and_execute_code(self):
        self.save("API_TOKEN", "abc123secret")
        out = self.pkg.on_pre_tool_call("terminal", {"command": "echo {{secret:API_TOKEN}}"})
        self.assertEqual(out, {"action": "modify", "args": {"command": "echo abc123secret"}})
        out = self.pkg.on_pre_tool_call("execute_code", {"code": "t='{{secret:API_TOKEN}}'"})
        self.assertEqual(out["args"]["code"], "t='abc123secret'")

    def test_other_tools_keep_placeholder(self):
        self.save("API_TOKEN", "abc123secret")
        self.assertIsNone(self.pkg.on_pre_tool_call("write_file", {"path": "a", "content": "{{secret:API_TOKEN}}"}))

    def test_unknown_reference_blocks(self):
        out = self.pkg.on_pre_tool_call("terminal", {"command": "echo {{secret:MISSING_X}}"})
        self.assertEqual(out["action"], "block")

    def test_store_path_blocked_for_any_tool(self):
        for tool, args in [("read_file", {"path": os.path.join(self.tmp.name, "store.json")}),
                           ("terminal", {"command": "cat ~/.hermes/plugin-data/secret-request/store.json"}),
                           ("search_files", {"pattern": "x", "path": self.tmp.name})]:
            with self.subTest(tool=tool):
                self.assertEqual(self.pkg.on_pre_tool_call(tool, args)["action"], "block")

    def test_plain_command_untouched(self):
        self.assertIsNone(self.pkg.on_pre_tool_call("terminal", {"command": "ls -la"}))

    def test_plugin_source_files_stay_editable(self):
        for tool, args in [("patch", {"path": "/home/u/Projects/secret-request/store.py", "old_string": "a", "new_string": "b"}),
                           ("terminal", {"command": "python3 ~/code/secret-request/store.py"}),
                           ("write_file", {"path": "README.md", "content": "values live in plugin-data/secret-request/store.json"})]:
            with self.subTest(tool=tool):
                self.assertIsNone(self.pkg.on_pre_tool_call(tool, args))

    def test_store_path_blocked_in_workdir_and_nested_paths(self):
        for tool, args in [("terminal", {"command": "cat store.json", "workdir": self.tmp.name}),
                           ("some_mcp_tool", {"options": {"file_path": os.path.join(self.tmp.name, "store.json")}}),
                           ("search_files", {"paths": [self.tmp.name]})]:
            with self.subTest(tool=tool):
                out = self.pkg.on_pre_tool_call(tool, args)
                self.assertEqual((out or {}).get("action"), "block")

    def test_output_scrubbed(self):
        self.save("API_TOKEN", "abc123secret")
        self.assertEqual(self.pkg.on_transform_terminal_output(output="x abc123secret"), "x {{secret:API_TOKEN}}")
        self.assertEqual(self.pkg.on_transform_tool_result(result='{"o":"abc123secret"}'), '{"o":"{{secret:API_TOKEN}}"}')
        self.assertIsNone(self.pkg.on_transform_tool_result(result="clean"))

    def test_hooks_fail_open(self):
        with mock.patch.object(self.pkg, "_store", side_effect=RuntimeError("boom")):
            self.assertIsNone(self.pkg.on_pre_tool_call("terminal", {"command": "echo {{secret:A_B}}"}))
            self.assertIsNone(self.pkg.on_transform_tool_result(result="x"))


class RouterTests(Base):
    def setUp(self):
        super().setUp()
        try:
            from fastapi import FastAPI
            from fastapi.testclient import TestClient
        except Exception as exc:  # pragma: no cover
            self.skipTest(f"fastapi unavailable: {exc}")
        spec = importlib.util.spec_from_file_location("sr_api", ROOT / "dashboard" / "plugin_api.py")
        api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(api)
        app = FastAPI()
        app.include_router(api.router)
        self.client = TestClient(app)
        self.api_store = api.store

    def test_round_trip_never_returns_value(self):
        rid = self.store.create_request("API_TOKEN", "x")
        pending = self.client.get("/pending").json()
        self.assertEqual(pending["requests"][0]["id"], rid)
        self.assertTrue(self.store.desktop_present())
        r = self.client.post("/answer", json={"id": rid, "value": "abc123secret"})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("abc123secret", r.text)
        after = self.client.get("/pending")
        self.assertNotIn("abc123secret", after.text)
        self.assertEqual(after.json()["saved"][0]["name"], "API_TOKEN")

    def test_errors_are_400(self):
        self.assertEqual(self.client.post("/answer", json={"id": "nope", "value": "x"}).status_code, 400)
        self.assertEqual(self.client.post("/decline", json={"id": "nope"}).status_code, 400)
        self.assertEqual(self.client.post("/forget", json={"name": "bad name"}).status_code, 400)

    def test_forget_all(self):
        self.save("API_TOKEN", "abc123secret")
        self.assertEqual(self.client.post("/forget", json={}).json()["forgotten"], 1)


class StaticTests(unittest.TestCase):
    def test_agent_half_has_no_network_or_subprocess(self):
        import re
        pattern = re.compile(r"^\s*(import|from)\s+(subprocess|socket|urllib|requests|httpx|aiohttp)\b", re.M)
        for f in ["__init__.py", "store.py", "dashboard/plugin_api.py"]:
            with self.subTest(file=f):
                self.assertIsNone(pattern.search((ROOT / f).read_text()))

    def test_no_em_dashes(self):
        for f in ROOT.rglob("*"):
            if f.is_file() and ".git" not in f.parts and f.suffix in {".py", ".js", ".md", ".yaml", ".json", ".mjs"}:
                with self.subTest(file=str(f)):
                    self.assertNotIn("\u2014", f.read_text())


if __name__ == "__main__":
    unittest.main()
