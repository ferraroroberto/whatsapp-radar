"""Settings > Data structure: ``GET /api/schema`` for the vendored viewer.

The databases are declared from the paths the app writes, so an overridden
``db_path`` shows the file in use. The vendored router takes a fixed list and runs
in the default thread pool, so this one calls its payload function per request on a
named pool. Structure only: a reply holds no row of data and no path. Auth is the
app-level ``BearerTokenMiddleware``.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request, Response

from app.webapp.pools import ON_DEMAND, run_in
from src.schema_routes import NEEDS_RECOVERY, SchemaDatabase, database_payload

router = APIRouter()

# Requests open and close the store all the time, and SQLite leaves a ``-wal``
# with no ``-shm`` for an instant while it does, which reads as needing
# recovery. A file a crash really left that way still does after every read.
_READS = 5
_PAUSE_SECONDS = 0.05


def _read_one(database: SchemaDatabase) -> dict[str, Any]:
    payload = database_payload(database)
    for _ in range(_READS - 1):
        if payload["reason"] != NEEDS_RECOVERY:
            break
        time.sleep(_PAUSE_SECONDS)
        payload = database_payload(database)
    return payload


def _read(databases: Sequence[SchemaDatabase]) -> list[dict[str, Any]]:
    return [_read_one(database) for database in databases]


@router.get("/api/schema")
async def get_schema(request: Request, response: Response) -> dict[str, Any]:
    state = request.app.state
    databases = (
        SchemaDatabase("messages", "Messages", Path(state.db_path)),
        SchemaDatabase("usage", "Usage log", Path(state.usage_db_path)),
    )
    response.headers["Cache-Control"] = "no-store"
    return {"databases": await run_in(ON_DEMAND, _read, databases)}
