"""Provision usage schema with a deployment account, outside application startup."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.ai_usage import init_usage_schema
from app.db.neo4j_client import neo4j_client


async def main():
    await neo4j_client.connect()
    try:
        await init_usage_schema()
        print("AiUsage constraint and index are ready.")
    finally:
        await neo4j_client.close()


if __name__ == "__main__":
    asyncio.run(main())
