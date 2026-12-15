"""Обогащение базы новым эфиром: субтитры и, при настроенной модели, карточки."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Mapping

import yaml

from igt_bank.build import build_current
from igt_bank.cards import LIVE_STATUSES, load_cards, timecode_to_seconds
from igt_bank.check import check_bank, review_questions
from igt_bank.fetch import download_russian_vtt
from igt_bank.logging_setup import get_logger
from igt_bank.paths import resolve_inside
from igt_bank.registry import VIDEO_ID_RE, iter_videos, load_registry

LOGGER = get_logger()
QUESTION_RE = re.compile(r"^## (\d+)\. \[([^\]]+)\]", re.M)
QUESTION_LINE_RE = re.compile(r"^## \d+\. \[[^\]]+\]")
CARD_ID_RE = re.compile(r"^IGT-([A-Z0-9]+)-(\d+)$")
ENV_KEYS = ("IGT_LLM_BASE_URL", "IGT_LLM_API_KEY", "IGT_LLM_MODEL")
MAX_TRANSCRIPT = 180_000
AUTHOR = "Е. Егоров"

SYSTEM_PROMPT = """\
Ты ведёшь базу знаний IGT-Knowledge-Bank по эфирам Е. Егорова.
Ответ — один JSON-объект без пояснений вокруг.
База хранит позицию спикера. Не выдумывай тезис, если по существу ответа нет: закрой вопрос через no_claim и reason.
Повтор уже записанного тезиса — add_source, новая карточка не нужна.
Новая версия (supersede) — только если спикер отказался от прежней формулировки или сузил её так, что старый текст больше нельзя цитировать.
Другие условия остаются отдельной карточкой в new_cards, а не заменой.
review_markdown начинается сразу с вопросов вида `## 1. [03:46] Текст вопроса?`.
Таймкод бери из метки транскрипта: без часов, если час нулевой (`03:46`), и с часом, если он есть (`1:05:09`).
В тексте обзора не ставь других заголовков второго уровня.
Поля JSON:
- review_markdown: строка
- no_claim: список {number, reason}
- add_source: список {id, questions}
- new_cards: список {id, topic, scope, body, questions}
- supersede: список {id, reason, scope, body, questions}
- summary: одна строка для человеческой сводки
- changelog: один абзац, почему тезис добавлен или заменён
topic — имя файла темы из списка, например 02-dosing.md.
id новой карточки: IGT-<префикс этой темы>-<свободный номер из трёх цифр>.
questions — номера вопросов этого эфира. Каждый вопрос обзора входит ровно в одну группу: либо no_claim, либо хотя бы одну карточку.
"""


@dataclass(frozen=True)
class LlmSettings:
    base_url: str
    api_key: str
    model: str

    def missing(self) -> list[str]:
        missing: list[str] = []
        if not self.base_url:
            missing.append("IGT_LLM_BASE_URL")
        if not self.model:
            missing.append("IGT_LLM_MODEL")
        if not self.api_key and not (self.base_url and host_is_local(self.base_url)):
            missing.append("IGT_LLM_API_KEY")
        return missing


@dataclass
class Snapshot:
    files: dict[Path, bytes | None]

    def keep(self, path: Path) -> None:
        resolved = path.resolve()
        if resolved not in self.files:
            self.files[resolved] = path.read_bytes() if path.exists() else None

    def restore(self) -> None:
        for path, content in self.files.items():
            if content is None:
                if path.exists():
                    path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)


def host_is_local(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host in {"localhost", "127.0.0.1", "::1"}


def read_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    found: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key in ENV_KEYS and value:
            found[key] = value
    return found


def load_settings(root: Path, environ: Mapping[str, str]) -> LlmSettings:
    file_data: dict[str, str] = {}
    path = root / "llm.local.json"
    if path.exists():
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            file_data = {
                "IGT_LLM_BASE_URL": str(loaded.get("base_url") or ""),
                "IGT_LLM_API_KEY": str(loaded.get("api_key") or ""),
                "IGT_LLM_MODEL": str(loaded.get("model") or ""),
            }
    dotenv = read_env_file(root / ".env")

    def pick(name: str) -> str:
        for source in (environ, dotenv, file_data):
            value = str(source.get(name) or "").strip()
            if value:
                return value
        return ""

    return LlmSettings(
        pick("IGT_LLM_BASE_URL"),
        pick("IGT_LLM_API_KEY"),
        pick("IGT_LLM_MODEL"),
    )


def parse_video_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    video_id = ""
    if host in {"youtu.be", "www.youtu.be"}:
        video_id = parsed.path.strip("/").split("/")[0]
    elif host.endswith("youtube.com"):
        video_id = (urllib.parse.parse_qs(parsed.query).get("v") or [""])[0]
        if not video_id and "/shorts/" in parsed.path:
            video_id = parsed.path.split("/shorts/")[-1].split("/")[0]
    if not VIDEO_ID_RE.fullmatch(video_id):
        raise ValueError("в ссылке нет идентификатора ролика YouTube")
    return video_id


def canonical_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def command_line(url: str | None) -> str:
    if url:
        return f'.\\.venv\\Scripts\\python scripts\\igt.py enrich --url "{url}"'
    return ".\\.venv\\Scripts\\python scripts\\igt.py enrich"


def chosen_playlist(root: Path, channel: str | None, playlist: str | None):
    registry = load_registry(root)
    matches = []
    for channel_slug, channel_data in registry.get("channels", {}).items():
        if channel and channel_slug != channel:
            continue
        for playlist_slug, playlist_data in channel_data.get("playlists", {}).items():
            if playlist and playlist_slug != playlist:
                continue
            matches.append((channel_slug, playlist_slug, playlist_data, registry))
    if len(matches) != 1:
        raise ValueError("нужен один плейлист: укажите --channel и --playlist")
    return matches[0]


def playlist_videos(root: Path, channel: str, playlist: str):
    return [
        video
        for video in iter_videos(root)
        if video.channel == channel and video.playlist == playlist
    ]


def next_episode(root: Path, playlist_dir: Path, videos) -> int:
    numbers = [video.episode for video in videos]
    inbox = playlist_dir / "inbox"
    if inbox.exists():
        for path in inbox.glob("*.json"):
            try:
                numbers.append(int(json.loads(path.read_text(encoding="utf-8"))["episode"]))
            except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
                continue
    return (max(numbers) if numbers else 0) + 1


def default_title(url: str, episode: int) -> str:
    command = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--skip-download",
        "--print",
        "title",
        "--no-warnings",
        url,
    ]
    try:
        LOGGER.info("Запрос названия ролика")
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        LOGGER.info("Название с YouTube не получено: %s", error)
        result = None
    if result is not None and result.returncode == 0:
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if lines:
            return lines[0]
    LOGGER.info("Название оставлено по номеру эфира")
    return f"Круглый стол по ИГТ — {episode}-й эфир"


def default_download(video_id: str, dest: Path, workdir: Path) -> bool:
    return download_russian_vtt(video_id, dest, workdir)


def cue_label(start: str) -> str:
    parts = start.split(":")
    if len(parts) != 3:
        return start
    hours, minutes, seconds = (int(part) for part in parts)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def transcript_for_model(text: str) -> str:
    lines: list[str] = []
    current = ""
    for raw in text.splitlines():
        line = raw.strip()
        if "-->" in line:
            current = cue_label(line.split("-->", 1)[0].strip().split(".")[0])
            continue
        if not line or line == "WEBVTT" or line.isdigit() or line.startswith(("Kind:", "Language:")):
            continue
        rendered = f"[{current}] {line}" if current else line
        if lines and lines[-1] == rendered:
            continue
        lines.append(rendered)
    return "\n".join(lines)


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not text.endswith("\n"):
        text += "\n"
    path.write_text(text, encoding="utf-8", newline="\n")


def render_stub(
    *,
    title: str,
    url: str | None,
    video_id: str | None,
    transcript: str | None,
    missing: list[str],
    detail: str,
    restored: bool,
    next_step: str,
) -> str:
    lines = [f"# {title}", ""]
    if url:
        lines.append(f"Ссылка: {url}")
    if video_id:
        lines.append(f"Видео: {video_id}")
    if transcript:
        lines.append(f"Субтитры: {transcript}")
    lines.append("")
    if restored:
        lines.append("Запись в базу отменена. Прежний файл для чата остаётся на месте.")
    else:
        lines.append("Реестр и карточки не изменены. Файл для чата не пересобран.")
    lines.extend(["", detail.strip(), "", "## Как продолжить", ""])
    if next_step == "keys":
        lines.append("Модель не вызвана. Не задано: " + ", ".join(missing) + ".")
        lines.append("")
        lines.append("1. Скопируйте `llm.local.example.json` в `llm.local.json` и заполните `base_url`, `api_key`, `model`. Файл `llm.local.json` в гитигноре.")
        lines.append("2. Либо запишите те же значения в `.env` или в переменные `IGT_LLM_BASE_URL`, `IGT_LLM_API_KEY`, `IGT_LLM_MODEL`. Переменная окружения перекрывает файл.")
        lines.append("3. Для адреса на localhost и 127.0.0.1 ключ не нужен: достаточно адреса и имени модели.")
        lines.append("4. Повторите команду. Без ссылки она продолжит черновик из этой папки.")
    elif next_step == "url":
        lines.append("Передайте ссылку на ролик. Когда черновик уже лежит в inbox, ту же команду можно запустить без ссылки.")
    else:
        lines.append("Повторите команду, когда причина выше будет устранена, либо разложите эфир вручную по `knowledge/FORMAT.md` и запустите `check`, затем `build`.")
    lines.extend(["", "```powershell", command_line(url), "```", ""])
    return "\n".join(lines)


def save_job(inbox: Path, job: dict, stub: str) -> Path:
    inbox.mkdir(parents=True, exist_ok=True)
    video_id = job["video_id"]
    write_text(inbox / f"{video_id}.json", json.dumps(job, ensure_ascii=False, indent=2))
    stub_path = inbox / f"{video_id}.md"
    write_text(stub_path, stub)
    waiting = inbox / "ожидание.md"
    if waiting.exists():
        waiting.unlink()
    LOGGER.info("Заглушка: %s", stub_path)
    return stub_path


def pending_jobs(inbox: Path) -> list[dict]:
    jobs = []
    if not inbox.exists():
        return jobs
    for path in inbox.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if data.get("status") in {"waiting_llm", "failed"} and data.get("video_id"):
            jobs.append(data)
    return sorted(jobs, key=lambda item: int(item.get("episode") or 0))


def prefixes_by_topic(root: Path) -> dict[str, str]:
    found: dict[str, set[str]] = defaultdict(set)
    for card in load_cards(root):
        if card.kind != "topic" or card.path is None:
            continue
        found[card.path.name].add(card.id.split("-")[1])
    result = {}
    for name, prefixes in found.items():
        if len(prefixes) != 1:
            raise ValueError(f"{name}: несколько префиксов {sorted(prefixes)}")
        result[name] = prefixes.pop()
    return result


def catalog(root: Path) -> str:
    lines = []
    for card in load_cards(root):
        if card.status not in LIVE_STATUSES or card.path is None:
            continue
        body = " ".join(card.body.split())
        if len(body) > 180:
            body = body[:180] + "…"
        lines.append(f"{card.id} | {card.path.name} | {card.scope} | {body}")
    return "\n".join(lines)


def messages_for(job: dict, topics: dict[str, str], transcript: str, known: str) -> list[dict[str, str]]:
    topic_lines = "\n".join(f"- {name}: {prefix}" for name, prefix in sorted(topics.items()))
    user = (
        f"Эфир {job['episode']}. {job['title']}\n"
        f"video_id: {job['video_id']}\n"
        f"url: {job['url']}\n\n"
        f"Темы и префиксы ID:\n{topic_lines}\n\n"
        f"Действующие карточки:\n{known}\n\n"
        f"Транскрипт:\n{transcript}"
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def default_llm_complete(settings: LlmSettings, messages: list[dict[str, str]]) -> str:
    url = settings.base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    payload = json.dumps(
        {"model": settings.model, "temperature": 0.2, "messages": messages}
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if settings.api_key:
        headers["Authorization"] = f"Bearer {settings.api_key}"
    request = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    LOGGER.info("Запрос к модели %s", settings.model)
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"модель ответила кодом {error.code}: {detail}") from error
    except urllib.error.URLError as error:
        raise RuntimeError(f"адрес модели недоступен: {error.reason}") from error
    try:
        parsed = json.loads(raw)
        return str(parsed["choices"][0]["message"]["content"])
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as error:
        raise RuntimeError("ответ модели без текста") from error


def parse_model_json(raw: str) -> dict:
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(.*)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("ответ модели не содержит JSON")
        data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("JSON модели должен быть объектом")
    return data


def headings_of(text: str) -> dict[int, str]:
    for line in text.splitlines():
        if line.startswith("## ") and not QUESTION_LINE_RE.match(line):
            raise ValueError(f"лишний заголовок в обзоре: {line}")
    found: dict[int, str] = {}
    for number_raw, timecode in QUESTION_RE.findall(text):
        number = int(number_raw)
        if number in found:
            raise ValueError(f"вопрос {number} повторён")
        timecode_to_seconds(timecode)
        found[number] = timecode
    if not found:
        raise ValueError("в обзоре нет вопросов")
    numbers = sorted(found)
    if numbers != list(range(1, len(numbers) + 1)):
        raise ValueError("вопросы в обзоре должны идти с 1 без пропусков")
    return found


def as_numbers(value, label: str) -> list[int]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{label}: нужен непустой список номеров вопросов")
    numbers = [int(item) for item in value]
    if len(numbers) != len(set(numbers)):
        raise ValueError(f"{label}: номер вопроса повторён")
    return numbers


def require_text(value, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label}: нужна непустая строка")
    if any(line.startswith("## ") for line in value.splitlines()):
        raise ValueError(f"{label}: в тексте карточки нельзя ставить заголовок второго уровня")
    return value.strip()


def validate_plan(root: Path, job: dict, data: dict) -> dict:
    required = {"review_markdown", "no_claim", "add_source", "new_cards", "supersede", "summary", "changelog"}
    missing = sorted(required - set(data))
    if missing:
        raise ValueError(f"в JSON нет полей: {missing}")
    review = data["review_markdown"]
    if not isinstance(review, str) or not review.strip():
        raise ValueError("review_markdown пуст")
    headings = headings_of(review)
    topics = prefixes_by_topic(root)
    cards = load_cards(root)
    live = {card.id: card for card in cards if card.status in LIVE_STATUSES}
    known_ids = {card.id for card in cards}
    no_claim: dict[int, str] = {}
    if not isinstance(data["no_claim"], list):
        raise ValueError("no_claim должен быть списком")
    for item in data["no_claim"]:
        number = int(item["number"])
        reason = str(item.get("reason") or "").strip()
        if number not in headings:
            raise ValueError(f"no_claim ссылается на вопрос {number}, которого нет в обзоре")
        if not reason:
            raise ValueError(f"у вопроса {number} нет причины no_claim")
        if number in no_claim:
            raise ValueError(f"вопрос {number} закрыт дважды")
        no_claim[number] = reason

    claims: dict[int, list[str]] = defaultdict(list)
    add_source = []
    seen_add = set()
    if not isinstance(data["add_source"], list):
        raise ValueError("add_source должен быть списком")
    for item in data["add_source"]:
        card_id = str(item["id"])
        if card_id not in live:
            raise ValueError(f"add_source: нет действующей карточки {card_id}")
        if card_id in seen_add:
            raise ValueError(f"add_source повторяет {card_id}")
        seen_add.add(card_id)
        numbers = as_numbers(item.get("questions"), card_id)
        for number in numbers:
            if number not in headings:
                raise ValueError(f"{card_id}: вопрос {number} нет в обзоре")
            if card_id not in claims[number]:
                claims[number].append(card_id)
        add_source.append({"id": card_id, "questions": numbers})

    new_cards = []
    if not isinstance(data["new_cards"], list):
        raise ValueError("new_cards должен быть списком")
    for item in data["new_cards"]:
        card_id = str(item["id"])
        match = CARD_ID_RE.fullmatch(card_id)
        topic = str(item.get("topic") or "")
        if topic not in topics:
            raise ValueError(f"неизвестная тема {topic}")
        if not match or match.group(1) != topics[topic]:
            raise ValueError(f"{card_id} не подходит теме {topic}")
        if card_id in known_ids:
            raise ValueError(f"карточка {card_id} уже есть")
        known_ids.add(card_id)
        numbers = as_numbers(item.get("questions"), card_id)
        for number in numbers:
            if number not in headings:
                raise ValueError(f"{card_id}: вопрос {number} нет в обзоре")
            claims[number].append(card_id)
        new_cards.append(
            {
                "id": card_id,
                "topic": topic,
                "scope": require_text(item.get("scope"), f"{card_id} scope"),
                "body": require_text(item.get("body"), card_id),
                "questions": numbers,
            }
        )

    supersede = []
    if not isinstance(data["supersede"], list):
        raise ValueError("supersede должен быть списком")
    for item in data["supersede"]:
        card_id = str(item["id"])
        if card_id not in live:
            raise ValueError(f"supersede: нет действующей карточки {card_id}")
        if card_id in seen_add:
            raise ValueError(f"{card_id} нельзя одновременно дополнить источником и заменить")
        numbers = as_numbers(item.get("questions"), card_id)
        for number in numbers:
            if number not in headings:
                raise ValueError(f"{card_id}: вопрос {number} нет в обзоре")
            if card_id not in claims[number]:
                claims[number].append(card_id)
        supersede.append(
            {
                "id": card_id,
                "reason": require_text(item.get("reason"), f"{card_id} reason"),
                "scope": require_text(item.get("scope"), f"{card_id} scope"),
                "body": require_text(item.get("body"), card_id),
                "questions": numbers,
            }
        )

    for number in headings:
        if number in no_claim and claims.get(number):
            raise ValueError(f"вопрос {number} закрыт и как no_claim, и карточкой")
        if number not in no_claim and not claims.get(number):
            raise ValueError(f"вопрос {number} ничем не закрыт")
    summary = str(data.get("summary") or "").strip()
    changelog = str(data.get("changelog") or "").strip()
    if not summary or not changelog:
        raise ValueError("нужны непустые summary и changelog")
    return {
        "review": review.strip(),
        "headings": headings,
        "no_claim": no_claim,
        "claims": claims,
        "add_source": add_source,
        "new_cards": new_cards,
        "supersede": supersede,
        "summary": summary,
        "changelog": changelog,
    }


def yaml_scalar(value: str | None) -> str:
    if not value:
        return "null"
    return json.dumps(value, ensure_ascii=False)


def render_sources(sources) -> str:
    if not sources:
        return "sources: []"
    lines = ["sources:"]
    for source in sources:
        lines.extend(
            [
                f"  - video_id: {source.video_id}",
                f"    episode: {source.episode}",
                f"    question: {source.question}",
                f'    start: "{source.start}"',
            ]
        )
    return "\n".join(lines)


def render_derived(items: list[str]) -> str:
    if not items:
        return "derived_from: []"
    return "derived_from:\n" + "\n".join(f"  - {item}" for item in items)


def render_card_block(
    *,
    card_id: str,
    version: int,
    updated: str,
    status: str,
    claim_type: str,
    author: str,
    scope: str,
    replaces: str | None,
    reason: str | None,
    derived_from: list[str],
    sources,
    body: str,
) -> str:
    yaml_head = "\n".join(
        [
            f"id: {card_id}",
            f"version: {version}",
            f'updated: "{updated}"',
            f"status: {status}",
            f"claim_type: {claim_type}",
            f"author: {yaml_scalar(author)}",
            f"scope: {yaml_scalar(scope)}",
            f"replaces: {yaml_scalar(replaces)}",
            f"reason: {yaml_scalar(reason)}",
            render_derived(derived_from),
            render_sources(sources),
        ]
    )
    return f"## {card_id}\n\n```yaml\n{yaml_head}\n```\n\n{body.strip()}\n"


def replace_live_card(text: str, card_id: str, block: str) -> str:
    pattern = re.compile(
        rf"^## {re.escape(card_id)}\s*\n+```yaml\n.*?\n```\n.*?(?=^## |\Z)",
        re.M | re.S,
    )
    updated, count = pattern.subn(block.rstrip() + "\n\n", text, count=1)
    if count != 1:
        raise ValueError(f"в теме не найдена одна карточка {card_id}")
    if not updated.endswith("\n"):
        updated += "\n"
    return updated


def make_source(job: dict, number: int, start: str):
    from igt_bank.cards import Source

    return Source(
        video_id=job["video_id"],
        episode=int(job["episode"]),
        question=number,
        start=start,
    )


def extend_sources(existing, extra):
    seen = {(source.episode, source.question, source.video_id) for source in existing}
    merged = list(existing)
    for source in extra:
        key = (source.episode, source.question, source.video_id)
        if key in seen:
            continue
        seen.add(key)
        merged.append(source)
    return merged


def compose_review(job: dict, speaker: str, body: str) -> str:
    video_id = job["video_id"]
    header = (
        f"# {job['title']}\n\n"
        f"**Источник:** [YouTube]({job['url']})\n"
        f"**Video ID:** {video_id}\n"
        f"**Спикер:** {speaker}\n\n"
        "> Транскрипт автоматический; возможны искажения терминов и имён. "
        "Это конспект позиции спикера, не клиническое руководство.\n\n"
        f"**Сырой транскрипт:** [transcripts/{video_id}.ru.vtt](../transcripts/{video_id}.ru.vtt)\n\n"
        "---\n\n"
    )
    return header + body.strip() + "\n"


def insert_bullet(text: str, heading: str, bullet: str, before: str | None = None) -> str:
    line = bullet if bullet.startswith("- ") else f"- {bullet}"
    lines = text.splitlines()
    for index, item in enumerate(lines):
        if item.strip() == heading:
            insert_at = index + 1
            if insert_at < len(lines) and lines[insert_at].strip() == "":
                insert_at += 1
            lines.insert(insert_at, line)
            suffix = "\n" if text.endswith("\n") else ""
            return "\n".join(lines) + suffix
    block = [heading, "", line, ""]
    if before:
        for index, item in enumerate(lines):
            if item.strip() == before:
                lines = lines[:index] + block + lines[index:]
                suffix = "\n" if text.endswith("\n") else ""
                return "\n".join(lines) + suffix
    for index, item in enumerate(lines):
        if item.startswith("## "):
            lines = lines[:index] + block + lines[index:]
            suffix = "\n" if text.endswith("\n") else ""
            return "\n".join(lines) + suffix
    suffix = "\n" if text.endswith("\n") else ""
    return text + ("\n" if text and not text.endswith("\n") else "") + "\n".join(block) + suffix


def append_coverage(path: Path, episode: int, video_id: str, headings: dict[int, str], claims, no_claim) -> None:
    questions = []
    for number in sorted(headings):
        if number in no_claim:
            questions.append({"number": number, "disposition": "no_claim", "reason": no_claim[number]})
        else:
            questions.append({"number": number, "claims": list(claims[number])})
    data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(data, dict):
        data = {}
    episodes = data.setdefault("episodes", [])
    episodes.append({"episode": episode, "video_id": video_id, "questions": questions})
    write_text(path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))


def apply_plan(root: Path, playlist_dir: Path, job: dict, plan: dict, today: date, speaker: str, snap: Snapshot) -> None:
    cards = {card.id: card for card in load_cards(root) if card.status in LIVE_STATUSES}
    headings = plan["headings"]
    updated = today.isoformat()

    for item in plan["supersede"]:
        card = cards[item["id"]]
        history = root / "knowledge" / "history" / f"{card.id}.v{card.version}.md"
        snap.keep(history)
        snap.keep(card.path)
        old_block = render_card_block(
            card_id=card.id,
            version=card.version,
            updated=card.updated,
            status="superseded",
            claim_type=card.claim_type,
            author=card.author,
            scope=card.scope,
            replaces=card.replaces,
            reason=item["reason"],
            derived_from=card.derived_from,
            sources=card.sources,
            body=card.body,
        )
        write_text(history, f"# {card.id}, версия {card.version}\n\n{old_block}")
        extra = [make_source(job, number, headings[number]) for number in item["questions"]]
        new_block = render_card_block(
            card_id=card.id,
            version=card.version + 1,
            updated=updated,
            status="active",
            claim_type=card.claim_type,
            author=card.author,
            scope=item["scope"],
            replaces=f"{card.id}@{card.version}",
            reason=None,
            derived_from=card.derived_from,
            sources=extend_sources(card.sources, extra),
            body=item["body"],
        )
        text = card.path.read_text(encoding="utf-8")
        card.path.write_text(replace_live_card(text, card.id, new_block), encoding="utf-8", newline="")

    for item in plan["add_source"]:
        card = cards[item["id"]]
        snap.keep(card.path)
        extra = [make_source(job, number, headings[number]) for number in item["questions"]]
        block = render_card_block(
            card_id=card.id,
            version=card.version,
            updated=card.updated,
            status=card.status,
            claim_type=card.claim_type,
            author=card.author,
            scope=card.scope,
            replaces=card.replaces,
            reason=card.reason,
            derived_from=card.derived_from,
            sources=extend_sources(card.sources, extra),
            body=card.body,
        )
        text = card.path.read_text(encoding="utf-8")
        card.path.write_text(replace_live_card(text, card.id, block), encoding="utf-8", newline="")

    for item in plan["new_cards"]:
        path = root / "knowledge" / "topics" / item["topic"]
        snap.keep(path)
        sources = [make_source(job, number, headings[number]) for number in item["questions"]]
        block = render_card_block(
            card_id=item["id"],
            version=1,
            updated=updated,
            status="active",
            claim_type="speaker",
            author=AUTHOR,
            scope=item["scope"],
            replaces=None,
            reason=None,
            derived_from=[],
            sources=sources,
            body=item["body"],
        )
        text = path.read_text(encoding="utf-8")
        if not text.endswith("\n"):
            text += "\n"
        path.write_text(text + "\n" + block, encoding="utf-8", newline="")

    review_path = playlist_dir / "reviews" / f"эфир-{int(job['episode']):02d}.md"
    snap.keep(review_path)
    write_text(review_path, compose_review(job, speaker, plan["review"]))

    coverage = root / "knowledge" / "coverage.yaml"
    snap.keep(coverage)
    append_coverage(
        coverage,
        int(job["episode"]),
        job["video_id"],
        headings,
        plan["claims"],
        plan["no_claim"],
    )

    summary_path = root / "knowledge" / "summary.md"
    if summary_path.exists():
        snap.keep(summary_path)
        summary = summary_path.read_text(encoding="utf-8")
        summary = insert_bullet(
            summary,
            f"## Обновление от {today.strftime('%d.%m.%Y')}",
            plan["summary"],
            before="## Как читать карточки",
        )
        summary_path.write_text(summary, encoding="utf-8", newline="")

    changelog_path = root / "knowledge" / "changelog.md"
    if changelog_path.exists():
        snap.keep(changelog_path)
        changelog = insert_bullet(
            changelog_path.read_text(encoding="utf-8"),
            f"## {updated}",
            plan["changelog"],
        )
        changelog_path.write_text(changelog, encoding="utf-8", newline="")

    registry_path = root / "registry.json"
    snap.keep(registry_path)
    registry = load_registry(root)
    playlist = registry["channels"][job["channel"]]["playlists"][job["playlist"]]
    videos = playlist.setdefault("videos", [])
    if not any(item.get("video_id") == job["video_id"] for item in videos):
        videos.append(
            {
                "episode": int(job["episode"]),
                "video_id": job["video_id"],
                "title": job["title"],
                "url": job["url"],
                "review": f"reviews/эфир-{int(job['episode']):02d}.md",
            }
        )
    write_text(registry_path, json.dumps(registry, ensure_ascii=False, indent=2))

    transcript_src = playlist_dir / "inbox" / f"{job['video_id']}.ru.vtt"
    transcript_dst = playlist_dir / "transcripts" / f"{job['video_id']}.ru.vtt"
    snap.keep(transcript_dst)
    if transcript_src.exists():
        transcript_dst.parent.mkdir(parents=True, exist_ok=True)
        transcript_dst.write_bytes(transcript_src.read_bytes())
    elif not transcript_dst.exists():
        raise ValueError("нет файла русских субтитров")

    if summary_path.exists():
        episode_count, question_count = 0, 0
        for video in playlist_videos(root, job["channel"], job["playlist"]):
            episode_count += 1
            question_count += len(review_questions(video.review_path))
        summary = summary_path.read_text(encoding="utf-8")
        summary = re.sub(
            r"\*\*Архив:\*\* \d+ эфиров, \d+ вопросов",
            f"**Архив:** {episode_count} эфиров, {question_count} вопросов",
            summary,
            count=1,
        )
        summary_path.write_text(summary, encoding="utf-8", newline="")

    meta_path = playlist_dir / "meta.json"
    if meta_path.exists():
        snap.keep(meta_path)
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        episode_count = len(playlist_videos(root, job["channel"], job["playlist"]))
        question_count = sum(
            len(review_questions(video.review_path))
            for video in playlist_videos(root, job["channel"], job["playlist"])
        )
        meta["episodes_count"] = episode_count
        meta["total_questions"] = question_count
        meta["last_updated"] = updated
        write_text(meta_path, json.dumps(meta, ensure_ascii=False, indent=2))


def snapshot_bank(root: Path, playlist_dir: Path) -> Snapshot:
    snap = Snapshot(files={})
    for relative in (
        "registry.json",
        "knowledge/coverage.yaml",
        "knowledge/summary.md",
        "knowledge/changelog.md",
        "igt-current.md",
    ):
        snap.keep(root / relative)
    for folder in ("topics", "history"):
        for path in (root / "knowledge" / folder).glob("*.md"):
            snap.keep(path)
    snap.keep(playlist_dir / "meta.json")
    return snap


def cleanup_inbox(inbox: Path, video_id: str) -> None:
    for name in (f"{video_id}.md", f"{video_id}.json", f"{video_id}.model.txt", f"{video_id}.ru.vtt"):
        path = inbox / name
        if path.exists():
            path.unlink()


def finish_with_model(
    root: Path,
    playlist_dir: Path,
    job: dict,
    settings: LlmSettings,
    today: date,
    speaker: str,
    llm_complete,
) -> int:
    inbox = playlist_dir / "inbox"
    transcript_path = inbox / f"{job['video_id']}.ru.vtt"
    if not transcript_path.exists():
        transcript_path = playlist_dir / "transcripts" / f"{job['video_id']}.ru.vtt"
    raw_transcript = transcript_path.read_text(encoding="utf-8")
    prepared = transcript_for_model(raw_transcript)
    if len(prepared) > MAX_TRANSCRIPT:
        job["status"] = "failed"
        save_job(
            inbox,
            job,
            render_stub(
                title=f"Транскрипт слишком длинный: эфир {job['episode']}",
                url=job["url"],
                video_id=job["video_id"],
                transcript=str(transcript_path),
                missing=[],
                detail=f"Для одного запроса подготовлено {len(prepared)} знаков при пределе {MAX_TRANSCRIPT}.",
                restored=False,
                next_step="retry",
            ),
        )
        LOGGER.error("Транскрипт эфира %s длиннее предела одного запроса", job["episode"])
        return 1
    LOGGER.info("Транскрипт для модели, знаков: %s", len(prepared))
    topics = prefixes_by_topic(root)
    messages = messages_for(job, topics, prepared, catalog(root))
    raw = ""
    try:
        raw = llm_complete(settings, messages)
        plan = validate_plan(root, job, parse_model_json(raw))
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError, KeyError, TypeError) as error:
        job["status"] = "failed"
        write_text(inbox / f"{job['video_id']}.model.txt", raw)
        save_job(
            inbox,
            job,
            render_stub(
                title=f"Ответ модели не принят: эфир {job['episode']}",
                url=job["url"],
                video_id=job["video_id"],
                transcript=str(transcript_path),
                missing=[],
                detail=str(error),
                restored=False,
                next_step="retry",
            ),
        )
        LOGGER.error("Ответ модели не принят: %s", error)
        return 1

    snap = snapshot_bank(root, playlist_dir)
    errors: list[str] = []
    try:
        apply_plan(root, playlist_dir, job, plan, today, speaker, snap)
        errors = check_bank(root)
        if errors:
            raise RuntimeError("проверка базы не пройдена")
        build_current(root)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        snap.restore()
        job["status"] = "failed"
        detail = str(error)
        if errors:
            detail = detail + "\n" + "\n".join(errors)
        save_job(
            inbox,
            job,
            render_stub(
                title=f"База не изменена: эфир {job['episode']}",
                url=job["url"],
                video_id=job["video_id"],
                transcript=str(transcript_path),
                missing=[],
                detail=detail,
                restored=True,
                next_step="retry",
            ),
        )
        LOGGER.error("Обогащение остановлено, база восстановлена: %s", error)
        return 1

    cleanup_inbox(inbox, job["video_id"])
    LOGGER.info(
        "Эфир %s записан: новых карточек %s, источников %s, замен %s",
        job["episode"],
        len(plan["new_cards"]),
        len(plan["add_source"]),
        len(plan["supersede"]),
    )
    return 0


def ensure_transcript(job: dict, playlist_dir: Path, downloader) -> Path | None:
    inbox = playlist_dir / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    dest = inbox / f"{job['video_id']}.ru.vtt"
    final = playlist_dir / "transcripts" / f"{job['video_id']}.ru.vtt"
    if dest.exists() and dest.stat().st_size > 0:
        LOGGER.info("Субтитры уже лежат в inbox: %s", dest.name)
        return dest
    if final.exists() and final.stat().st_size > 0:
        LOGGER.info("Субтитры уже лежат в архиве: %s", final.name)
        return final
    workdir = inbox / job["video_id"]
    LOGGER.info("Загрузка русских субтитров %s", job["video_id"])
    if not downloader(job["video_id"], dest, workdir):
        return None
    if not dest.exists() or dest.stat().st_size == 0:
        return None
    return dest


def enrich(
    root: Path,
    *,
    url: str | None = None,
    channel: str | None = None,
    playlist: str | None = None,
    environ: Mapping[str, str] | None = None,
    downloader=None,
    title_fetcher=None,
    llm_complete=None,
    today: date | None = None,
) -> int:
    root = root.resolve()
    today = today or date.today()
    env = environ if environ is not None else __import__("os").environ
    downloader = downloader or default_download
    title_fetcher = title_fetcher or default_title
    llm_complete = llm_complete or default_llm_complete
    if url is not None and not str(url).strip():
        url = None
    try:
        channel_slug, playlist_slug, _playlist_data, registry = chosen_playlist(root, channel, playlist)
    except (OSError, json.JSONDecodeError, ValueError) as error:
        LOGGER.error("Плейлист не выбран: %s", error)
        return 1
    playlist_dir = resolve_inside(root, _playlist_data["path"])
    speaker = str(registry.get("speaker") or AUTHOR)
    inbox = playlist_dir / "inbox"
    videos = playlist_videos(root, channel_slug, playlist_slug)

    if url:
        try:
            video_id = parse_video_url(url)
        except ValueError as error:
            LOGGER.error("Ссылка отклонена: %s", error)
            return 1
        url = canonical_url(video_id)
        existing = next((video for video in videos if video.video_id == video_id), None)
        if (
            existing is not None
            and existing.review_path.exists()
            and existing.review_path.stat().st_size > 0
            and existing.transcript_path.exists()
        ):
            LOGGER.info("Эфир %s уже в базе: %s", existing.episode, video_id)
            return 0
        stored = next((item for item in pending_jobs(inbox) if item.get("video_id") == video_id), None)
        if existing is not None:
            job = {
                "video_id": video_id,
                "url": existing.url or url,
                "episode": existing.episode,
                "title": existing.title,
                "channel": channel_slug,
                "playlist": playlist_slug,
                "status": "waiting_llm",
            }
        elif stored is not None:
            job = stored
            job["url"] = url
        else:
            episode = next_episode(root, playlist_dir, videos)
            job = {
                "video_id": video_id,
                "url": url,
                "episode": episode,
                "title": title_fetcher(url, episode),
                "channel": channel_slug,
                "playlist": playlist_slug,
                "status": "waiting_llm",
            }
    else:
        pending = pending_jobs(inbox)
        if not pending:
            inbox.mkdir(parents=True, exist_ok=True)
            stub_path = inbox / "ожидание.md"
            write_text(
                stub_path,
                render_stub(
                    title="Нет выпуска для обогащения",
                    url=None,
                    video_id=None,
                    transcript=None,
                    missing=[],
                    detail=(
                        "Передайте ссылку на ролик YouTube. "
                        "Команда без ссылки продолжит уже сохранённый черновик, когда он появится."
                    ),
                    restored=False,
                    next_step="url",
                ),
            )
            LOGGER.info("Нет черновика. Заглушка: %s", stub_path)
            return 0
        job = pending[0]
        if len(pending) > 1:
            LOGGER.info("В очереди ещё черновиков: %s", len(pending) - 1)
        url = job.get("url")

    transcript = ensure_transcript(job, playlist_dir, downloader)
    if transcript is None:
        job["status"] = "failed"
        save_job(
            inbox,
            job,
            render_stub(
                title=f"Субтитры не скачаны: эфир {job['episode']}",
                url=job.get("url"),
                video_id=job["video_id"],
                transcript=None,
                missing=[],
                detail=(
                    "Русские субтитры не получены. Нужны пакеты yt-dlp и youtube-transcript-api. "
                    "Повторите команду после установки. Пустой ответ уже лежащий файл не затирает."
                ),
                restored=False,
                next_step="retry",
            ),
        )
        LOGGER.error("Субтитры для %s не получены", job["video_id"])
        return 1

    settings = load_settings(root, env)
    missing = settings.missing()
    if missing:
        job["status"] = "waiting_llm"
        save_job(
            inbox,
            job,
            render_stub(
                title=f"Ожидается модель: эфир {job['episode']}",
                url=job.get("url"),
                video_id=job["video_id"],
                transcript=str(transcript),
                missing=missing,
                detail="Субтитры сохранены. Карточки будут записаны после настройки модели.",
                restored=False,
                next_step="keys",
            ),
        )
        LOGGER.info("Модель не настроена, не хватает: %s", ", ".join(missing))
        return 0

    LOGGER.info("Адрес модели задан, имя модели задано, ключ %s", "задан" if settings.api_key else "не требуется")
    return finish_with_model(root, playlist_dir, job, settings, today, speaker, llm_complete)
