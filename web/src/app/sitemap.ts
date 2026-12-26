import type { MetadataRoute } from "next";
import { siteUrl } from "@/lib/site-metadata";

export default function sitemap(): MetadataRoute.Sitemap {
  return ["/", "/features", "/pt", "/pt/features", "/fr", "/fr/features", "/es", "/es/features", "/privacy", "/terms", "/credits"].map((path) => ({
    url: new URL(path, siteUrl).href,
  }));
}
