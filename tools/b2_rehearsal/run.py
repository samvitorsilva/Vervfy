"""Explicit opt-in smoke rehearsal using a generated tone, never user music."""

import argparse
import io
import math
import os
import struct
import uuid
import wave
from pathlib import Path

from tools.b2_rehearsal.adapter import (
    B2Rehearsal,
    Ledger,
    RehearsalError,
    Settings,
    live_client,
)


def tone():
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(
            b"".join(
                struct.pack("<h", int(4000 * math.sin(2 * math.pi * 440 * i / 8000)))
                for i in range(8000)
            )
        )
    return out.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", required=True)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--namespace", required=True, type=uuid.UUID)
    parser.add_argument("--ledger", required=True, type=Path)
    parser.add_argument("--confirm-test-bucket", required=True)
    args = parser.parse_args()
    try:
        settings = Settings(
            args.region,
            args.bucket,
            args.namespace,
            key_id=os.environ.get("B2_REHEARSAL_KEY_ID", ""),
            secret=os.environ.get("B2_REHEARSAL_APPLICATION_KEY", ""),
        )
        client = live_client(settings, args.confirm_test_bucket)
        try:
            lab = B2Rehearsal(settings, Ledger(args.ledger, settings), client)
            payload = tone()
            key = lab.upload("synthetic-smoke", payload)
            if lab.download("synthetic-smoke", key, (0, 43)) != payload[:44]:
                raise RehearsalError("Synthetic range content differs")
            url = lab.playback_url("synthetic-smoke", key)
            # Do not print a bearer URL or credentials. Browser CORS is a separate test.
            if "X-Amz-Signature=" not in url:
                raise RehearsalError("Synthetic playback signature is missing")
            print(
                "Verified synthetic upload, exact-version download, byte range and local URL signing."
            )
            print(
                "No browser playback/CORS claim. Bytes remain charged; no cleanup was attempted."
            )
        finally:
            client.close()
    except (RehearsalError, ValueError):
        parser.exit(
            1,
            "B2 rehearsal did not complete. Keep the ledger and inspect configuration; do not blindly retry.\n",
        )


if __name__ == "__main__":
    main()
