"""Чтение собственного реестра источников."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from igt_bank.paths import resolve_inside

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")


@dataclass(frozen=True)
class Video:
    channel: str
    playlist: str
    episode: int
    video_id: str
    title: str
    url: str
    review: str
    playlist_dir: Path

    @property
    def review_path(self) -> Path:
        return self.playlist_dir / self.review

    @property
    def transcript_path(self) -> Path:
        return self.playlist_dir / "transcripts" / f"{self.video_id}.ru.vtt"


def load_registry(root: Path) -> dict:
    path = root / "registry.json"
    return json.loads(path.read_text(encoding="utf-8"))


def iter_videos(root: Path, registry: dict | None = None) -> list[Video]:
    data = registry if registry is not None else load_registry(root)
    videos: list[Video] = []
    for channel_slug, channel in data.get("channels", {}).items():
        for playlist_slug, playlist in channel.get("playlists", {}).items():
            playlist_dir = resolve_inside(root, playlist["path"])
            for item in playlist.get("videos", []):
                video_id = item["video_id"]
                if not VIDEO_ID_RE.fullmatch(video_id):
                    raise ValueError(f"недопустимый video_id: {video_id}")
                review = item["review"]
                resolve_inside(playlist_dir, review)
                videos.append(
                    Video(
                        channel=channel_slug,
                        playlist=playlist_slug,
                        episode=int(item["episode"]),
                        video_id=video_id,
                        title=item.get("title", ""),
                        url=item.get("url", ""),
                        review=review,
                        playlist_dir=playlist_dir,
                    )
                )
    return videos
