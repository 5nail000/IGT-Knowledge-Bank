"""Разбор карточек знаний."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

CARD_RE = re.compile(
    r"^## (?P<heading>IGT-[A-Z0-9]+-\d+)\s*\n+```yaml\n(?P<meta>.*?)\n```\n(?P<body>.*?)(?=^## |\Z)",
    re.M | re.S,
)
TIMECODE_RE = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{2})$")
STATUSES = {"active", "superseded", "withdrawn", "disputed", "under_review"}
LIVE_STATUSES = {"active", "disputed", "under_review"}
CLAIM_TYPES = {"speaker", "editorial"}
REQUIRED_META = {
    "id",
    "version",
    "updated",
    "status",
    "claim_type",
    "author",
    "scope",
    "replaces",
    "reason",
    "derived_from",
    "sources",
}


@dataclass
class Source:
    video_id: str
    episode: int
    question: int
    start: str


@dataclass
class Card:
    id: str
    version: int
    updated: str
    status: str
    claim_type: str
    author: str
    scope: str
    replaces: str | None
    reason: str | None
    derived_from: list[str] = field(default_factory=list)
    sources: list[Source] = field(default_factory=list)
    body: str = ""
    path: Path | None = None
    kind: str = ""

    @property
    def version_ref(self) -> str:
        return f"{self.id}@{self.version}"


def timecode_to_seconds(value: str) -> int:
    match = TIMECODE_RE.fullmatch(value.strip())
    if not match:
        raise ValueError(f"некорректный таймкод: {value}")
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2))
    seconds = int(match.group(3))
    if minutes > 59 or seconds > 59:
        raise ValueError(f"некорректный таймкод: {value}")
    return hours * 3600 + minutes * 60 + seconds


def parse_cards(path: Path, kind: str) -> list[Card]:
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    cards: list[Card] = []
    for match in CARD_RE.finditer(text):
        meta = yaml.safe_load(match.group("meta"))
        if not isinstance(meta, dict):
            raise ValueError(f"{path}: пустые метаданные у {match.group('heading')}")
        if meta.get("id") != match.group("heading"):
            raise ValueError(f"{path}: заголовок не совпадает с id")
        unknown = sorted(set(meta) - REQUIRED_META)
        missing = sorted(REQUIRED_META - set(meta))
        if unknown or missing:
            raise ValueError(
                f"{path}: поля {match.group('heading')}: лишние {unknown}, нет {missing}"
            )
        sources = []
        for item in meta.get("sources") or []:
            sources.append(
                Source(
                    video_id=str(item["video_id"]),
                    episode=int(item["episode"]),
                    question=int(item["question"]),
                    start=str(item["start"]),
                )
            )
        cards.append(
            Card(
                id=str(meta["id"]),
                version=int(meta["version"]),
                updated=str(meta["updated"]),
                status=str(meta["status"]),
                claim_type=str(meta["claim_type"]),
                author=str(meta["author"]),
                scope=str(meta["scope"]),
                replaces=meta.get("replaces") or None,
                reason=meta.get("reason") or None,
                derived_from=[str(item) for item in (meta.get("derived_from") or [])],
                sources=sources,
                body=match.group("body").strip(),
                path=path,
                kind=kind,
            )
        )
    return cards


def load_cards(root: Path) -> list[Card]:
    cards: list[Card] = []
    for kind, folder in (("topic", "topics"), ("history", "history")):
        directory = root / "knowledge" / folder
        for path in sorted(directory.glob("*.md")):
            cards.extend(parse_cards(path, kind))
    return cards
