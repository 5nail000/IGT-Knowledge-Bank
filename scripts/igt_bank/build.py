"""Сборка актуального файла для нового чата."""
from __future__ import annotations

from pathlib import Path

from igt_bank.cards import load_cards, timecode_to_seconds
from igt_bank.check import check_bank
from igt_bank.logging_setup import get_logger
from igt_bank.registry import iter_videos

LOGGER = get_logger()
OUTPUT_NAME = "igt-current.md"

RULES = """\
# IGT-Knowledge-Bank — действующие знания

Этот файл собран только из действующих карточек. История замен, журнал, архивные обзоры и сырые транскрипты сюда не входят.

## Как отвечать

- Опирайся на карточки ниже и отвечай по-русски.
- У каждого вывода указывай ID карточки, номер эфира и таймкод.
- `claim_type: speaker` — позиция Е. Егорова, а не установленный медицинский факт.
- Если тезис расходится с общепринятыми или более надёжными независимыми данными, отдельно назови расхождение и независимый источник. Это правило действует, пока в вопросе прямо не сказано его не применять.
- Раздел «Открытые расхождения» не разрешает выбирать одну сторону и выдавать её за вывод базы.
- Раздел «Требует проверки» нельзя превращать в рекомендацию или числовую норму.
- Редакционная карточка не цитируется как слова спикера.
- Не добавляй отозванные и заменённые формулировки, даже если они знакомы по прежним конспектам. Их отсутствие в этом файле намеренное.
- Это конспект мнений из эфиров, а не клиническое руководство и не назначение лечения.
- Если файла или нужной карточки нет, не восстанавливай базу по памяти.
"""


def _source_line(source, urls: dict[str, str]) -> str:
    seconds = timecode_to_seconds(source.start)
    url = urls.get(source.video_id, "")
    link = f"{url}&t={seconds}s" if url else source.video_id
    return f"- эфир {source.episode}, вопрос {source.question}, {source.start}: {link}"


def _render_card(card, urls: dict[str, str]) -> str:
    lines = [
        f"## {card.id}",
        "",
        f"- Версия: {card.version}",
        f"- Записано в базе: {card.updated}",
        f"- Статус: {card.status}",
        f"- Тип: {card.claim_type}",
        f"- Автор: {card.author}",
        f"- Границы: {card.scope}",
    ]
    if card.replaces:
        lines.append(f"- Заменяет: {card.replaces}")
    if card.derived_from:
        lines.append(f"- Опирается на карточки: {', '.join(card.derived_from)}")
    lines.append("")
    if card.claim_type == "editorial":
        lines.append("Редакционная граница базы, не цитата спикера.")
        lines.append("")
    lines.append(card.body)
    lines.append("")
    if card.sources:
        lines.append("Источники:")
        lines.extend(_source_line(source, urls) for source in card.sources)
        lines.append("")
    return "\n".join(lines)


def render_current(root: Path) -> str:
    videos = iter_videos(root)
    urls = {video.video_id: video.url for video in videos}
    cards = [card for card in load_cards(root) if card.status in {"active", "disputed", "under_review"}]
    active = [card for card in cards if card.status == "active"]
    disputed = [card for card in cards if card.status == "disputed"]
    review = [card for card in cards if card.status == "under_review"]
    parts = [RULES, "## Действующие тезисы", ""]
    parts.extend(_render_card(card, urls) for card in active)
    parts.extend(["## Открытые расхождения", ""])
    if disputed:
        parts.append("Ниже собраны позиции, между которыми база не выбирает победителя.")
        parts.append("")
        parts.extend(_render_card(card, urls) for card in disputed)
    else:
        parts.append("Открытых расхождений между действующими карточками нет.")
        parts.append("")
    parts.extend(["## Требует проверки", ""])
    if review:
        parts.append("Фрагменты ниже не используются как норма или рекомендация.")
        parts.append("")
        parts.extend(_render_card(card, urls) for card in review)
    else:
        parts.append("Карточек, ожидающих прояснения источника, нет.")
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def build_current(root: Path) -> Path:
    errors = check_bank(root)
    destination = root / OUTPUT_NAME
    if errors:
        LOGGER.error("Сборка остановлена, прежний %s не заменён", OUTPUT_NAME)
        raise RuntimeError("проверка базы не пройдена")
    payload = render_current(root)
    temporary = root / ".incoming" / OUTPUT_NAME
    temporary.parent.mkdir(parents=True, exist_ok=True)
    temporary.write_text(payload, encoding="utf-8", newline="\n")
    temporary.replace(destination)
    LOGGER.info("Собран %s, символов: %s", OUTPUT_NAME, len(payload))
    return destination
