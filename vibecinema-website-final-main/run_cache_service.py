"""Start the FastAPI cache service (Windows-safe: psycopg async needs the selector event loop)."""
import asyncio
import os
import sys

import uvicorn

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

if __name__ == "__main__":
    port = int(os.environ.get("CACHE_SERVICE_PORT", "8100"))
    uvicorn.run("cache-service.main:app", host="127.0.0.1", port=port)
