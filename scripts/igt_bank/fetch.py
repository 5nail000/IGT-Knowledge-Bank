"""Загрузка русских субтитров без перезаписи архива."""
from __future__ import annotations

import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from igt_bank.logging_setup import get_logger
from igt_bank.paths import resolve_inside
from igt_bank.registry import iter_videos

LOGGER = get_logger()


@dataclass
class FetchReport:
    downloaded: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def format_vtt_time(seconds: float) -> str:
    total_ms = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{millis:03d}"


def segments_to_vtt(segments: list[dict]) -> str:
    lines = ["WEBVTT", ""]
    cue = 1
    for segment in segments:
        text = str(segment.get("text", "")).replace("\n", " ").strip()
        if not text:
            continue
        start = float(segment.get("start", 0))
        duration = float(segment.get("duration") or 2)
        lines.extend(
            [
                str(cue),
                f"{format_vtt_time(start)} --> {format_vtt_time(start + duration)}",
                text,
                "",
            ]
        )
        cue += 1
    if cue == 1:
        raise ValueError("в транскрипте нет реплик")
    return "\n".join(lines) + "\n"


def _default_runner(command: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    LOGGER.info("Запуск yt-dlp для русских субтитров")
    return subprocess.run(
        command,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def _default_api_fetch(video_id: str) -> list[dict] | None:
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
    except ImportError:
        LOGGER.error("Пакет youtube-transcript-api не установлен")
        return None
    api = YouTubeTranscriptApi()
    for language in ("ru", "ru-RU"):
        try:
            fetched = api.fetch(video_id, languages=[language])
        except Exception as error:
            LOGGER.info("API не дал язык %s для %s: %s", language, video_id, error)
            continue
        segments = [
            {"start": item.start, "duration": item.duration, "text": item.text}
            for item in fetched
        ]
        LOGGER.info("API вернул %s сегментов языка %s для %s", len(segments), language, video_id)
        return segments
    return None


def choose_russian_vtt(folder: Path, video_id: str) -> Path | None:
    exact = folder / f"{video_id}.ru.vtt"
    if exact.exists() and exact.stat().st_size > 0:
        return exact
    candidates = [
        path
        for path in folder.glob(f"{video_id}.ru*.vtt")
        if path.stat().st_size > 0 and ".en" not in path.name
    ]
    return sorted(candidates)[0] if candidates else None


def download_russian_vtt(
    video_id: str,
    dest: Path,
    workdir: Path,
    *,
    runner=None,
    api_fetch=None,
) -> bool:
    runner = runner or _default_runner
    api_fetch = api_fetch or _default_api_fetch
    workdir.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--skip-download",
        "--write-subs",
        "--write-auto-subs",
        "--sub-langs",
        "ru.*",
        "-o",
        f"{video_id}.%(ext)s",
        f"https://www.youtube.com/watch?v={video_id}",
    ]
    try:
        result = runner(command, workdir)
    except Exception as error:
        LOGGER.error("yt-dlp завершился ошибкой для %s: %s", video_id, error)
        result = None
    if result is not None and result.returncode != 0:
        details = ((result.stderr or "") + (result.stdout or ""))[-400:]
        LOGGER.info("yt-dlp вернул код %s для %s: %s", result.returncode, video_id, details.strip())

    selected = choose_russian_vtt(workdir, video_id)
    if selected is not None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(selected.read_bytes())
        LOGGER.info("Сохранены русские субтитры %s из %s", dest.name, selected.name)
        return dest.stat().st_size > 0

    segments = api_fetch(video_id)
    if not segments:
        LOGGER.error("Русские субтитры для %s не получены", video_id)
        return False
    try:
        payload = segments_to_vtt(segments)
    except ValueError as error:
        LOGGER.error("Пустой ответ API для %s: %s", video_id, error)
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(payload, encoding="utf-8", newline="\n")
    LOGGER.info("Сохранены русские субтитры %s из API", dest.name)
    return True


def fetch_sources(
    root: Path,
    *,
    channel: str | None = None,
    playlist: str | None = None,
    force: bool = False,
    pause_seconds: float = 3,
    downloader=None,
) -> FetchReport:
    root = root.resolve()
    report = FetchReport()
    try:
        videos = [
            video
            for video in iter_videos(root)
            if (channel is None or video.channel == channel)
            and (playlist is None or video.playlist == playlist)
        ]
    except Exception as error:
        LOGGER.error("Реестр отклонён: %s", error)
        report.failed.append("registry")
        return report
    LOGGER.info("К загрузке отобрано видео: %s", len(videos))
    incoming = resolve_inside(root, ".incoming")
    incoming.mkdir(parents=True, exist_ok=True)
    for index, video in enumerate(videos):
        target = video.transcript_path.resolve()
        if root not in target.parents:
            LOGGER.error("Путь субтитров выходит за пределы проекта: %s", target)
            report.failed.append(video.video_id)
            continue
        if target.exists() and target.stat().st_size > 0 and not force:
            LOGGER.info("Эфир %s уже имеет %s, загрузка пропущена", video.episode, target.name)
            report.skipped.append(video.video_id)
            continue
        temporary = incoming / f"{video.video_id}.ru.vtt"
        if temporary.exists():
            temporary.unlink()
        worker = downloader or download_russian_vtt
        try:
            if downloader is None:
                ok = worker(video.video_id, temporary, incoming / video.video_id)
            else:
                ok = worker(video, temporary)
        except Exception as error:
            LOGGER.error("Загрузка %s не выполнена: %s", video.video_id, error)
            ok = False
        if not ok or not temporary.exists() or temporary.stat().st_size == 0:
            LOGGER.error("Эфир %s не сохранён: %s", video.episode, video.video_id)
            report.failed.append(video.video_id)
            if temporary.exists() and temporary.stat().st_size == 0:
                temporary.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary.replace(target)
            LOGGER.info("Эфир %s записан: %s", video.episode, target.name)
            report.downloaded.append(video.video_id)
        if index < len(videos) - 1 and pause_seconds > 0 and video.video_id not in report.skipped:
            LOGGER.info("Пауза %.0f с перед следующим запросом", pause_seconds)
            time.sleep(pause_seconds)
    LOGGER.info(
        "Загрузка завершена: скачано %s, пропущено %s, ошибок %s",
        len(report.downloaded),
        len(report.skipped),
        len(report.failed),
    )
    return report
