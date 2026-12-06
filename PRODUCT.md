# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

People who want a personal, account-backed music player for their own uploaded audio and playlists, including people who cannot afford premium music apps.

## Product Purpose

Vervfy provides a responsive personal music-library and playback experience for user-owned audio, playlists, lyrics, and artist context.

## Positioning

Vervfy is a private, self-owned library with account isolation, uploaded audio, offline app-shell support, integrated lyrics, artist context, and a complete player experience.

## Operating Context

Users upload and organize personal audio on desktop or mobile, listen through a persistent web player, maintain account-specific libraries, and may need the app shell while offline. The experience is available in English, Brazilian Portuguese, Spanish, and French.

## Capabilities and Constraints

- Next.js App Router frontend with a FastAPI backend and PostgreSQL account/library data.
- Supports MP3, M4A/MP4, AAC, FLAC, OGG/OGA, Opus, WAV, and WebM audio.
- Library uploads, metadata and artwork, playlists, favorites, queueing, shuffle, repeat, seeking, lyrics, visualizer, and artist profiles.
- Password-based and passkey authentication, account isolation, CSRF protection, and rate limiting.
- Email is optional account information, not sign-in identity; email verification and email-based password recovery are not implemented.
- Streaming and unsaved library data require a connection even where the app shell can load offline.

## Brand Commitments

Vervfy is framed as a premium-feeling personal music player that is modern, distinctive, user-friendly, and app-like rather than website-like.

## Evidence on Hand

- Repository README documents the product purpose and feature set.
- Source files and Playwright tests cover the Next.js frontend, authentication, library, playback, PWA, accessibility, and responsive behavior.

## Product Principles

- Keep the user's library private and isolated.
- Make local uploads feel as complete as a connected streaming catalog.
- Preserve an app-like experience across desktop, tablet, and mobile.
- Support intentional listening through queue, lyrics, metadata, favorites, and playlists.
