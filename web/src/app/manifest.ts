import { palette } from "@/lib/design-tokens";
import type { MetadataRoute } from "next";

const brandAssetVersion = "20261206";

export default function manifest(): MetadataRoute.Manifest {
  return {
    name: "Vervfy",
    short_name: "Vervfy",
    description: "Your personal music library.",
    start_url: "/",
    display: "standalone",
    background_color: palette.background,
    theme_color: palette.background,
    icons: [
      { src: `/gemini-svg.svg?v=${brandAssetVersion}`, sizes: "any", type: "image/svg+xml", purpose: "any" },
      { src: `/icon-192.png?v=${brandAssetVersion}`, sizes: "192x192", type: "image/png", purpose: "any" },
      { src: `/icon-512.png?v=${brandAssetVersion}`, sizes: "512x512", type: "image/png", purpose: "any" },
    ],
  };
}
