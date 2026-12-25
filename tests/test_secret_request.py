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
import types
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


class FakeCtx:
    """The PluginContext calls the plugin makes; defaults describe a local Desktop chat."""

    def __init__(self, surface="desktop", cron=None, child=False, fork="", settings=None, source="gui"):
        self.surface, self.cron, self.child, self.fork, self.source = surface, cron, child, fork, source
        self.settings = settings or {}

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def in_delegated_child(self, include_subprocesses=False):
        return self.child

    def current_cron_execution(self):
        return self.cron

    def fork_origin(self):
        return self.fork

    def session_surface(self):
        return self.surface

    def session_source(self):
        return self.source


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        storage = types.ModuleType("plugins.plugin_storage")
        storage.plugin_data_dir = lambda plugin_id: self.tmp.name
        self.modules = mock.patch.dict(sys.modules, {"plugins": types.ModuleType("plugins"),
                                                     "plugins.plugin_storage": storage})
        self.modules.start()
        self.pkg = load_package()
        self.pkg._CTX = FakeCtx()
        self.store = self.pkg._store()

    def tearDown(self):
        self.modules.stop()
        self.tmp.cleanup()

    def save(self, name, value, session="s1"):
        rid = self.store.create_request(name, "test", session)
        self.store.answer(rid, value)

    def pre(self, tool, args, session="s1"):
        return self.pkg.on_pre_tool_call(tool, args, session_id=session)


class StoreTests(Base):
    def test_file_and_folder_are_private(self):
        self.save("API_TOKEN", "abc123secret")
        self.assertEqual(stat.S_IMODE(os.stat(self.tmp.name).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(Path(self.tmp.name) / "store.json").st_mode), 0o600)

    def test_pending_never_contains_values(self):
        rid = self.store.create_request("API_TOKEN", "for curl", "s1")
        self.assertEqual([r["name"] for r in self.store.pending()], ["API_TOKEN"])
        self.store.answer(rid, "abc123secret")
        self.assertEqual(self.store.pending(), [])
        self.assertNotIn("abc123secret", json.dumps(self.store.names()))

    def test_bad_names_rejected(self):
        for bad in ["", "lower", "A", "1ABC", "A-B", "A" * 65, None, 5]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.store.create_request(bad, "x", "s1")

    def test_values_expire_after_24_hours(self):
        now = time.time()
        rid = self.store.create_request("API_TOKEN", "x", "s1", now=now)
        self.store.answer(rid, "abc123secret", now=now)
        self.assertTrue(self.store.has("API_TOKEN", "s1", now=now + 23 * 3600))
        self.assertFalse(self.store.has("API_TOKEN", "s1", now=now + 24 * 3600 + 1))

    def test_answer_twice_or_unknown_id_fails(self):
        rid = self.store.create_request("API_TOKEN", "x", "s1")
        self.store.answer(rid, "abc123secret")
        with self.assertRaises(ValueError):
            self.store.answer(rid, "other-value")
        with self.assertRaises(ValueError):
            self.store.answer("nope", "value123")
        with self.assertRaises(ValueError):
            self.store.answer(self.store.create_request("B_TOKEN", "x", "s1"), "")

    def test_pending_cap(self):
        for i in range(self.store.MAX_PENDING):
            self.store.create_request(f"K_{i}", "x", "s1")
        with self.assertRaises(ValueError):
            self.store.create_request("ONE_MORE", "x", "s1")

    def test_resolve_and_scrub(self):
        self.save("API_TOKEN", "abc123secret")
        text, missing = self.store.resolve("curl -H 'X: {{secret:API_TOKEN}}'", "s1")
        self.assertEqual((text, missing), ("curl -H 'X: abc123secret'", []))
        self.assertEqual(self.store.resolve("echo {{secret:NOPE_X}}", "s1")[1], ["NOPE_X"])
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
        out = self.pkg.request_secret({"name": "API_TOKEN", "reason": "call the API"}, session_id="s1")
        t.join()
        self.assertNotIn("abc123secret", out)
        self.assertEqual(json.loads(out)["secret_ref"], "{{secret:API_TOKEN}}")

    def test_decline(self):
        self.store.touch_heartbeat()
        t = self.answer_soon(decline=True)
        out = json.loads(self.pkg.request_secret({"name": "API_TOKEN", "reason": "x"}, session_id="s1"))
        t.join()
        self.assertEqual(out["error"], "declined")

    def test_timeout_closes_request(self):
        self.store.touch_heartbeat()
        with mock.patch.object(self.pkg, "WAIT_S", 0.3):
            out = json.loads(self.pkg.request_secret({"name": "API_TOKEN", "reason": "x"}, session_id="s1"))
        self.assertEqual(out["error"], "timeout")
        self.assertEqual(self.store.pending(), [])

    def test_no_desktop_fails_fast(self):
        start = time.monotonic()
        out = json.loads(self.pkg.request_secret({"name": "API_TOKEN", "reason": "x"}, session_id="s1"))
        self.assertEqual(out["error"], "no_dialog")
        self.assertLess(time.monotonic() - start, 1)
        self.assertEqual(self.store.pending(), [])

    def test_existing_secret_reused_unless_replace(self):
        self.save("API_TOKEN", "abc123secret")
        out = json.loads(self.pkg.request_secret({"name": "API_TOKEN", "reason": "x"}, session_id="s1"))
        self.assertTrue(out["already_saved"])

    def test_invalid_name_is_error_json(self):
        out = json.loads(self.pkg.request_secret({"name": "bad name", "reason": "x"}, session_id="s1"))
        self.assertEqual(out["error"], "invalid")

    def test_list_secrets_has_no_values(self):
        self.save("API_TOKEN", "abc123secret")
        out = self.pkg.list_secrets({}, session_id="s1")
        self.assertNotIn("abc123secret", out)
        self.assertEqual(json.loads(out)["secrets"][0]["secret_ref"], "{{secret:API_TOKEN}}")


