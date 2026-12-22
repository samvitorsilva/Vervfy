"""Local Playwright fixture: real API/auth/SQLite, synthetic storage, no providers.

Run only with: .venv/bin/python tests/readiness_backend.py
Never deploy this fixture. It does not load project environment files.
"""
from __future__ import annotations

import os
import sys
import tempfile
import argparse
from pathlib import Path

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8101)
    port = parser.parse_args().port
    with tempfile.TemporaryDirectory(prefix="vervfy-readiness-") as directory:
        for key in ("REDIS_URL", "SUPABASE_URL", "SUPABASE_SERVICE_KEY", "AURALIS_HTTPS_ONLY"):
            os.environ.pop(key, None)
        os.environ.update({
            "DATABASE_URL": f"sqlite:///{directory}/audit.sqlite",
            "VERVFY_ENVIRONMENT": "development",
            "ENVIRONMENT": "development",
            "VERVFY_HTTPS_ONLY": "0",
            "VERVFY_COOKIE_SAME_SITE": "lax",
            "VERVFY_SECRET_KEY": "synthetic-local-audit-session-secret",
            "VERVFY_ASYNC_UPLOADS": "0",
            # Exercise the authenticated legacy Range endpoint in this
            # SQLite-only fixture. Managed object storage is intentionally
            # unavailable here, so uploads remain in the temporary DB.
            "VERVFY_AUDIO_SECURITY_HARDENING": "1",
        })
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import server
        from db import Base, engine

        def startup():
            Base.metadata.create_all(engine)

        server.startup = startup
        server.schedule_cover_resolution = lambda *args, **kwargs: None
        server.google_oauth.enabled = lambda: False
        server.google_oauth.status = lambda: {"enabled": False}
        server.audio_store.enabled = lambda: False
        server.audio_store.upload = lambda *args, **kwargs: None
        server.audio_store.delete = lambda *args, **kwargs: None
        server.audio_store.delete_many = lambda *args, **kwargs: None
        uvicorn.run(server.app, host="127.0.0.1", port=port, access_log=False)


if __name__ == "__main__":
    main()
