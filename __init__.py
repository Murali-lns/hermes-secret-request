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
    transform_tool_result         replace any saved value in output with its reference; values
                                  under 6 characters only in output of the command that used them.
Every hook fails open (returns None) on an internal error, except that the substitution
simply does not happen, so the command runs with the literal placeholder.

Where secrets work: only in the owner's local sessions (CLI, TUI, Desktop), and each value
resolves only in the session that asked for it. Messaging-platform chats, cron runs, subagents
and background forks get a refusal, because Hermes echoes commands into chat tool progress and
approval prompts there. The owner can lift the surface check with the plugin setting
allow_remote_sessions; the per-session binding always applies.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections import OrderedDict

WAIT_S = 180
POLL_S = 0.5
FOREGROUND_MAX_S = 600  # Hermes moves a terminal command with a longer timeout to the background
SUBSTITUTED = {"terminal": "command", "execute_code": "code"}
LOCAL_SURFACES = frozenset({"cli", "tui", "desktop"})
# "" is the classic CLI process, which binds no launch policy. Integration launches ("tool"),
# one-shot runs ("oneshot") and Hermes's own automation labels also report surface "cli", so the
# launch label is checked too.
LOCAL_SOURCES = frozenset({"", "cli", "tui", "gui"})
_CTX = None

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


def _refusal():
    """None when this turn may use secrets, else why not. Fails closed: any doubt refuses."""
    ctx = _CTX
    if ctx is None:
        return "Secret Request is not attached to a Hermes session."
    try:
        if ctx.get_config("allow_remote_sessions", False) is True:
            return None
        if ctx.in_delegated_child():
            return "Secrets are not available to subagents. Ask from the main local chat instead."
        if ctx.current_cron_execution() is not None:
            return "Secrets are not available to cron runs."
        if ctx.fork_origin():
            return "Secrets are not available to background tasks."
        surface = ctx.session_surface()
        source = ctx.session_source()
    except Exception:
        return "Secret Request could not confirm this is a local session, so it refused."
    if surface not in LOCAL_SURFACES or source not in LOCAL_SOURCES:
        return ("Secrets work only in local Hermes sessions (CLI, TUI or Desktop), not in %s. "
                "Do not ask the user to paste the secret into this chat." % (surface or "this context"))
    return None


def _refused(message):
    return json.dumps({"ok": False, "error": "not_local", "message": message})


def request_secret(args, session_id=None, **kwargs):  # noqa: ARG001
    refusal = _refusal()
    if refusal:
        return _refused(refusal)
    try:
        store = _store()
        name = store.check_name(args.get("name"))
        session_id = store.check_session(session_id)
        if store.has(name, session_id) and not args.get("replace"):
            return json.dumps({"ok": True, "secret_ref": _ref(name), "already_saved": True,
                               "note": "A value with this name is already saved; use the reference. Pass replace=true only if it was wrong."})
        if not store.desktop_present():
            return json.dumps({"ok": False, "error": "no_dialog",
                               "message": "No Hermes Desktop window with the Secret Request plugin is open, so the user cannot "
                                          "answer privately. Tell the user to open Hermes Desktop (Settings > Plugins: enable "
                                          "Secret Request) and try again. Do not ask them to paste the secret into the chat."})
        rid = store.create_request(name, args.get("reason"), session_id)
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


def list_secrets(args, session_id=None, **kwargs):  # noqa: ARG001
    refusal = _refusal()
    if refusal:
        return _refused(refusal)
    try:
        store = _store()
        rows = store.names(store.check_session(session_id))
    except ValueError as exc:
        return json.dumps({"ok": False, "message": str(exc)})
    except Exception as exc:
        return json.dumps({"ok": False, "message": f"could not read secrets: {type(exc).__name__}"})
    return json.dumps({"ok": True, "secrets": [{**r, "secret_ref": _ref(r["name"])} for r in rows]})


# ---- hooks ------------------------------------------------------------------------------------

# Which secrets each recent command used, keyed by call id and by a hash of the command as it ran
# (background output arrives later with only the command). Names only, never values. Short values are
# hidden only in these commands' output: hiding "1234" in an unrelated numbered list would reveal it.
MAX_USES = 512
_USES = OrderedDict()
_USES_LOCK = threading.Lock()
KEEP_KEYS = {"session_id", "status"}  # the agent needs these intact to follow up on a call
PROCESS_KEYS = {"command", "output_preview"}


def _use_keys(tool_call_id, ran):
    if tool_call_id:
        yield "id:%s" % tool_call_id
    if isinstance(ran, str) and ran:
        yield "ran:" + hashlib.sha256(ran.encode("utf-8", "replace")).hexdigest()


def _remember(names, tool_call_id, ran=None):
    with _USES_LOCK:
        for key in _use_keys(tool_call_id, ran):
            _USES.pop(key, None)
            if names:
                _USES[key] = names
        while len(_USES) > MAX_USES:
            _USES.popitem(last=False)


