"""Input shared by the adapters and every revision of the live renderer."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Limit:
    label: str
    used: float
    resets_at: float | None = None


@dataclass(frozen=True)
class Snapshot:
    client: str
    cwd: Path
    project_dir: Path
    model: str
    effort: str | None = None
    context_used: float | None = None
    limits: tuple[Limit, ...] = ()
    instance: str = ""
    available_resets: int | None = None
