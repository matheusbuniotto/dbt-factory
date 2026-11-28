"""Static SPA mounting for the built Vite frontend (used in Docker / single-port deployments)."""

import os

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse


def mount_frontend(target_app: FastAPI, dist_dir: str) -> bool:
    """Serve built Vite SPA assets with index.html fallback when dist_dir exists."""
    dist_real = os.path.realpath(dist_dir)
    index_html = os.path.join(dist_real, "index.html")
    if not os.path.isfile(index_html):
        return False

    @target_app.get("/{full_path:path}", include_in_schema=False)
    def spa_fallback(full_path: str):
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(404)
        candidate = os.path.realpath(os.path.join(dist_real, full_path))
        if candidate.startswith(dist_real + os.sep) and os.path.isfile(candidate):
            return FileResponse(candidate)
        return FileResponse(index_html)

    return True
