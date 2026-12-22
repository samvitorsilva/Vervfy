# Vervfy

[Use Vervfy](https://vervfy.com/) — your personal music player on the web.

Your personal music player for the web, built with a modern design that feels unique and user-friendly.

Upload your own files, organize them into playlists, look up lyrics and artist bio, and listen through a player that doesn't feel like an afterthought.

---

## What it does

Vervfy is a premium music player with a Next.js App Router frontend in
`web/` and a FastAPI backend for authentication, library data, uploads, and
audio streaming. Next.js is the only user-facing frontend.

Here's roughly what's in there:

**Library**
Drag-and-drop uploads (whole folders, where the browser allows it), metadata and embedded artwork read only from your audio files, user-uploaded cover replacements, and generated placeholders when a file has no art. Uploads matching an existing track's normalized title and artist and within two seconds of its duration are skipped, even when album tags differ. Track details come from the file tags, with filename parsing as a fallback. Supported formats include MP3, M4A/MP4, AAC, FLAC, OGG/OGA, Opus, WAV, and WebM audio.

The interface supports English, Brazilian Portuguese, Spanish and French. It follows the browser language by default, and users can choose a language on the sign-in screen or in account settings.

**Player**
The basics you'd expect — play/pause, next/previous, seeking, volume, mute — plus a queue system with an "up next" view, shuffle and repeat, a mini player for when you want it out of the way, system media controls where supported, and keyboard shortcuts for everything (see below). Playback supports authenticated byte-range seeking.

**Organization**
Favorite tracks, build playlists, and keep it all sorted per user. Libraries are kept fully separate between accounts.

**Lyrics**
Vervfy checks embedded ID3 lyrics first (plain and synced), then can look up lyrics through LRCLIB. Fetched lyrics are cached only in the browser for three days; they are not saved to the account. Custom lyrics can be pasted or typed in and are saved to the account.

**Visualizer**
A Web Audio API–based visualizer that reacts to whatever's currently playing.

**Accounts**
Its own auth system — registration, username-and-password login, logout, optional account email, account password changes, bcrypt-hashed passwords, session-based auth, CSRF protection, and rate limiting. Email is optional account information; it is not used for sign-in, and email verification and email-based password recovery are not implemented. Every user gets their own isolated library.

**Artist info**
Artist profiles use manually maintained entries or a matching Wikipedia summary. Wikipedia-derived text links to its article and the CC BY-SA 4.0 license, with shortened or adapted text identified. Artist cards and profiles prefer a photo you upload, then an eligible Wikimedia Commons image with on-screen attribution, then a locally generated avatar. Commons images are copied to Vervfy storage only after license and metadata checks; Vervfy does not hotlink them. 

**As a web app**
It's built to feel like an app, not a website: responsive on desktop, tablet, and mobile, a mini player, account-backed sync, and full keyboard navigation. The keyboard-shortcuts button is hidden on touch-sized layouts, while physical keyboards still work. The service worker caches the app shell and offline fallback, not streamed audio or library data. Tracks explicitly downloaded in a browser can be played offline from that browser's local storage; unsaved tracks, library/account requests, and online lyrics require a connection.

---

## Stack

**Backend** — Python, FastAPI, Uvicorn, SQLAlchemy, PostgreSQL (Supabase), Alembic, bcrypt, Starlette sessions, python-multipart

**Audio/media** — Mutagen for metadata and ID3 handling, Pillow for artwork

**Frontend** — Next.js App Router, React, TypeScript, Zustand, CSS, Web Audio API

---

## Project layout

```text
vervfy/
├── auth.py            # accounts, sessions, CSRF, throttling
├── library.py         # tracks, file-tag metadata, user artwork, lyrics storage
├── server.py           # the FastAPI app itself — routes, streaming, uploads
├── requirements.txt
│
├── web/               # Next.js app; proxies same-origin requests to FastAPI
│   ├── src/app/
│   ├── src/components/
│   └── public/
│
├── render.yaml        # Render services for Redis, FastAPI, and Next.js
├── data/
│
└── README.md
```

---

## Persistent data and deployment

Vervfy uses PostgreSQL to store user accounts, bcrypt password hashes for password-based accounts, linked authentication identities, profile photos, track metadata, custom lyrics, favorites, playlists, and storage references. New music uploads and embedded track artwork use the private Backblaze B2 bucket for all accounts when B2 is configured and its database policy is enabled. Existing Supabase object mappings remain in place and continue to play through their original provider. Supabase Storage remains available for pre-I/O fallback and other managed files. Audio playback uses temporary, account-scoped signed URLs and preserves the existing offline playback path.

### Production domain configuration

Keep production `SITE_URL` set to `https://vervfy.com` so metadata, JSON-LD,
and the sitemap use the canonical origin. In Vercel Project Settings → Domains,
add `www.vervfy.com` to this project and configure a permanent redirect to
`vervfy.com`, preserving paths and query strings. Apply the DNS record Vercel
specifies at the DNS provider and wait for domain verification and a valid TLS
certificate before checking the redirect. TLS is established before repository
code runs, so an application redirect cannot repair a mismatched certificate.
Verify any historically public Vercel aliases there as well.

---

## Keyboard shortcuts

The shortcuts button is available on desktop and hidden on tablet and mobile layouts. A physical keyboard can still use these shortcuts on supported devices.

| Key | Does what |
|---|---|
| `Space` | Play / pause |
| `←` `→` | Seek back / forward |
| `Shift + ←` `→` | Previous / next track |
| `↑` `↓` | Volume up / down |
| `M` | Mute |
| `F` | Favorite the current track |
| `/` | Jump to search |
| `N` | Open mini player |
| `L` | Open lyrics |
| `V` | Open visualizer |
| `Esc` | Close whatever's open |
| `?` | Show this list in-app |

---

## What's next

Things I'd like to get to eventually:

- [x] Cloud deployment support (Supabase PostgreSQL + Render)
- [x] Multi-device sync
- [x] User-owned artwork and file-tag metadata
- [x] Artist detail view and attributed profile links
- [x] Responsive desktop, tablet, and mobile layouts
- [ ] Smarter playlists
- [ ] Broader offline application support
- [x] Offline app shell (service worker and manifest)
- [x] Wider format support
- [ ] Better library sorting/filtering
- [ ] Some way to share a library publicly

---

Vervfy's an ongoing side project, not a polished product. 
