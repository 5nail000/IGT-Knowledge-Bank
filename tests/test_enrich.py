"""Обогащение: заглушка без ключа и запись, когда ответ модели задан подставкой."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from igt_bank.enrich import enrich, load_settings, parse_video_url
from igt_bank.logging_setup import configure_logging


def _card(card_id: str, body: str, *, version=1, status="active", replaces="null", reason="null") -> str:
    reason_yaml = "null" if reason == "null" else f'"{reason}"'
    replaces_yaml = "null" if replaces == "null" else f'"{replaces}"'
    return f"""## {card_id}

```yaml
id: {card_id}
version: {version}
updated: "2026-12-15"
status: {status}
claim_type: speaker
author: "Е. Егоров"
scope: "Тестовая карточка"
replaces: {replaces_yaml}
reason: {reason_yaml}
derived_from: []
sources:
  - video_id: abcdefghijk
    episode: 1
    question: 1
    start: "00:10"
```

{body}
"""


def write_vtt(video_id: str, dest: Path, workdir: Path) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(
        "WEBVTT\n\n1\n00:00:12.000 --> 00:00:14.000\nновый тезис\n",
        encoding="utf-8",
    )
    return False if video_id == "failvideo01" else True


class EnrichTests(unittest.TestCase):
    def setUp(self):
        configure_logging()
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.today = date(2026, 12, 16)
        self._write_mini_bank()

    def tearDown(self):
        self.temp.cleanup()

    def _write_mini_bank(self):
        playlist = self.root / "channels" / "demo" / "talk"
        (playlist / "reviews").mkdir(parents=True)
        (playlist / "transcripts").mkdir()
        (self.root / "knowledge" / "topics").mkdir(parents=True)
        (self.root / "knowledge" / "history").mkdir()
        (playlist / "reviews" / "one.md").write_text(
            "# Демо\n\n## 1. [00:10] Короткий вопрос?\n",
            encoding="utf-8",
        )
        (playlist / "transcripts" / "abcdefghijk.ru.vtt").write_text("WEBVTT\n", encoding="utf-8")
        registry = {
            "project": "mini",
            "speaker": "Е. Егоров (Берлин)",
            "channels": {
                "demo": {
                    "playlists": {
                        "talk": {
                            "path": "channels/demo/talk",
                            "videos": [
                                {
                                    "episode": 1,
                                    "video_id": "abcdefghijk",
                                    "title": "Демо",
                                    "url": "https://www.youtube.com/watch?v=abcdefghijk",
                                    "review": "reviews/one.md",
                                }
                            ],
                        }
                    }
                }
            },
        }
        (self.root / "registry.json").write_text(
            json.dumps(registry, ensure_ascii=False),
            encoding="utf-8",
        )
        (self.root / "knowledge" / "coverage.yaml").write_text(
            "episodes:\n  - episode: 1\n    video_id: abcdefghijk\n    questions:\n"
            "      - number: 1\n        claims: [IGT-TEST-002]\n",
            encoding="utf-8",
        )
        (self.root / "knowledge" / "topics" / "01-test.md").write_text(
            _card(
                "IGT-TEST-002",
                "Действующая формулировка тестового тезиса.",
                version=2,
                replaces="IGT-TEST-002@1",
            ),
            encoding="utf-8",
        )
        (self.root / "knowledge" / "history" / "IGT-TEST-002.v1.md").write_text(
            _card(
                "IGT-TEST-002",
                "Старая формулировка, которой не должно быть в сборке.",
                status="superseded",
                reason="Её заменила версия 2.",
            ),
            encoding="utf-8",
        )
        (self.root / "knowledge" / "summary.md").write_text(
            "# Сводка\n\n**Архив:** 1 эфиров, 1 вопросов\n\n## Как читать карточки\n\nТекст.\n",
            encoding="utf-8",
        )
        (self.root / "knowledge" / "changelog.md").write_text(
            "# Журнал\n\n## 2026-12-15\n\n- Первый перенос.\n",
            encoding="utf-8",
        )
        (playlist / "meta.json").write_text(
            json.dumps({"episodes_count": 1, "total_questions": 1, "last_updated": "2026-12-15"}),
            encoding="utf-8",
        )

    def _enrich(self, url, environ, llm=None, title="Тестовый эфир"):
        return enrich(
            self.root,
            url=url,
            environ=environ,
            downloader=write_vtt,
            title_fetcher=lambda _url, _episode: title,
            llm_complete=llm,
            today=self.today,
        )

    def test_without_url_writes_waiting_note(self):
        code = enrich(self.root, environ={}, downloader=write_vtt, today=self.today)
        self.assertEqual(code, 0)
        note = (self.root / "channels" / "demo" / "talk" / "inbox" / "ожидание.md").read_text(encoding="utf-8")
        self.assertIn("ссылку", note)
        self.assertIn("enrich", note)
        registry = (self.root / "registry.json").read_text(encoding="utf-8")
        self.assertNotIn("newvideo123", registry)

    def test_url_without_llm_settings_keeps_bank_and_explains_keys(self):
        before = (self.root / "registry.json").read_bytes()
        code = self._enrich("https://youtu.be/newvideo123", {})
        self.assertEqual(code, 0)
        self.assertEqual((self.root / "registry.json").read_bytes(), before)
        stub = (self.root / "channels" / "demo" / "talk" / "inbox" / "newvideo123.md").read_text(encoding="utf-8")
        self.assertIn("IGT_LLM_BASE_URL", stub)
        self.assertIn("IGT_LLM_API_KEY", stub)
        self.assertIn("llm.local.json", stub)
        self.assertIn("newvideo123", stub)
        self.assertTrue((self.root / "channels" / "demo" / "talk" / "inbox" / "newvideo123.ru.vtt").exists())
        self.assertFalse((self.root / "channels" / "demo" / "talk" / "inbox" / "ожидание.md").exists())

    def test_public_address_without_key_does_not_call_model(self):
        def boom(_settings, _messages):
            raise AssertionError("модель не должна вызываться")

        code = self._enrich(
            "https://www.youtube.com/watch?v=newvideo123",
            {"IGT_LLM_BASE_URL": "https://example.com/v1", "IGT_LLM_MODEL": "demo"},
            llm=boom,
        )
        self.assertEqual(code, 0)
        stub = (self.root / "channels" / "demo" / "talk" / "inbox" / "newvideo123.md").read_text(encoding="utf-8")
        self.assertIn("IGT_LLM_API_KEY", stub)

    def test_localhost_settings_do_not_require_a_key(self):
        settings = load_settings(
            self.root,
            {"IGT_LLM_BASE_URL": "http://127.0.0.1:11434/v1", "IGT_LLM_MODEL": "llama"},
        )
        self.assertEqual(settings.missing(), [])
        self.assertEqual(parse_video_url("https://www.youtube.com/watch?v=newvideo123"), "newvideo123")

    def test_model_answer_adds_source_and_rebuilds_current_file(self):
        def llm_ok(_settings, _messages):
            return json.dumps(
                {
                    "review_markdown": (
                        "## 1. [00:12] Что нового?\n\nТезис уже есть.\n\n"
                        "## 2. [01:00] Где купить?\n\nНет метода.\n"
                    ),
                    "no_claim": [{"number": 2, "reason": "Вопрос о покупке, методического тезиса нет."}],
                    "add_source": [{"id": "IGT-TEST-002", "questions": [1]}],
                    "new_cards": [],
                    "supersede": [],
                    "summary": "Эфир 2 добавляет источник к IGT-TEST-002.",
                    "changelog": "Эфир 2 повторяет тестовый тезис и не заменяет его.",
                },
                ensure_ascii=False,
            )

        code = self._enrich(
            "https://www.youtube.com/watch?v=newvideo123",
            {"IGT_LLM_BASE_URL": "http://127.0.0.1:11434/v1", "IGT_LLM_MODEL": "llama"},
            llm=llm_ok,
        )
        self.assertEqual(code, 0)
        registry = json.loads((self.root / "registry.json").read_text(encoding="utf-8"))
        videos = registry["channels"]["demo"]["playlists"]["talk"]["videos"]
        self.assertEqual(videos[-1]["video_id"], "newvideo123")
        self.assertEqual(videos[-1]["episode"], 2)
        topic = (self.root / "knowledge" / "topics" / "01-test.md").read_text(encoding="utf-8")
        self.assertIn('start: "00:12"', topic)
        current = (self.root / "igt-current.md").read_text(encoding="utf-8")
        self.assertIn("00:12", current)
        self.assertIn("эфир 2", current)
        summary = (self.root / "knowledge" / "summary.md").read_text(encoding="utf-8")
        self.assertIn("16.12.2026", summary)
        self.assertIn("2 эфиров, 3 вопросов", summary)
        changelog = (self.root / "knowledge" / "changelog.md").read_text(encoding="utf-8")
        self.assertIn("не заменяет", changelog)
        meta = json.loads((self.root / "channels" / "demo" / "talk" / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["episodes_count"], 2)
        self.assertEqual(meta["total_questions"], 3)
        self.assertFalse((self.root / "channels" / "demo" / "talk" / "inbox" / "newvideo123.md").exists())

    def test_supersede_moves_old_wording_out_of_current_file(self):
        def llm_ok(_settings, _messages):
            return json.dumps(
                {
                    "review_markdown": (
                        "## 1. [00:20] Отказ?\n\nНовая формулировка.\n\n"
                        "## 2. [02:00] Пусто?\n\nНет.\n"
                    ),
                    "no_claim": [{"number": 2, "reason": "Содержательного ответа нет."}],
                    "add_source": [],
                    "new_cards": [],
                    "supersede": [
                        {
                            "id": "IGT-TEST-002",
                            "reason": "Спикер отказался от старой формулировки.",
                            "scope": "Новая граница",
                            "body": "Новая формулировка тестового тезиса.",
                            "questions": [1],
                        }
                    ],
                    "summary": "IGT-TEST-002 заменена.",
                    "changelog": "Спикер заменил тестовый тезис.",
                },
                ensure_ascii=False,
            )

        code = self._enrich(
            "https://www.youtube.com/watch?v=newvideo123",
            {"IGT_LLM_BASE_URL": "http://127.0.0.1:11434/v1", "IGT_LLM_MODEL": "llama"},
            llm=llm_ok,
        )
        self.assertEqual(code, 0)
        current = (self.root / "igt-current.md").read_text(encoding="utf-8")
        self.assertIn("Новая формулировка тестового тезиса.", current)
        self.assertNotIn("Действующая формулировка тестового тезиса.", current)
        history = self.root / "knowledge" / "history" / "IGT-TEST-002.v2.md"
        self.assertIn("Действующая формулировка тестового тезиса.", history.read_text(encoding="utf-8"))

    def test_new_card_is_accepted_and_bad_prefix_rolls_nothing(self):
        def llm_ok(_settings, _messages):
            return json.dumps(
                {
                    "review_markdown": "## 1. [00:12] Отдельный вопрос?\n\nНовый тезис.\n",
                    "no_claim": [],
                    "add_source": [],
                    "new_cards": [
                        {
                            "id": "IGT-TEST-003",
                            "topic": "01-test.md",
                            "scope": "Новый тезис",
                            "body": "Отдельный новый тезис эфира.",
                            "questions": [1],
                        }
                    ],
                    "supersede": [],
                    "summary": "Появилась IGT-TEST-003.",
                    "changelog": "Новый тезис не заменяет старый.",
                },
                ensure_ascii=False,
            )

        code = self._enrich(
            "https://www.youtube.com/watch?v=newvideo123",
            {"IGT_LLM_BASE_URL": "http://127.0.0.1:11434/v1", "IGT_LLM_MODEL": "llama"},
            llm=llm_ok,
        )
        self.assertEqual(code, 0)
        current = (self.root / "igt-current.md").read_text(encoding="utf-8")
        self.assertIn("Отдельный новый тезис эфира.", current)

    def test_invalid_model_json_restores_registry(self):
        before = (self.root / "registry.json").read_bytes()
        meta_before = (self.root / "channels" / "demo" / "talk" / "meta.json").read_bytes()

        def llm_bad(_settings, _messages):
            return "это не json"

        code = self._enrich(
            "https://www.youtube.com/watch?v=newvideo123",
            {"IGT_LLM_BASE_URL": "http://127.0.0.1:11434/v1", "IGT_LLM_MODEL": "llama"},
            llm=llm_bad,
        )
        self.assertEqual(code, 1)
        self.assertEqual((self.root / "registry.json").read_bytes(), before)
        self.assertEqual((self.root / "channels" / "demo" / "talk" / "meta.json").read_bytes(), meta_before)
        stub = (self.root / "channels" / "demo" / "talk" / "inbox" / "newvideo123.md").read_text(encoding="utf-8")
        self.assertIn("не содержит JSON", stub)

    def test_bad_url_is_rejected(self):
        code = self._enrich("https://example.com/not-a-video", {})
        self.assertEqual(code, 1)
        self.assertFalse((self.root / "channels" / "demo" / "talk" / "inbox").exists())


if __name__ == "__main__":
    unittest.main()