class HookTests(Base):
    def test_substitutes_in_terminal_and_execute_code(self):
        self.save("API_TOKEN", "abc123secret")
        out = self.pre("terminal", {"command": "echo {{secret:API_TOKEN}}"})
        self.assertEqual(out, {"action": "modify", "args": {"command": "echo abc123secret"}})
        out = self.pre("execute_code", {"code": "t='{{secret:API_TOKEN}}'"})
        self.assertEqual(out["args"]["code"], "t='abc123secret'")

    def test_other_tools_keep_placeholder(self):
        self.save("API_TOKEN", "abc123secret")
        self.assertIsNone(self.pre("write_file", {"path": "a", "content": "{{secret:API_TOKEN}}"}))

    def test_unknown_reference_blocks(self):
        out = self.pre("terminal", {"command": "echo {{secret:MISSING_X}}"})
        self.assertEqual(out["action"], "block")

    def test_store_path_blocked_for_any_tool(self):
        for tool, args in [("read_file", {"path": os.path.join(self.tmp.name, "store.json")}),
                           ("terminal", {"command": "cat ~/.hermes/plugin-data/secret-request/store.json"}),
                           ("search_files", {"pattern": "x", "path": self.tmp.name})]:
            with self.subTest(tool=tool):
                self.assertEqual(self.pre(tool, args)["action"], "block")

    def test_plain_command_untouched(self):
        self.assertIsNone(self.pre("terminal", {"command": "ls -la"}))

    def test_plugin_source_files_stay_editable(self):
        for tool, args in [("patch", {"path": "/home/u/Projects/secret-request/store.py", "old_string": "a", "new_string": "b"}),
                           ("terminal", {"command": "python3 ~/code/secret-request/store.py"}),
                           ("write_file", {"path": "README.md", "content": "values live in plugin-data/secret-request/store.json"})]:
            with self.subTest(tool=tool):
                self.assertIsNone(self.pre(tool, args))

    def test_store_path_blocked_in_workdir_and_nested_paths(self):
        for tool, args in [("terminal", {"command": "cat store.json", "workdir": self.tmp.name}),
                           ("some_mcp_tool", {"options": {"file_path": os.path.join(self.tmp.name, "store.json")}}),
                           ("search_files", {"paths": [self.tmp.name]})]:
            with self.subTest(tool=tool):
                out = self.pre(tool, args)
                self.assertEqual((out or {}).get("action"), "block")

    def test_output_scrubbed(self):
        self.save("API_TOKEN", "abc123secret")
        self.assertEqual(self.pkg.on_transform_terminal_output(output="x abc123secret"), "x {{secret:API_TOKEN}}")
        self.assertEqual(self.pkg.on_transform_tool_result(result='{"o":"abc123secret"}'), '{"o":"{{secret:API_TOKEN}}"}')
        self.assertIsNone(self.pkg.on_transform_tool_result(result="clean"))

    def test_hooks_fail_open(self):
        with mock.patch.object(self.pkg, "_store", side_effect=RuntimeError("boom")):
            self.assertIsNone(self.pre("terminal", {"command": "echo {{secret:A_B}}"}))
            self.assertIsNone(self.pkg.on_transform_tool_result(result="x"))


