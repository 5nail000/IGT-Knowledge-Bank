#!/usr/bin/env python3
"""Загрузка субтитров, обогащение базы, проверка карточек и сборка актуального файла."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from igt_bank.cli import main


if __name__ == "__main__":
    sys.exit(main())
