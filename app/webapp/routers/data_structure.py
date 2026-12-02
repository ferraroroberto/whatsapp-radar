"""Settings > Data structure: ``GET /api/schema`` for the vendored viewer.

The databases are declared from the paths the app writes, so an overridden
``db_path`` shows the file in use. The vendored router takes a fixed list and runs
in the default thread pool, so this one calls its payload function per request on a
named pool. Structure only: a reply holds no row of data and no path. Auth is the
app-level ``BearerTokenMiddleware``.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request, Response

from app.webapp.pools import ON_DEMAND, run_in
from src.schema_routes import SchemaDatabase, database_payload

router = APIRouter()


def _read(databases: Sequence[SchemaDatabase]) -> list[dict[str, Any]]:
    return [database_payload(database) for database in databases]


@router.get("/api/schema")
async def get_schema(request: Request, response: Response) -> dict[str, Any]:
    state = request.app.state
    databases = (
        SchemaDatabase("messages", "Messages", Path(state.db_path)),
        SchemaDatabase("usage", "Usage log", Path(state.usage_db_path)),
    )
    response.headers["Cache-Control"] = "no-store"
    return {"databases": await run_in(ON_DEMAND, _read, databases)}