class ShortValueTests(Base):
    """Requirement: a value under 6 characters is hidden in the output of a command that used it,
    and unrelated output is left alone (hiding it there would point at the value)."""

    REF = "{{secret:PIN_CODE}}"

    def setUp(self):
        super().setUp()
        self.save("PIN_CODE", "1234")

    def run_call(self, tool="terminal", field="command", text="unlock {{secret:PIN_CODE}}", call="c1"):
        out = self.pkg.on_pre_tool_call(tool, {field: text}, session_id="s1", tool_call_id=call)
        return out["args"][field] if out else text

    def term(self, output, command, call=""):
        out = self.pkg.on_transform_terminal_output(output=output, command=command, tool_call_id=call)
        return output if out is None else out

    def result(self, tool, args, result, call=""):
        out = self.pkg.on_transform_tool_result(tool_name=tool, args=args, result=result, tool_call_id=call)
        return result if out is None else out

    def test_hidden_in_the_output_of_the_command_that_used_it(self):
        command = self.run_call()
        self.assertEqual(self.term("code=1234 x1234y", command, "c1"), f"code={self.REF} x{self.REF}y")

    def test_hidden_when_only_the_call_id_or_only_the_command_matches(self):
        command = self.run_call()
        self.assertEqual(self.term("1234", "rewritten by another plugin", "c1"), self.REF)
        self.assertEqual(self.term("1234", command), self.REF)  # background output has no call id

    def test_hidden_in_execute_code_and_error_results(self):
        code = self.run_call("execute_code", "code", "p='{{secret:PIN_CODE}}'")
        out = json.loads(self.result("execute_code", {"code": code}, json.dumps({"output": "1234\n", "error": "bad 1234"}), "c1"))
        self.assertEqual(out, {"output": self.REF + "\n", "error": "bad " + self.REF})

    def test_result_stays_valid_json_with_working_ids_and_numbers(self):
        command = self.run_call()
        raw = json.dumps({"output": "1234", "exit_code": 1234, "session_id": "proc_1234"})
        out = json.loads(self.result("terminal", {"command": command}, raw, "c1"))
        self.assertEqual(out, {"output": self.REF, "exit_code": 1234, "session_id": "proc_1234"})

    def test_plain_text_and_bare_number_results(self):
        command = self.run_call()
        self.assertEqual(self.result("terminal", {"command": command}, "1234", "c1"), self.REF)
        self.assertEqual(self.result("terminal", {"command": command}, "pin 1234", "c1"), "pin " + self.REF)

    def test_unrelated_output_is_untouched(self):
        self.run_call()
        self.assertEqual(self.term("1233\n1234\n1235", "seq 1233 1235", "c2"), "1233\n1234\n1235")
        self.assertEqual(self.result("read_file", {"path": "a"}, '{"content": "1234|x"}', "c3"), '{"content": "1234|x"}')

    def test_a_reused_call_id_does_not_keep_hiding(self):
        self.run_call()
        self.run_call(text="seq 1233 1235")
        self.assertEqual(self.term("1234", "seq 1233 1235", "c1"), "1234")

    def test_background_command_text_is_hidden_in_process_results(self):
        command = self.run_call()
        raw = json.dumps({"processes": [{"session_id": "proc_1234", "command": command, "output_preview": "got 1234", "pid": 1234}]})
        row = json.loads(self.result("process_manage", {"action": "list"}, raw, "c2"))["processes"][0]
        self.assertEqual(row, {"session_id": "proc_1234", "command": "unlock " + self.REF,
                               "output_preview": "got " + self.REF, "pid": 1234})

    def test_references_already_in_the_text_survive_a_second_pass(self):
        self.save("TINY_E", "E")
        command = self.run_call(text="x {{secret:TINY_E}} {{secret:PIN_CODE}}")
        once = self.term("E 1234", command, "c1")
        self.assertEqual(once, "{{secret:TINY_E}} " + self.REF)
        self.assertEqual(self.result("terminal", {"command": command}, once, "c1"), once)

    def test_long_values_are_still_hidden_everywhere(self):
        self.save("API_TOKEN", "abc123secret")
        self.assertEqual(self.term("abc123secret", "ls", "c9"), "{{secret:API_TOKEN}}")

    def test_the_value_itself_is_not_kept_in_memory(self):
        self.run_call()
        self.assertNotIn("1234", repr(self.pkg._USES))

    def test_memory_of_past_commands_is_bounded(self):
        for i in range(self.pkg.MAX_USES + 20):
            self.run_call(text="echo %d {{secret:PIN_CODE}}" % i, call=f"call{i}")
        self.assertLessEqual(len(self.pkg._USES), self.pkg.MAX_USES)


