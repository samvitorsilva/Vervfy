#!/usr/bin/env python3
"""One-time recovery of missing B2 audio and embedded covers from local MP3s.

Dry-run by default. Apply is explicit, uses only Vervfy's B2 adapter, and never
reads from or writes to Supabase Storage.
"""

from migrate_local_mp3_to_b2 import main


if __name__ == "__main__":
    raise SystemExit(main())
