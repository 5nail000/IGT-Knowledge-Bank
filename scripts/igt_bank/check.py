"""Проверки карточек, покрытия вопросов и границ проекта."""
from __future__ import annotations

import re
from pathlib import Path

import yaml

from igt_bank.cards import LIVE_STATUSES, STATUSES, CLAIM_TYPES, load_cards, timecode_to_seconds
from igt_bank.logging_setup import get_logger
from igt_bank.paths import resolve_inside
from igt_bank.registry import iter_videos, load_registry

LOGGER = get_logger()
QUESTION_RE = re.compile(r"^## (\d+)\. \[([^\]]+)\]", re.M)
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def review_questions(path: Path) -> dict[int, str]:
    found: dict[int, str] = {}
    for number, timecode in QUESTION_RE.findall(path.read_text(encoding="utf-8")):
        found[int(number)] = timecode
    return found


def check_bank(root: Path) -> list[str]:
    errors: list[str] = []
    try:
        registry = load_registry(root)
        videos = iter_videos(root, registry)
    except Exception as error:
        return [f"реестр: {error}"]

    by_episode = {video.episode: video for video in videos}
    if len(by_episode) != len(videos):
        errors.append("в реестре повторяется номер эфира")
    questions: dict[int, dict[int, str]] = {}
    for video in videos:
        if not video.review_path.exists():
            errors.append(f"нет обзора эфира {video.episode}: {video.review}")
            continue
        if not video.transcript_path.exists():
            errors.append(f"нет русского транскрипта эфира {video.episode}")
        questions[video.episode] = review_questions(video.review_path)

    coverage_path = root / "knowledge" / "coverage.yaml"
    try:
        coverage = yaml.safe_load(coverage_path.read_text(encoding="utf-8"))
    except Exception as error:
        return errors + [f"coverage.yaml: {error}"]

    covered: dict[tuple[int, int], dict] = {}
    for episode in coverage.get("episodes", []):
        number = int(episode["episode"])
        video = by_episode.get(number)
        if video is None:
            errors.append(f"coverage ссылается на неизвестный эфир {number}")
            continue
        if episode.get("video_id") != video.video_id:
            errors.append(f"coverage: video_id эфира {number} не совпадает с реестром")
        for question in episode.get("questions", []):
            key = (number, int(question["number"]))
            if key in covered:
                errors.append(f"вопрос {number}.{key[1]} указан в coverage дважды")
            covered[key] = question

    expected = {
        (episode, number)
        for episode, items in questions.items()
        for number in items
    }
    if expected != set(covered):
        missing = sorted(expected - set(covered))
        extra = sorted(set(covered) - expected)
        if missing:
            errors.append(f"вопросы без coverage: {missing[:8]}")
        if extra:
            errors.append(f"coverage содержит лишние вопросы: {extra[:8]}")
    if len(videos) == 11 and len(expected) != 157:
        errors.append(f"в обзорах {len(expected)} вопросов, ожидается 157")

    try:
        cards = load_cards(root)
    except Exception as error:
        return errors + [f"карточки: {error}"]

    seen_versions: set[tuple[str, int]] = set()
    live_ids: set[str] = set()
    by_ref: dict[str, object] = {}
    for card in cards:
        if card.kind == "history":
            expected_name = f"{card.id}.v{card.version}.md"
            if card.path is not None and card.path.name != expected_name:
                errors.append(f"{card.version_ref}: файл истории должен называться {expected_name}")
            if card.status in LIVE_STATUSES:
                errors.append(f"{card.version_ref}: действующий статус лежит в history")
        elif card.status not in LIVE_STATUSES:
            errors.append(f"{card.version_ref}: статус {card.status} хранится только в history")
        if card.status not in STATUSES:
            errors.append(f"{card.version_ref}: неизвестный status")
        if card.claim_type not in CLAIM_TYPES:
            errors.append(f"{card.version_ref}: неизвестный claim_type")
        if not DATE_RE.fullmatch(card.updated):
            errors.append(f"{card.version_ref}: дата updated не в формате ГГГГ-ММ-ДД")
        if not card.body:
            errors.append(f"{card.version_ref}: пустой текст")
        if (card.id, card.version) in seen_versions:
            errors.append(f"повторяется версия {card.version_ref}")
        seen_versions.add((card.id, card.version))
        by_ref[card.version_ref] = card
        if card.status in LIVE_STATUSES:
            if card.id in live_ids:
                errors.append(f"две действующие карточки с ID {card.id}")
            live_ids.add(card.id)
        if card.status in {"superseded", "withdrawn"} and not card.reason:
            errors.append(f"{card.version_ref}: для снятой формулировки нужна reason")
        if card.claim_type == "speaker" and not card.sources:
            errors.append(f"{card.version_ref}: у позиции спикера нет источника")
        if card.claim_type == "editorial" and not card.derived_from:
            errors.append(f"{card.version_ref}: редакционной карточке нужен derived_from")
        known_refs = {f"{item.id}@{item.version}" for item in cards}
        if card.replaces and card.replaces not in known_refs:
            errors.append(f"{card.version_ref}: replaces указывает на отсутствующую {card.replaces}")
        for source in card.sources:
            video = next((item for item in videos if item.video_id == source.video_id), None)
            if video is None:
                errors.append(f"{card.version_ref}: неизвестное видео {source.video_id}")
                continue
            if video.episode != source.episode:
                errors.append(f"{card.version_ref}: эфир {source.episode} не совпадает с {source.video_id}")
            heading = questions.get(source.episode, {}).get(source.question)
            if heading is None:
                errors.append(f"{card.version_ref}: нет вопроса {source.episode}.{source.question}")
            elif heading != source.start:
                errors.append(
                    f"{card.version_ref}: таймкод {source.start} не совпадает с обзором ({heading})"
                )
            else:
                try:
                    timecode_to_seconds(source.start)
                except ValueError as error:
                    errors.append(f"{card.version_ref}: {error}")

    superseded = {card.version_ref for card in cards if card.status == "superseded"}
    replaced = {card.replaces for card in cards if card.replaces}
    for ref in sorted(superseded - replaced):
        errors.append(f"{ref}: заменённая версия никуда не подключена через replaces")

    for card in cards:
        if card.replaces:
            previous = next((item for item in cards if item.version_ref == card.replaces), None)
            if previous is not None:
                if previous.id != card.id or previous.version >= card.version:
                    errors.append(f"{card.version_ref}: replaces должен указывать на раннюю версию того же ID")
                if previous.status != "superseded":
                    errors.append(f"{card.replaces}: заменённая версия должна иметь status superseded")
        for parent in card.derived_from:
            if parent not in live_ids and parent not in {item.id for item in cards}:
                errors.append(f"{card.version_ref}: derived_from не найден: {parent}")

    claim_ids = {card.id for card in cards}
    linked: dict[str, set[tuple[int, int]]] = {card.id: set() for card in cards if card.status in LIVE_STATUSES}
    for key, question in covered.items():
        disposition = question.get("disposition")
        claims = question.get("claims") or []
        if disposition == "no_claim":
            if claims:
                errors.append(f"вопрос {key[0]}.{key[1]} закрыт и как no_claim, и карточками")
            if not str(question.get("reason", "")).strip():
                errors.append(f"вопрос {key[0]}.{key[1]}: у no_claim нет reason")
            continue
        if not claims:
            errors.append(f"вопрос {key[0]}.{key[1]} не связан с карточкой")
            continue
        for claim_id in claims:
            if claim_id not in claim_ids:
                errors.append(f"вопрос {key[0]}.{key[1]} ссылается на отсутствующую {claim_id}")
            elif claim_id not in linked:
                errors.append(f"вопрос {key[0]}.{key[1]} ссылается на недействующую {claim_id}")
            else:
                linked[claim_id].add(key)

    for card in cards:
        if card.status not in LIVE_STATUSES or card.claim_type != "speaker":
            continue
        for source in card.sources:
            key = (source.episode, source.question)
            question = covered.get(key)
            claims = (question or {}).get("claims") or []
            if card.id not in claims:
                errors.append(f"{card.version_ref}: источник {source.episode}.{source.question} не возвращает этот ID")

    try:
        resolve_inside(root, "channels/oxytera/kruglyy-stol-igt")
    except ValueError as error:
        errors.append(str(error))

    if errors:
        LOGGER.error("Проверка не пройдена, замечаний: %s", len(errors))
        for error in errors:
            LOGGER.error("%s", error)
    else:
        LOGGER.info(
            "Проверка пройдена: эфиров %s, вопросов %s, действующих карточек %s",
            len(videos),
            len(expected),
            len(live_ids),
        )
    return errors
