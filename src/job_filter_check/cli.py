"""Command-line entry points.

`jfc-serve` is installed by pyproject and runs the FastAPI app via uvicorn
with the project's defaults. Use it during development.
"""

from __future__ import annotations

import uvicorn

from .settings import get_settings


def serve() -> None:
    settings = get_settings()
    uvicorn.run(
        "job_filter_check.main:app",
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level,
        reload=True,
    )


if __name__ == "__main__":
    serve()
