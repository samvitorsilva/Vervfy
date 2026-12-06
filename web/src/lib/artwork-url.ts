export function trackThumbnailUrl(src: string, size: number): string {
  try {
    const url = new URL(src, "https://vervfy.invalid");
    if (!/^\/api\/tracks\/[^/]+\/cover$/.test(url.pathname)) return src;
    url.searchParams.set("size", String(size));
    return src.startsWith("/") ? `${url.pathname}${url.search}` : url.href;
  } catch {
    return src;
  }
}
