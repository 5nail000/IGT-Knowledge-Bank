"""Корень проекта и безопасное разрешение путей."""
from __future__ import annotations

from pathlib import Path


def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def resolve_inside(root: Path, relative: str) -> Path:
    raw = Path(relative)
    if raw.is_absolute() or any(part == ".." for part in raw.parts):
        raise ValueError(f"путь выходит за пределы проекта: {relative}")
    candidate = (root / raw).resolve()
    base = root.resolve()
    if candidate != base and base not in candidate.parents:
        raise ValueError(f"путь выходит за пределы проекта: {relative}")
    return candidate
