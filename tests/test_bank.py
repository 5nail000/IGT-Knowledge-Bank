"""Проверки загрузки, замены тезисов и сборки без сети."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from igt_bank.build import build_current, render_current
from igt_bank.fetch import choose_russian_vtt, fetch_sources, segments_to_vtt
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


class BankTests(unittest.TestCase):
    def setUp(self):
        configure_logging()
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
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

    def test_fetch_skips_existing_and_force_replaces_only_complete_file(self):
        calls = []

        def downloader(video, dest: Path) -> bool:
            calls.append(video.video_id)
            dest.write_text("WEBVTT\n\n1\n00:00:00.000 --> 00:00:01.000\nновое\n", encoding="utf-8")
            return True

        original = (self.root / "channels" / "demo" / "talk" / "transcripts" / "abcdefghijk.ru.vtt").read_text(
            encoding="utf-8"
        )
        skipped = fetch_sources(self.root, pause_seconds=0, downloader=downloader)
        self.assertEqual(skipped.skipped, ["abcdefghijk"])
        self.assertEqual(calls, [])
        self.assertEqual(
            (self.root / "channels" / "demo" / "talk" / "transcripts" / "abcdefghijk.ru.vtt").read_text(
                encoding="utf-8"
            ),
            original,
        )

        replaced = fetch_sources(self.root, force=True, pause_seconds=0, downloader=downloader)
        self.assertEqual(replaced.downloaded, ["abcdefghijk"])
        self.assertIn("новое", replaced.downloaded and (
            self.root / "channels" / "demo" / "talk" / "transcripts" / "abcdefghijk.ru.vtt"
        ).read_text(encoding="utf-8"))

        def failed(video, dest: Path) -> bool:
            dest.write_text("", encoding="utf-8")
            return False

        before = (self.root / "channels" / "demo" / "talk" / "transcripts" / "abcdefghijk.ru.vtt").read_bytes()
        report = fetch_sources(self.root, force=True, pause_seconds=0, downloader=failed)
        self.assertEqual(report.failed, ["abcdefghijk"])
        self.assertEqual(
            (self.root / "channels" / "demo" / "talk" / "transcripts" / "abcdefghijk.ru.vtt").read_bytes(),
            before,
        )

    def test_parent_path_in_registry_is_rejected(self):
        registry = json.loads((self.root / "registry.json").read_text(encoding="utf-8"))
        registry["channels"]["demo"]["playlists"]["talk"]["path"] = "../outside"
        (self.root / "registry.json").write_text(json.dumps(registry), encoding="utf-8")
        report = fetch_sources(self.root, pause_seconds=0, downloader=lambda video, dest: False)
        self.assertEqual(report.failed, ["registry"])
        self.assertFalse((self.root.parent / "outside").exists())

    def test_english_track_is_not_selected_and_api_text_becomes_vtt(self):
        folder = self.root / "subs"
        folder.mkdir()
        (folder / "abcdefghijk.en.vtt").write_text("WEBVTT\n", encoding="utf-8")
        self.assertIsNone(choose_russian_vtt(folder, "abcdefghijk"))
        payload = segments_to_vtt([{"start": 1, "duration": 1, "text": "русский"}])
        self.assertIn("русский", payload)
        self.assertTrue(payload.startswith("WEBVTT\n"))

    def test_superseded_text_stays_out_and_failed_build_keeps_previous_file(self):
        first = build_current(self.root)
        text = first.read_text(encoding="utf-8")
        self.assertIn("Действующая формулировка", text)
        self.assertNotIn("Старая формулировка, которой не должно быть в сборке.", text)
        self.assertEqual(render_current(self.root), render_current(self.root))

        sentinel = first.read_bytes()
        (self.root / "knowledge" / "coverage.yaml").write_text("episodes: []\n", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            build_current(self.root)
        self.assertEqual(first.read_bytes(), sentinel)

    def test_removed_evidence_field_is_rejected(self):
        path = self.root / "knowledge" / "topics" / "01-test.md"
        text = path.read_text(encoding="utf-8").replace(
            "status: active\n",
            "status: active\nevidence: unverified\n",
            1,
        )
        path.write_text(text, encoding="utf-8")
        with self.assertRaises(RuntimeError):
            build_current(self.root)

    def test_project_code_does_not_depend_on_the_archive_repository(self):
        for path in (ROOT / "scripts").rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            self.assertNotIn("YouTube-Podcast-Reviews", source)


class RealBankTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        configure_logging()

    def test_real_bank_builds_without_old_repository_and_hides_withdrawn_wording(self):
        destination = build_current(ROOT)
        text = destination.read_text(encoding="utf-8")
        self.assertEqual(text, render_current(ROOT))
        forbidden = [
            "интервальные гипоксические тренировки в покое повышают МПК у спортсменов.",
            "При той же дозе кислорода более низкая сатурация означает выросшую толерантность.",
            "Протокол A — «Лёгкий ежедневный»",
            "Ферритин ниже 30 нг/мл у мужчин и ниже 15 нг/мл у женщин",
        ]
        for phrase in forbidden:
            self.assertNotIn(phrase, text)
            self.assertTrue(
                any(phrase in path.read_text(encoding="utf-8") for path in (ROOT / "knowledge" / "history").glob("*.md"))
            )
        self.assertIn("IGT-SPORT-001", text)
        self.assertIn("Открытых расхождений", text)
        self.assertNotIn("Независимая проверка", text)
        self.assertNotIn("evidence:", text)


if __name__ == "__main__":
    unittest.main()