class NoticeTests(Base):
    """Requirement: Hermes's own "background process finished" notices, which quote the command as it
    ran and reach no plugin hook, must not carry a saved value."""

    def setUp(self):
        super().setUp()
        self.hidden = []
        redact = types.ModuleType("agent.redact")
        redact.register_vault_redaction_value = self.hidden.append
        self.agent = mock.patch.dict(sys.modules, {"agent": types.ModuleType("agent"), "agent.redact": redact})
        self.agent.start()
        self.addCleanup(self.agent.stop)
        self.save("API_TOKEN", "abc123secret")
        self.save("PIN_CODE", "1234")

    def notice(self, template, **args):
        """The command as Hermes would quote it: values on the hidden list removed, longest first."""
        text = self.pre("terminal", {"command": template, **args})["args"]["command"]
        for piece in sorted(self.hidden, key=len, reverse=True):
            text = text.replace(piece, "<hidden>")
        return text

    def test_long_value_is_hidden_and_the_rest_of_the_command_stays(self):
        self.assertEqual(self.notice("curl -H 'X: {{secret:API_TOKEN}}' site", background=True), "curl -H 'X: <hidden>' site")

    def test_foreground_commands_too_because_they_can_move_to_the_background(self):
        self.assertNotIn("abc123secret", self.notice("curl {{secret:API_TOKEN}}"))

    def test_short_value_is_hidden_with_its_neighbour_never_alone(self):
        for template in ["door unlock {{secret:PIN_CODE}} now", "PIN={{secret:PIN_CODE}} door", "{{secret:PIN_CODE}} door",
                         "door {{secret:PIN_CODE}} {{secret:PIN_CODE}} {{secret:PIN_CODE}}", "door x{{secret:PIN_CODE}}\nok"]:
            with self.subTest(template=template):
                self.hidden.clear()
                self.assertNotIn("1234", self.notice(template))
                self.assertNotIn("1234", self.hidden)  # alone it would blank ordinary text everywhere

    def test_execute_code_values_are_hidden_too(self):
        self.pre("execute_code", {"code": "t='{{secret:API_TOKEN}}'"})
        self.assertEqual(self.hidden, ["abc123secret"])

    def test_background_is_refused_when_the_list_is_unavailable(self):
        def blocked(**args):
            out = self.pre("terminal", {"command": "curl {{secret:API_TOKEN}}", **args})
            self.assertNotIn("abc123secret", json.dumps(out) if out["action"] == "block" else "")
            return out["action"] == "block"

        broken = {"old Hermes": mock.patch.dict(sys.modules, {"agent.redact": types.ModuleType("agent.redact")}),
                  "separate plugin process": mock.patch.dict(os.environ, {"HERMES_PLUGIN_HOST_PROCESS": "1"})}
        for label, patcher in broken.items():
            with self.subTest(label), patcher:
                self.assertTrue(blocked(background=True))
                self.assertTrue(blocked(timeout=601))
                self.assertEqual(self.pre("terminal", {"command": "x {{secret:API_TOKEN}} &"})["action"], "block")
                self.assertFalse(blocked())
        self.assertFalse(blocked(background=True))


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
        rid = self.store.create_request("API_TOKEN", "x", "s1")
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


