"""Persistent task scheduler backed by the tasks table.

Cogs register a handler for a task kind at load time, then insert rows with a
run-at time. A single 60 second loop claims due rows, runs the handler, and
deletes the row on success. Rows whose handler is gone (the owning cog
unloaded) stay due and are retried on a later pass.

The tasks row is the source of truth: queued work survives a restart because it
lives in Postgres, not in memory.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import TYPE_CHECKING, Awaitable, Callable

from discord.ext import tasks
from loguru import logger

if TYPE_CHECKING:
    from base.bore import Bot


class Scheduler:
    def __init__(self, bot: "Bot") -> None:
        self.bot = bot
        self._handlers: dict[str, Callable[["Bot", dict], Awaitable[None]]] = {}
        self._loop: tasks.Loop | None = None

    def handler(self, kind: str):
        """Decorator: register a coroutine handler for a task kind."""

        def decorator(fn: Callable[["Bot", dict], Awaitable[None]]):
            self._handlers[kind] = fn
            return fn

        return decorator

    async def schedule(
        self,
        kind: str,
        run_at: datetime,
        payload: dict | None = None,
        guild_id: int | None = None,
    ) -> int:
        """Insert a task. Returns the task id."""
        if kind not in self._handlers:
            raise ValueError(f"No handler registered for task kind {kind!r}")
        return await self.bot.pool.fetchval(
            "INSERT INTO tasks (guild_id, kind, payload, run_at) "
            "VALUES ($1, $2, $3::jsonb, $4) RETURNING id",
            guild_id,
            kind,
            json.dumps(payload or {}),
            run_at,
        )

    async def cancel(self, task_id: int) -> bool:
        result = await self.bot.pool.execute("DELETE FROM tasks WHERE id = $1", task_id)
        return result == "DELETE 1"

    async def cancel_by_guild(self, guild_id: int, kind: str | None = None) -> int:
        if kind is None:
            result = await self.bot.pool.execute(
                "DELETE FROM tasks WHERE guild_id = $1", guild_id
            )
        else:
            result = await self.bot.pool.execute(
                "DELETE FROM tasks WHERE guild_id = $1 AND kind = $2", guild_id, kind
            )
        return int(result.split()[-1])

    async def _ensure_schema(self) -> None:
        await self.bot.pool.execute(_SCHEMA)

    def start(self) -> None:
        if self._loop and self._loop.is_running():
            return
        self._loop = tasks.loop(seconds=60)(self._run)
        self._loop.start()

    def stop(self) -> None:
        if self._loop and self._loop.is_running():
            self._loop.cancel()

    async def _run(self) -> None:
        if not self.bot.is_ready():
            return
        try:
            # Claiming means pushing run_at forward in the same statement that
            # selects the row, so a second process skips locked rows and a crash
            # mid-run re-runs the task instead of dropping it.
            rows = await self.bot.pool.fetch(
                "UPDATE tasks SET run_at = NOW() + INTERVAL '10 minutes' "
                "WHERE id IN ("
                "SELECT id FROM tasks WHERE run_at <= NOW() AND failed = FALSE "
                "ORDER BY run_at LIMIT 100 FOR UPDATE SKIP LOCKED"
                ") RETURNING id, guild_id, kind, payload, attempts"
            )
        except Exception:
            logger.exception("Scheduler: failed to claim due tasks")
            return

        async def _run_one(row) -> None:
            kind = row["kind"]
            handler = self._handlers.get(kind)
            if handler is None:
                # Left due on purpose. The owning cog can register its handler
                # later in this session, and a reload must not kill the job.
                logger.warning(f"Scheduler: no handler for {kind!r} (task {row['id']})")
                return

            payload = row["payload"]
            if isinstance(payload, str):
                payload = json.loads(payload)

            try:
                await handler(self.bot, payload or {})
                await self.bot.pool.execute(
                    "DELETE FROM tasks WHERE id = $1", row["id"]
                )
            except Exception as exc:
                logger.exception(
                    f"Scheduler: handler {kind!r} failed (task {row['id']})"
                )
                attempts = row["attempts"] + 1
                if attempts >= 3:
                    await self.bot.pool.execute(
                        "UPDATE tasks SET attempts = $2, last_error = $3, failed = TRUE "
                        "WHERE id = $1",
                        row["id"],
                        attempts,
                        str(exc)[:1000],
                    )
                else:
                    await self.bot.pool.execute(
                        "UPDATE tasks SET attempts = $2, last_error = $3, "
                        "run_at = NOW() + INTERVAL '5 minutes' WHERE id = $1",
                        row["id"],
                        attempts,
                        str(exc)[:1000],
                    )

        # Run rows concurrently so one slow handler does not stall the rest.
        await asyncio.gather(*(_run_one(row) for row in rows))


_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id BIGSERIAL PRIMARY KEY,
    guild_id BIGINT,
    kind TEXT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}',
    run_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    attempts INT NOT NULL DEFAULT 0,
    last_error TEXT,
    failed BOOL NOT NULL DEFAULT FALSE
);
CREATE INDEX IF NOT EXISTS tasks_due ON tasks(run_at) WHERE failed = FALSE;
"""
