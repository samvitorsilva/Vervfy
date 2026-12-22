import { ImageResponse } from "next/og";

/** Render the official Vervfy SVG mark for Apple and installable app icons. */
export function brandIcon(size: number): ImageResponse {
  return new ImageResponse(
    (
      <svg width={size} height={size} viewBox="0 0 1024 1024" xmlns="http://www.w3.org/2000/svg">
        <defs>
          <linearGradient id="mint" x2="1" y2="1">
            <stop stopColor="#08E7BE" />
            <stop offset="1" stopColor="#02DFB6" />
          </linearGradient>
          <linearGradient id="fold" x1="0" y1="0" x2="1" y2="1">
            <stop stopColor="#030B12" />
            <stop offset="1" stopColor="#163C40" />
          </linearGradient>
        </defs>
        <rect width={1024} height={1024} rx={250} fill="url(#mint)" />
        <path fill="#030B12" d="M160 276 H355 Q392 276 414 315 L553 587 L793 468 L521 875 Z" />
        <path fill="url(#fold)" d="M229 386 L553 587 L421 744 Z" />
        <path fill="#030B12" d="M616 345 L665 313 V444 L616 500 Z M701 285 L750 253 V394 L701 451 Z M786 226 L836 193 V367 L786 440 Z" />
      </svg>
    ),
    { width: size, height: size, headers: { "Cache-Control": "public, max-age=0, must-revalidate" } },
  );
}
