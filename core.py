"""Client-independent input, segments, and layout for terminal status lines."""

from __future__ import annotations

from collections.abc import Callable
from functools import lru_cache
import json
import os
from pathlib import Path
import stat
import subprocess
import time
import unicodedata

from snapshot import Limit, Snapshot


Segment = Callable[[Snapshot], str]
_CONTROLS = dict.fromkeys((*range(32), *range(127, 160)))


def row(*segments: Segment, separator: str = "|") -> Segment:
    """Join nonempty segments on the same line."""
    def render(state: Snapshot) -> str:
        return separator.join(filter(None, (segment(state) for segment in segments)))
    return render


def lines(*segments: Segment) -> Segment:
    """Stack segments vertically, including multiline text, skipping empty results."""
    return row(*segments, separator="\n")


@lru_cache(maxsize=64)
def _branch(cwd: Path, interval: int) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "branch", "--show-current"],
            capture_output=True, text=True, errors="replace", timeout=0.3,
        )
        return result.stdout.strip() if result.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _arc_mount(cwd: Path) -> Path | None:
    trunk = Path(os.environ.get("ARC_TRUNK_PATH") or Path.home() / "arcadia")
    base = Path(os.environ.get("ARC_WT_BASE_PATH") or Path.home() / "arcadia-wt")
    if cwd == trunk or trunk in cwd.parents:
        return trunk
    if base in cwd.parents:
        return base / cwd.relative_to(base).parts[0]
    return next((p for p in (cwd, *cwd.parents) if (p / ".arc").is_symlink()), None)


@lru_cache(maxsize=64)
def _arc_branch(mount: Path, interval: int) -> str:
    try:
        result = subprocess.run(
            ["arc", "info", "--json"], cwd=mount, capture_output=True,
            text=True, errors="replace", timeout=3,
        )
        if result.returncode:
            return ""
        info = json.loads(result.stdout)
        if info.get("detached") in (True, "true"):
            return "det:" + (info.get("hash") or info["branch"])[:8]
        return info.get("branch") or ""
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return ""


def _short_name(name: str) -> str:
    """Keep both ends of a name within 16 terminal columns."""
    name = name.translate(_CONTROLS)
    widths = [0 if unicodedata.combining(c) else
              2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in name]
    if sum(widths) <= 16:
        return name
    left, right = 0, len(name)
    budget = 8
    while widths[left] <= budget:
        budget -= widths[left]
        left += 1
    budget = 7
    while widths[right - 1] <= budget:
        right -= 1
        budget -= widths[right]
    while right < len(name) and unicodedata.combining(name[right]):
        right += 1
    return name[:left] + "…" + name[right:]


def _label(state: Snapshot) -> str:
    return "@" + state.instance if state.instance else ""


def brief(state: Snapshot) -> str:
    return "|".join(filter(None, (_label(state), state.model))).translate(_CONTROLS)


def identity(state: Snapshot) -> str:
    name = _short_name(state.cwd.name or str(state.cwd))
    mount = _arc_mount(state.cwd)
    if mount:
        branch = _arc_branch(mount, int(time.monotonic() // 15))
        if branch and branch == mount.name:
            name = "" if state.cwd == mount else name + "@"
            name += "⎇" + _short_name(branch)
            branch = ""
        elif state.cwd != mount:
            name += "@" + _short_name(mount.name)
    else:
        branch = _branch(state.cwd, int(time.monotonic() // 5))
    if branch:
        branch = "⎇" + _short_name(branch)
    model = state.model if not state.effort else f"{state.model}:{state.effort}"
    return "|".join(filter(None, (_label(state), name, branch, model))).translate(_CONTROLS)


def context(state: Snapshot) -> str:
    return "" if state.context_used is None else f"ctx:{int(state.context_used)}%"


def until_reset(epoch: float) -> str:
    seconds = epoch - time.time()
    if seconds <= 0:
        return "0h"
    hours, minutes = divmod(int(seconds // 60), 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days}d" + (f"{hours}h" if hours else "")
    return f"{hours}h{minutes}m" if hours else f"{minutes}m"


def limits(state: Snapshot) -> str:
    parts = []
    for window in state.limits:
        remaining = max(0, min(100, 100 - window.used))
        part = f"{window.label}:{remaining:g}%"
        if window.resets_at is not None:
            part += f"({until_reset(window.resets_at)})"
        parts.append(part)
    if state.available_resets is not None:
        parts.append(f"res:{state.available_resets}")
    return "|".join(parts)


def agent_status(state: Snapshot) -> str:
    """Show up to four nonblank project messages and mark stale entries."""
    path = state.project_dir / ".agent-status"
    try:
        with open(path, encoding="utf-8", errors="replace",
                  opener=lambda p, flags: os.open(p, flags | os.O_NONBLOCK)) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                return ""
            # Bound the amount of work and text a terminal update can consume.
            content = stream.read(65537)
    except OSError:
        return ""
    prefix = "⏸ " if time.time() - info.st_mtime > 900 else ""
    cleaned = (line.expandtabs(4).translate(_CONTROLS) for line in content.splitlines())
    entries = [line for line in cleaned if line.strip()]
    visible = [prefix + line[:512] for line in entries[:4]]
    if len(content) > 65536:
        visible.append("…")
    elif len(entries) > 4:
        visible.append(f"… ещё {len(entries) - 4}")
    return "\n".join(visible)