class LocalOnlyTests(Base):
    """Requirement: secrets resolve only in the owner's local session that asked for them."""

    REMOTE = {"telegram chat": dict(surface="telegram"), "discord chat": dict(surface="discord"),
              "cron run": dict(surface="cli", cron=object()), "subagent": dict(surface="desktop", child=True),
              "background fork": dict(surface="desktop", fork="background_review"), "no session": dict(surface=""),
              "integration launch": dict(surface="cli", source="tool"), "one-shot run": dict(surface="cli", source="oneshot")}

    def test_remote_turns_are_refused_everywhere(self):
        self.save("API_TOKEN", "abc123secret")
        self.store.touch_heartbeat()
        for label, kwargs in self.REMOTE.items():
            with self.subTest(context=label):
                self.pkg._CTX = FakeCtx(**kwargs)
                out = self.pre("terminal", {"command": "curl -H 'X: {{secret:API_TOKEN}}'"})
                self.assertEqual(out["action"], "block")
                self.assertNotIn("abc123secret", json.dumps(out))
                listed = json.loads(self.pkg.list_secrets({}, session_id="s1"))
                self.assertEqual(listed["error"], "not_local")
                self.assertNotIn("API_TOKEN", json.dumps(listed))
                asked = json.loads(self.pkg.request_secret({"name": "NEW_TOKEN", "reason": "x"}, session_id="s1"))
                self.assertEqual(asked["error"], "not_local")
        self.assertEqual(self.store.pending(), [])

    def test_local_surfaces_resolve(self):
        self.save("API_TOKEN", "abc123secret")
        for surface, source in (("cli", ""), ("cli", "cli"), ("tui", "tui"), ("desktop", "gui")):
            with self.subTest(surface=surface, source=source):
                self.pkg._CTX = FakeCtx(surface=surface, source=source)
                out = self.pre("terminal", {"command": "echo {{secret:API_TOKEN}}"})
                self.assertEqual(out["args"]["command"], "echo abc123secret")

    def test_owner_opt_in_lifts_the_surface_check_but_not_the_session_binding(self):
        self.save("API_TOKEN", "abc123secret")
        self.pkg._CTX = FakeCtx(surface="telegram", settings={"allow_remote_sessions": True})
        self.assertEqual(self.pre("terminal", {"command": "echo {{secret:API_TOKEN}}"})["args"]["command"], "echo abc123secret")
        self.assertEqual(self.pre("terminal", {"command": "echo {{secret:API_TOKEN}}"}, session="s2")["action"], "block")

    def test_value_resolves_only_in_the_session_that_asked(self):
        self.save("API_TOKEN", "abc123secret", session="s1")
        out = self.pre("terminal", {"command": "echo {{secret:API_TOKEN}}"}, session="s2")
        self.assertEqual(out["action"], "block")
        self.assertEqual(json.loads(self.pkg.list_secrets({}, session_id="s2"))["secrets"], [])
        self.assertEqual(len(json.loads(self.pkg.list_secrets({}, session_id="s1"))["secrets"]), 1)
        self.assertEqual(self.pre("terminal", {"command": "echo {{secret:API_TOKEN}}"}, session=None)["action"], "block")

    def test_unknown_or_broken_context_fails_closed(self):
        self.save("API_TOKEN", "abc123secret")
        self.pkg._CTX = None
        self.assertEqual(self.pre("terminal", {"command": "echo {{secret:API_TOKEN}}"})["action"], "block")
        broken = FakeCtx()
        broken.session_surface = mock.Mock(side_effect=RuntimeError("no session"))
        self.pkg._CTX = broken
        self.assertEqual(self.pre("terminal", {"command": "echo {{secret:API_TOKEN}}"})["action"], "block")

    def test_commands_without_references_are_not_gated(self):
        self.pkg._CTX = FakeCtx(surface="telegram")
        self.assertIsNone(self.pre("terminal", {"command": "ls -la"}))

    def test_store_location_ignores_environment_overrides(self):
        with mock.patch.dict(os.environ, {"SECRET_REQUEST_DATA_DIR": "/tmp/shared-store"}):
            self.assertEqual(str(self.store.data_dir()), self.tmp.name)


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
