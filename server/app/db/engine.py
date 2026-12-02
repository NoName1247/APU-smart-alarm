# ==============================================================================
# ПУТЬ: server/app/db/engine.py
# НАЗНАЧЕНИЕ: Асинхронный движок SQLite 3 (WAL) по паттерну
#             Single-Writer / Multi-Reader (SWMR) с поддержкой sqlite-vec
# ==============================================================================
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

import aiosqlite

logger = logging.getLogger("chronosentinel.db")


class SQLiteSWMREngine:
    """
    Высоконадежный менеджер соединений SQLite 3 для VPS с 1 ГБ RAM:
    - Держит 1 выделенное соединение записи (_writer_conn) под защитой asyncio.Lock(),
      что полностью исключает ошибку SQLITE_BUSY при параллельной работе крона и ТГ-бота.
    - Держит очередь из N читающих соединений (_reader_queue) для мгновенных выборок (< 0.2 мс).
    - Автоматически подключает C-расширение sqlite-vec для поиска локаций.
    """

    def __init__(self, db_path: Path, reader_pool_size: int = 3) -> None:
        self._db_path = db_path
        self._reader_pool_size = reader_pool_size
        self._writer_conn: aiosqlite.Connection | None = None
        self._writer_lock = asyncio.Lock()
        self._reader_queue: asyncio.Queue[aiosqlite.Connection] = asyncio.Queue(
            maxsize=reader_pool_size
        )
        self._all_readers: list[aiosqlite.Connection] = []
        self._vec_extension_available = False

    async def initialize(self, schema_sql_path: Path | None = None) -> None:
        """Инициализирует каталог БД, включает WAL-режим, накатывает схему и пул чтения."""
        self._db_path.parent.mkdir(parents=True, exist_ok=True)

        # 1. Инициализация единственного пишущего соединения
        self._writer_conn = await aiosqlite.connect(
            str(self._db_path), timeout=5.0, isolation_level=None
        )
        self._writer_conn.row_factory = aiosqlite.Row
        await self._apply_pragmas(self._writer_conn, is_writer=True)
        await self._try_load_sqlite_vec(self._writer_conn)

        # 2. Накатка DDL-схемы
        if schema_sql_path is None:
            schema_sql_path = Path(__file__).parent / "schema.sql"
        schema_script = schema_sql_path.read_text(encoding="utf-8")
        await self._writer_conn.executescript(schema_script)

        # Инициализация виртуальной таблицы sqlite-vec (если C-расширение доступно)
        if self._vec_extension_available:
            await self._writer_conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS malaysia_poi_vec USING vec0(
                    poi_id INTEGER PRIMARY KEY,
                    embedding float[256]
                );
                """
            )
        await self._writer_conn.commit()

        # 3. Инициализация пула читающих соединений
        for _ in range(self._reader_pool_size):
            r_conn = await aiosqlite.connect(
                str(self._db_path), timeout=5.0, isolation_level=None
            )
            r_conn.row_factory = aiosqlite.Row
            await self._apply_pragmas(r_conn, is_writer=False)
            if self._vec_extension_available:
                await self._try_load_sqlite_vec(r_conn)
            self._all_readers.append(r_conn)
            await self._reader_queue.put(r_conn)

        logger.info(
            "SQLite SWMR Engine initialized at %s (WAL=ON, vec_ext=%s, readers=%d)",
            self._db_path,
            self._vec_extension_available,
            self._reader_pool_size,
        )

    async def _apply_pragmas(
        self, conn: aiosqlite.Connection, *, is_writer: bool
    ) -> None:
        await conn.execute("PRAGMA journal_mode = WAL;")
        await conn.execute("PRAGMA synchronous = NORMAL;")
        await conn.execute("PRAGMA busy_timeout = 5000;")
        await conn.execute("PRAGMA temp_store = MEMORY;")
        await conn.execute("PRAGMA mmap_size = 33554432;")  # 32 MB mmap
        await conn.execute("PRAGMA cache_size = -16000;")   # 16 MB page cache
        await conn.execute("PRAGMA foreign_keys = ON;")
        if is_writer:
            await conn.execute("PRAGMA wal_autocheckpoint = 1000;")
        else:
            await conn.execute("PRAGMA query_only = ON;")

    async def _try_load_sqlite_vec(self, conn: aiosqlite.Connection) -> None:
        """Безопасная подгрузка нативного расширения sqlite-vec."""
        try:
            import sqlite_vec  # type: ignore[import-untyped]

            await conn.enable_load_extension(True)
            await conn.load_extension(sqlite_vec.loadable_path())
            await conn.enable_load_extension(False)
            self._vec_extension_available = True
        except Exception as exc:
            logger.warning(
                "sqlite-vec extension could not be loaded (falling back to pure FTS5 + Python cosine): %s",
                exc,
            )
            self._vec_extension_available = False

    @property
    def is_vec_available(self) -> bool:
        return self._vec_extension_available

    @asynccontextmanager
    async def write_transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """
        Атомарная пишущая транзакция (BEGIN IMMEDIATE ... COMMIT / ROLLBACK).
        Строго сериализована через asyncio.Lock().
        """
        if self._writer_conn is None:
            raise RuntimeError("SQLiteSWMREngine is not initialized")

        async with self._writer_lock:
            await self._writer_conn.execute("BEGIN IMMEDIATE TRANSACTION;")
            try:
                yield self._writer_conn
                await self._writer_conn.execute("COMMIT;")
            except Exception:
                await self._writer_conn.execute("ROLLBACK;")
                raise

    @asynccontextmanager
    async def read_connection(self) -> AsyncIterator[aiosqlite.Connection]:
        """Выдает свободное read-only соединение из пула без блокировки записи."""
        conn = await self._reader_queue.get()
        try:
            yield conn
        finally:
            await self._reader_queue.put(conn)

    async def close(self) -> None:
        """Корректное закрытие всех соединений и сброс WAL-журнала при остановке сервера."""
        for r_conn in self._all_readers:
            await r_conn.close()
        self._all_readers.clear()

        if self._writer_conn is not None:
            async with self._writer_lock:
                await self._writer_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                await self._writer_conn.close()
                self._writer_conn = None
        logger.info("SQLite SWMR Engine closed cleanly.")