import type { Metadata } from "next";

const vercelHost =
  process.env.VERCEL_PROJECT_PRODUCTION_URL?.trim() ||
  process.env.VERCEL_URL?.trim();
const vercelUrl = vercelHost ? `https://${vercelHost}` : undefined;
const configuredUrl =
  process.env.SITE_URL?.trim() ||
  process.env.RENDER_EXTERNAL_URL?.trim() ||
  vercelUrl;
if (!configuredUrl && process.env.NODE_ENV === "production") {
  throw new Error("Set SITE_URL or provide the public frontend URL through Vercel or Render.");
}
export const siteUrl = new URL(configuredUrl ?? "http://localhost:3000");
if (
  !["http:", "https:"].includes(siteUrl.protocol) ||
  siteUrl.username || siteUrl.password || siteUrl.search || siteUrl.hash ||
  siteUrl.pathname !== "/" ||
  (process.env.NODE_ENV === "production" && siteUrl.protocol !== "https:" &&
    !["localhost", "127.0.0.1", "[::1]"].includes(siteUrl.hostname))
) {
  throw new Error("SITE_URL must be the public HTTPS frontend origin without credentials or a path.");
}

export function localizedLanguageAlternates(path: string): Record<string, string> {
  const match = path.match(/^\/(pt|fr|es)(?=\/|$)(.*)$/);
  const contentPath = match ? match[2] || "/" : path;
  const localized = (prefix: string) => `${prefix}${contentPath === "/" ? "" : contentPath}` || "/";
  return {
    en: new URL(localized(""), siteUrl).href,
    "pt-BR": new URL(localized("/pt"), siteUrl).href,
    fr: new URL(localized("/fr"), siteUrl).href,
    es: new URL(localized("/es"), siteUrl).href,
    "x-default": new URL(localized(""), siteUrl).href,
  };
}

export function websiteMetadata(title: string, description: string, path: string, index = true): Metadata {
  const url = new URL(path, siteUrl);
  const image = {
    url: new URL("/opengraph-image", siteUrl).href,
    width: 1200,
    height: 630,
    alt: "Vervfy",
  };
  const contentPath = path.replace(/^\\/(?:pt|fr|es)(?=\\/|$)/, "") || "/";
  const hasLocalizedLandingPages = contentPath === "/" || contentPath === "/features";
  return {
    title,
    description,
    metadataBase: siteUrl,
    alternates: {
      canonical: url.href,
      ...(hasLocalizedLandingPages ? { languages: localizedLanguageAlternates(path) } : {}),
    },
    robots: { index, follow: true },
    openGraph: { type: "website", siteName: "Vervfy", title, description, url, images: [image] },
    twitter: { card: "summary_large_image", title, description, images: [image] },
  };
}
