"""Run the MCP service: python -m mcp_server (or `uvicorn mcp_server:create_app`)."""

from __future__ import annotations

import logging

import uvicorn

from mcp_server.app import create_app
from mcp_server.settings import Settings


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = Settings()
    app = create_app(settings)
    asgi = app.streamable_http_app()
    uvicorn.run(asgi, host=settings.host, port=settings.port, log_level="info", access_log=True)


if __name__ == "__main__":
    main()
