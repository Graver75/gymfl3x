#!/usr/bin/env python3
"""Перевести планку с «своего веса» на длительность в секундах.

Идемпотентно: повторный запуск ничего не меняет.
``timed_plank_v1`` — точные имена «Планка» и «Боковая планка» (уже стоит в проде).
``timed_plank_v2`` — любое имя-удержание («планк», «plank», «статик», «вис», «hold»).
Тот же код выполняется при старте бота — после выкладки и
`docker compose up -d bot` отдельный запуск не обязателен.

База в контейнере: /data/gymflex.db (на хосте это ./data/gymflex.db).
Ручной запуск внутри контейнера, где DATABASE_URL уже указывает на неё:

    docker compose exec bot python scripts/migrate_timed_plank.py

На хосте без sqlite3, только venv (явный путь к продовой базе):

    cd /root/gymfl3x
    DATABASE_URL=sqlite+aiosqlite:////root/gymfl3x/data/gymflex.db \\
      ./venv/bin/python scripts/migrate_timed_plank.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


async def main() -> None:
    from app.db.session import SessionLocal, init_db
    from app.services.timed_migrate import migrate_timed_planks, migrate_timed_planks_v2

    await init_db()
    async with SessionLocal() as session:
        stats = await migrate_timed_planks(session)
        stats_v2 = await migrate_timed_planks_v2(session)
    print({"v1": stats.as_dict(), "v2": stats_v2.as_dict()})


if __name__ == "__main__":
    asyncio.run(main())
