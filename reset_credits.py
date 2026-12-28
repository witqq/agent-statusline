"""Read the Codex account label and reset credits without blocking the footer."""

import asyncio
from concurrent.futures import Future
import json
import os
from pathlib import Path
import threading
import time
from typing import NamedTuple, Optional


class Account(NamedTuple):
    instance: str
    resets: Optional[int] = None


def _local_part(account):
    email = account.get("email") if isinstance(account, dict) else None
    if not isinstance(email, str) or not email.isprintable() or any(c.isspace() for c in email):
        return ""
    local, _, domain = email.partition("@")
    return local if domain and "@" not in domain else ""


async def _read_account(profile):
    process = await asyncio.create_subprocess_exec(
        "codex", "app-server", "--stdio", stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )

    def send(request_id, method, params):
        message = {"id": request_id, "method": method, "params": params}
        process.stdin.write((json.dumps(message) + "\n").encode())

    instance, count = profile, None

    async def collect():
        nonlocal instance, count
        send(1, "initialize", {
            "clientInfo": {"name": "agent_statusline", "version": "1"},
            "capabilities": {"experimentalApi": True},
        })
        waiting = {1}
        while waiting:
            await process.stdin.drain()
            line = await process.stdout.readline()
            if not line:
                break
            reply = json.loads(line)
            if not isinstance(reply, dict):
                continue
            key = reply.get("id")
            if type(key) is not int or key not in waiting or "method" in reply:
                continue
            waiting.remove(key)
            result = reply.get("result")
            if not isinstance(result, dict):
                continue
            if key == 1:
                process.stdin.write(b'{"method":"initialized"}\n')
                send(2, "account/read", {"refreshToken": False})
                send(3, "account/rateLimits/read", {})
                waiting = {2, 3}
            elif key == 2:
                instance = _local_part(result.get("account")) or profile
            else:
                credits = result.get("rateLimitResetCredits")
                value = credits.get("availableCount") if isinstance(credits, dict) else None
                if type(value) is int and value >= 0:
                    count = value

    try:
        await asyncio.wait_for(collect(), timeout=8)
    except (OSError, ValueError, asyncio.TimeoutError):
        # Either independent reply can still be useful if the other fails.
        pass
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()
    return Account(instance, count)


_source = None
_pending = None
_account = None
_refresh_at = 0.0


def _refresh(profile, future):
    try:
        future.set_result(asyncio.run(_read_account(profile)))
    except OSError:
        future.set_result(Account(profile))


def _login_source():
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        info = (home / "auth.json").stat()
        return home, info.st_ino, info.st_mtime_ns
    except OSError:
        return home, None, None


def current_account():
    global _source, _pending, _account, _refresh_at
    source = _login_source()
    profile = "codex2" if source[0].name == ".codex2" else "codex"
    if source != _source:
        # Detach any in-flight read. Only the polling thread publishes results.
        _source, _pending, _account, _refresh_at = source, None, Account(profile), 0
    if _pending is not None and _pending.done():
        _account, _pending = _pending.result(), None
    now = time.monotonic()
    if _pending is None and now >= _refresh_at:
        _refresh_at = now + 300
        _pending = Future()
        threading.Thread(target=_refresh, args=(profile, _pending), daemon=True).start()
    return _account
