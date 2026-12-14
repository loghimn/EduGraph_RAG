import runpy
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.mark.asyncio
async def test_startup_does_not_require_schema_privileges(monkeypatch):
    from app import main
    from app.core.document_tasks import document_tasks
    from app.services import ingest

    session = MagicMock(side_effect=PermissionError("schema operations forbidden"))
    close = AsyncMock()
    monkeypatch.setattr(main.neo4j_client, "connect", AsyncMock())
    monkeypatch.setattr(main.neo4j_client, "close", close)
    monkeypatch.setattr(main.neo4j_client, "driver", MagicMock(session=session))
    monkeypatch.setattr(main, "EmbeddingModel", MagicMock())
    monkeypatch.setattr(main, "usage_retry_worker", AsyncMock())
    monkeypatch.setattr(document_tasks, "shutdown", AsyncMock())
    monkeypatch.setattr(ingest, "recover_processing_documents", AsyncMock())

    async with main.lifespan(main.app):
        session.assert_not_called()
    close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("denied", [False, True])
async def test_usage_schema_command_closes_connection_and_propagates_failure(monkeypatch, denied):
    script = Path(__file__).resolve().parents[1] / "scripts" / "init_usage_schema.py"
    # Keep the script's path setup local to this test.
    import sys
    monkeypatch.setattr(sys, "path", sys.path.copy())
    namespace = runpy.run_path(str(script))
    command = namespace["main"]
    connect, close = AsyncMock(), AsyncMock()
    provision = AsyncMock(side_effect=PermissionError("schema operations forbidden") if denied else None)
    monkeypatch.setattr(namespace["neo4j_client"], "connect", connect)
    monkeypatch.setattr(namespace["neo4j_client"], "close", close)
    monkeypatch.setitem(command.__globals__, "init_usage_schema", provision)

    if denied:
        with pytest.raises(PermissionError, match="schema operations forbidden"):
            await command()
    else:
        await command()
    connect.assert_awaited_once()
    provision.assert_awaited_once()
    close.assert_awaited_once()
