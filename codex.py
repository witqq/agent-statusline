"""A Codex statusline provider using newline-delimited MCP over stdio."""

import json
import re
import sys
import threading
from concurrent.futures import Future, TimeoutError
from pathlib import Path
from types import ModuleType

from core import brief
from layout import render
from reset_credits import current_account
from snapshot import Limit, Snapshot


URI = "ui://claude-footer/footer"
TOOL = {
    "name": "statusline",
    "title": "Claude Code style",
    "description": "Show the project, model, usage and local progress in the Codex footer.",
    "inputSchema": {"type": "object", "properties": {}},
    "_meta": {
        "openai/ui": {"entrypoints": [{"type": "statusline", "resourceUri": URI}]}
    },
}


MODEL_FAMILIES = {"astra": "AST", "sol": "SOL", "terra": "TER", "luna": "LUN"}
EFFORT = {"low": "L", "medium": "M", "high": "H", "xhigh": "XH", "max": "MAX", "ultra": "U"}


def model_name(model):
    name = model.get("display_name") or model.get("id") or "Codex"
    slug = (model.get("id") or name).lower().replace(" ", "-")
    match = re.fullmatch(r"gpt-(\d+(?:\.\d+)*)-([a-z]+)", slug)
    if match and match[2] in MODEL_FAMILIES:
        return MODEL_FAMILIES[match[2]] + match[1]
    return {"gpt-reserve": "RSV", "codex-auto-review": "REV"}.get(slug, name)


def rate_limits(account):
    buckets = account.get("rate_limits") or []
    fallback = buckets[0] if len(buckets) == 1 else {}
    bucket = next((b for b in buckets if b.get("limit_id") == "codex"), fallback)
    windows = {}
    for key in ("primary_limit", "secondary_limit"):
        window = bucket.get(key) or {}
        if window.get("used_percent") is not None:
            windows[window.get("window_minutes")] = window
    for minutes, label in ((300, "5h"), (10080, "7d")):
        if minutes in windows:
            window = windows[minutes]
            yield Limit(label, window["used_percent"], window.get("resets_at"))


def snapshot(state):
    thread = state.get("thread") or {}
    cwd = (thread.get("workspace") or {}).get("cwd")
    model = thread.get("model") or {}
    if not cwd or not model:
        return None
    effort = model.get("reasoning_level")
    usage = thread.get("usage") or {}
    account = current_account()
    return Snapshot(
        client="codex", cwd=Path(cwd), project_dir=Path(cwd),
        model=model_name(model), effort=EFFORT.get(effort, effort),
        context_used=(usage.get("context") or {}).get("used_percentage"),
        limits=tuple(rate_limits(state.get("account") or {})),
        instance=account.instance, available_resets=account.resets,
    )


# The TUI stops polling if a resource read takes one second. Project I/O
# (including Arc and .agent-status on a FUSE mount) may take longer.
_pending = None
_pending_state = None
_last_text = None
_last_state = None


_directory = Path(__file__).resolve().parent
_sources = None


def _render_text(renderer, state):
    text = renderer(state)
    if not isinstance(text, str):
        raise TypeError("Invalid statusline layout")
    return text


def _render_current(state):
    """One worker at a time owns the live layout and its VCS caches."""
    # Keep the original I/O-free brief() for the polling thread. Unverified
    # user edits must only run in the background worker.
    global render, _sources
    try:
        sources = {name: (_directory / f"{name}.py").read_bytes() for name in ("core", "layout")}
    except OSError:
        return _render_text(render, state)
    if sources == _sources:
        return _render_text(render, state)

    # Compile the actual bytes even for same-size saves within one second.
    # Fresh modules keep the previous functions intact if an edit is incomplete.
    previous = {name: sys.modules[name] for name in sources}
    try:
        for name, source in sources.items():
            module = ModuleType(name)
            module.__file__ = str(_directory / f"{name}.py")
            sys.modules[name] = module
            exec(compile(source, module.__file__, "exec"), module.__dict__)
        candidate = sys.modules["layout"].render
        text = _render_text(candidate, state)
    except Exception:
        sys.modules.update(previous)
        return _render_text(render, state)
    render, _sources = candidate, sources
    return text


def _render_in_background(state, future):
    try:
        future.set_result(_render_current(state))
    except Exception:
        # A custom segment can fail on a later snapshot. Keep polling for fixes.
        future.set_result(brief(state))


def footer_text(state):
    global _pending, _pending_state, _last_text, _last_state
    if state is None:
        return None
    if _pending is not None and _pending.done():
        finished, _pending = _pending, None
        _last_text = finished.result()
        _last_state = _pending_state
    if _pending is None:
        _pending_state = state
        _pending = Future()
        threading.Thread(target=_render_in_background, args=(state, _pending), daemon=True).start()
    if _pending_state == state:
        try:
            return _pending.result(timeout=0.05)
        except TimeoutError:
            pass
    # Different accounts can have the same local part.
    if (_last_state is not None and _last_state.cwd == state.cwd
            and _last_state.instance == state.instance
            and _last_state.limits == state.limits
            and _last_state.available_resets == state.available_resets):
        return _last_text
    return brief(state)


def respond(method, params):
    if method == "initialize":
        return {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": {"name": "claude-footer", "version": "1.0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "tools/call":
        if params.get("name") != TOOL["name"]:
            raise ValueError("Unknown tool name")
        return {
            "content": [{"type": "text", "text": f"The statusline resource is {URI}."}]
        }
    if method == "resources/list":
        return {
            "resources": [
                {"name": "footer", "uri": URI, "mimeType": "application/json"}
            ]
        }
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    if method == "resources/read":
        if params.get("uri") != URI:
            raise ValueError("Unknown resource URI")
        state = snapshot(params.get("_meta", {}).get("com.openai/codex-statusline-state", {}))
        return {
            "contents": [
                {
                    "uri": URI,
                    "mimeType": "application/json",
                    "text": json.dumps(footer_text(state), ensure_ascii=False),
                }
            ]
        }
    raise KeyError(method)


def main():
    for line in sys.stdin.buffer:
        reply = {"jsonrpc": "2.0", "id": None}
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or not isinstance(
                request.get("method"), str
            ):
                reply["error"] = {"code": -32600, "message": "Invalid request"}
            elif "id" not in request:
                continue
            else:
                reply["id"] = request["id"]
                reply["result"] = respond(request["method"], request.get("params", {}))
        except json.JSONDecodeError:
            reply["error"] = {"code": -32700, "message": "Parse error"}
        except KeyError:
            reply["error"] = {"code": -32601, "message": "Method not found"}
        except (TypeError, ValueError, AttributeError):
            reply["error"] = {"code": -32602, "message": "Invalid parameters"}
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()
