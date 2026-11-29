"""Secret Request: the agent asks for a secret, you type it into a private Desktop dialog.

Agent half:
  * request_secret(name, reason)  opens the dialog and waits for your answer; returns only
                                  the reference {{secret:NAME}}, never the value.
  * list_secrets()                names of saved secrets and minutes left, never values.
Hooks:
  * pre_tool_call                 swaps {{secret:NAME}} for the value in terminal `command`
                                  and execute_code `code` just before they run; blocks an
                                  unknown/expired reference and any tool call naming the store.
  * transform_terminal_output,
    transform_tool_result         replace any saved value in output with its reference.
Every hook fails open (returns None) on an internal error, except that the substitution
simply does not happen, so the command runs with the literal placeholder.
"""

from __future__ import annotations

import json
import time

WAIT_S = 180
POLL_S = 0.5
SUBSTITUTED = {"terminal": "command", "execute_code": "code"}

REQUEST_SCHEMA = {
    "name": "request_secret",
    "description": (
        "Ask the user for a password, API key, token, PIN or other secret through a private masked "
        "dialog in Hermes Desktop. Use this INSTEAD of asking the user to paste a secret into the chat. "
        "The value is never shown to you: you get a reference like {{secret:GITHUB_TOKEN}}. Put that "
        "reference inside a terminal command or execute_code code (e.g. "
        "curl -H 'Authorization: Bearer {{secret:GITHUB_TOKEN}}' ...); it is replaced with the real "
        "value just before the command runs and masked again in the output. The reference works only in "
        "terminal and execute_code, and expires after 24 hours. Never try to print, echo or save the value. "
        "Blocks for up to 3 minutes while the user answers."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "UPPER_SNAKE_CASE label for the secret, e.g. GITHUB_TOKEN or ROUTER_PASSWORD",
            },
            "reason": {
                "type": "string",
                "description": "One plain sentence shown to the user: what the secret is for and where it will be used",
            },
            "replace": {
                "type": "boolean",
                "description": "Ask again even if a secret with this name is already saved (e.g. the old one was wrong)",
            },
        },
        "required": ["name", "reason"],
    },
}

LIST_SCHEMA = {
    "name": "list_secrets",
    "description": (
        "List the names of secrets the user has saved through request_secret, with minutes until each "
        "expires. Never returns values. Use it to reuse an existing {{secret:NAME}} reference instead of asking again."
    ),
    "parameters": {"type": "object", "properties": {}},
}


def _store():
    from . import store

    return store


def _ref(name: str) -> str:
    return "{{secret:%s}}" % name


def request_secret(args, **kwargs):  # noqa: ARG001
    try:
        store = _store()
        name = store.check_name(args.get("name"))
        if store.has(name) and not args.get("replace"):
            return json.dumps({"ok": True, "secret_ref": _ref(name), "already_saved": True,
                               "note": "A value with this name is already saved; use the reference. Pass replace=true only if it was wrong."})
        if not store.desktop_present():
            return json.dumps({"ok": False, "error": "no_dialog",
                               "message": "No Hermes Desktop window with the Secret Request plugin is open, so the user cannot "
                                          "answer privately. Tell the user to open Hermes Desktop (Settings > Plugins: enable "
                                          "Secret Request) and try again. Do not ask them to paste the secret into the chat."})
        rid = store.create_request(name, args.get("reason"))
        deadline = time.monotonic() + WAIT_S
        status = "pending"
        while time.monotonic() < deadline:
            status = store.request_status(rid)
            if status != "pending":
                break
            time.sleep(POLL_S)
        if status == "pending":
            store.cancel(rid)
            status = "timeout"
    except ValueError as exc:
        return json.dumps({"ok": False, "error": "invalid", "message": str(exc)})
    except Exception as exc:  # never crash the agent turn
        return json.dumps({"ok": False, "error": "internal", "message": f"secret request failed: {type(exc).__name__}"})
    if status == "answered":
        return json.dumps({"ok": True, "secret_ref": _ref(name), "expires_in_hours": 24,
                           "note": "Saved privately. Use the reference in terminal or execute_code; the value is never shown to you."})
    if status == "declined":
        return json.dumps({"ok": False, "error": "declined", "message": "The user declined to give this secret. Do not ask for it in the chat."})
    return json.dumps({"ok": False, "error": "timeout", "message": "The user did not answer within 3 minutes."})


def list_secrets(args, **kwargs):  # noqa: ARG001
    try:
        rows = _store().names()
    except Exception as exc:
        return json.dumps({"ok": False, "message": f"could not read secrets: {type(exc).__name__}"})
    return json.dumps({"ok": True, "secrets": [{**r, "secret_ref": _ref(r["name"])} for r in rows]})


# ---- hooks ------------------------------------------------------------------------------------

def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _strings(v)


PATH_KEYS = {"path", "paths", "file", "files", "filename", "file_path", "dir", "directory", "workdir", "cwd",
             "target", "source", "destination", "src", "dst", "root"}


def _guarded_strings(tool_name, args):
    """The argument strings that could reach the store: commands, code, and path-like fields at any
    depth. Content fields (file bodies, messages) are left alone, so docs may mention the store by name."""
    if isinstance(args, (list, tuple)):
        for item in args:
            yield from _guarded_strings(tool_name, item)
        return
    if not isinstance(args, dict):
        return
    for key, value in args.items():
        k = str(key).lower()
        if (tool_name in SUBSTITUTED and k in ("command", "code")) or k in PATH_KEYS or k.endswith(("path", "_dir")):
            yield from _strings(value)
        else:
            yield from _guarded_strings(tool_name, value)


def on_pre_tool_call(tool_name=None, args=None, **kwargs):  # noqa: ARG001
    try:
        if not isinstance(args, dict):
            return None
        store = _store()
        if tool_name not in ("request_secret", "list_secrets") and any(store.mentions_store(s) for s in _guarded_strings(tool_name, args)):
            return {"action": "block", "message": "Secret Request: this call names the private secret store, which is off limits. "
                                                  "Use {{secret:NAME}} references instead."}
        field = SUBSTITUTED.get(tool_name)
        if not field or not isinstance(args.get(field), str):
            return None
        resolved, missing = store.resolve(args[field])
        if missing:
            return {"action": "block", "message": "Secret Request: no saved value for "
                    + ", ".join(_ref(m) for m in missing)
                    + " (never saved or expired after 24 hours). Call request_secret to ask the user again."}
        if resolved == args[field]:
            return None
        return {"action": "modify", "args": {field: resolved}}
    except Exception:
        return None


def on_transform_terminal_output(output=None, **kwargs):  # noqa: ARG001
    try:
        if not isinstance(output, str):
            return None
        clean = _store().scrub(output)
        return clean if clean != output else None
    except Exception:
        return None


def on_transform_tool_result(result=None, **kwargs):  # noqa: ARG001
    try:
        if not isinstance(result, str):
            return None
        clean = _store().scrub(result)
        return clean if clean != result else None
    except Exception:
        return None


def register(ctx):
    ctx.register_tool(name=REQUEST_SCHEMA["name"], toolset="secret_request", schema=REQUEST_SCHEMA,
                      handler=request_secret, description=REQUEST_SCHEMA["description"])
    ctx.register_tool(name=LIST_SCHEMA["name"], toolset="secret_request", schema=LIST_SCHEMA,
                      handler=list_secrets, description=LIST_SCHEMA["description"])
    ctx.register_hook("pre_tool_call", on_pre_tool_call)
    ctx.register_hook("transform_terminal_output", on_transform_terminal_output)
    ctx.register_hook("transform_tool_result", on_transform_tool_result)