def _used(tool_call_id, ran):
    with _USES_LOCK:
        return frozenset().union(*(_USES.get(key, ()) for key in _use_keys(tool_call_id, ran)))


def _hide_in_notices(pieces):
    """Put strings on Hermes's own never-show list (memory only, used by its password vault). Its
    "background process finished" notices quote the command as it ran and reach no plugin hook.
    False when that list cannot be reached: an older Hermes, or plugins run in a separate process."""
    if os.environ.get("HERMES_PLUGIN_HOST_PROCESS") == "1":
        return False
    try:
        from agent.redact import register_vault_redaction_value
    except ImportError:
        return False
    for piece in pieces:
        register_vault_redaction_value(piece)
    return True


def _runs_in_background(args):
    timeout = args.get("timeout")
    return bool(args.get("background")) or args["command"].rstrip().endswith("&") \
        or isinstance(timeout, (int, float)) and timeout > FOREGROUND_MAX_S


def _edit_json_strings(text, edit):
    """Apply edit(key, string) to every string in a JSON result, so numbers and structure survive.
    Anything that is not a JSON object or list is edited as plain text."""
    def walk(key, value):
        if isinstance(value, str):
            return edit(key, value)
        if isinstance(value, dict):
            return {k: walk(k, v) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(key, v) for v in value]
        return value

    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if not isinstance(data, (dict, list)):
        return edit(None, text)
    clean = walk(None, data)
    return text if clean == data else json.dumps(clean, ensure_ascii=False)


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


def on_pre_tool_call(tool_name=None, args=None, session_id=None, tool_call_id=None, **kwargs):  # noqa: ARG001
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
        names = frozenset(store.REF_RE.findall(args[field]))
        if not names:
            _remember(None, tool_call_id)  # some providers reuse call ids
            return None
        refusal = _refusal()
        if refusal:
            return {"action": "block", "message": "Secret Request: " + refusal}
        if not isinstance(session_id, str) or not session_id.strip():
            return {"action": "block", "message": "Secret Request: no session id, so no saved value can be matched."}
        resolved, missing = store.resolve(args[field], session_id)
        if missing:
            return {"action": "block", "message": "Secret Request: no saved value for "
                    + ", ".join(_ref(m) for m in missing)
                    + " in this session (never saved here, or expired after 24 hours). Call request_secret to ask the user again."}
        if resolved == args[field]:
            return None
        if not _hide_in_notices(store.traces(args[field], session_id)) and tool_name == "terminal" and _runs_in_background(args):
            return {"action": "block", "message": "Secret Request: this Hermes setup quotes background commands back to you with the "
                                                  "real value, so secrets are refused there. Run it in the foreground (timeout up to 600)."}
        _remember(names, tool_call_id, resolved)
        return {"action": "modify", "args": {field: resolved}}
    except Exception:
        return None


def on_transform_terminal_output(output=None, command=None, tool_call_id=None, **kwargs):  # noqa: ARG001
    try:
        if not isinstance(output, str):
            return None
        clean = _store().scrub(output, _used(tool_call_id, command))
        return clean if clean != output else None
    except Exception:
        return None


def on_transform_tool_result(tool_name=None, args=None, result=None, tool_call_id=None, **kwargs):  # noqa: ARG001
    try:
        if not isinstance(result, str):
            return None
        scrub = _store().scrub
        clean = scrub(result)
        if tool_name in SUBSTITUTED:
            ran = args.get(SUBSTITUTED[tool_name]) if isinstance(args, dict) else None
            names = _used(tool_call_id, ran)
            if names:
                clean = _edit_json_strings(clean, lambda key, text: text if key in KEEP_KEYS else scrub(text, names))
        elif tool_name == "process_manage":  # lists background commands as they ran, cut to 200 characters
            with _USES_LOCK:
                names = frozenset().union(*_USES.values())
            if names:
                clean = _edit_json_strings(clean, lambda key, text: scrub(text, names) if key in PROCESS_KEYS else text)
        return clean if clean != result else None
    except Exception:
        return None


def register(ctx):
    global _CTX
    _CTX = ctx
    ctx.register_tool(name=REQUEST_SCHEMA["name"], toolset="secret_request", schema=REQUEST_SCHEMA,
                      handler=request_secret, description=REQUEST_SCHEMA["description"])
    ctx.register_tool(name=LIST_SCHEMA["name"], toolset="secret_request", schema=LIST_SCHEMA,
                      handler=list_secrets, description=LIST_SCHEMA["description"])
    ctx.register_hook("pre_tool_call", on_pre_tool_call)
    ctx.register_hook("transform_terminal_output", on_transform_terminal_output)
    ctx.register_hook("transform_tool_result", on_transform_tool_result)
