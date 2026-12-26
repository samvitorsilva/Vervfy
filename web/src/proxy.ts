import { NextResponse, type NextRequest } from "next/server";

export function proxy(request: NextRequest) {
  const nonce = Buffer.from(crypto.randomUUID()).toString("base64");
  const isDevelopment = process.env.NODE_ENV === "development";
  const developmentBackendOrigin =
    isDevelopment && process.env.BACKEND_URL
      ? new URL(process.env.BACKEND_URL).origin
      : null;
  const mediaSources = ["'self'", "blob:", "https://*.supabase.co"];
  const connectSources = ["'self'", "https://*.supabase.co", "https://eu.i.posthog.com"];
  if (process.env.NODE_ENV === "production") {
    connectSources.push("wss://vervfy.onrender.com");
  }
  if (developmentBackendOrigin) {
    mediaSources.push(developmentBackendOrigin);
    connectSources.push(developmentBackendOrigin);
  }
  const csp = [
    "default-src 'self'",
    "base-uri 'self'",
    "object-src 'none'",
    "frame-ancestors 'none'",
    "form-action 'self'",
    `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'${isDevelopment ? " 'unsafe-eval'" : ""}`,
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src 'self' https://fonts.gstatic.com data:",
    "img-src 'self' data: blob: https://*.theaudiodb.com https://theaudiodb.com https://coverartarchive.org https://*.archive.org https://archive.org https://*.supabase.co",
    `media-src ${mediaSources.join(" ")}`,
    `connect-src ${connectSources.join(" ")}`,
    "worker-src 'self' blob:",
    "manifest-src 'self'",
  ].join("; ");
  const pathname = request.nextUrl.pathname;
  const localeMatch = pathname.match(/^\/(pt|fr|es)(?=\/|$)/i);
  const locale = localeMatch?.[1]?.toLowerCase();

  // Locale URLs are authoritative. Normalize case so /PT and /pt resolve identically.
  if (localeMatch && localeMatch[1] !== locale) {
    const canonicalUrl = request.nextUrl.clone();
    canonicalUrl.pathname = pathname.replace(/^\/(pt|fr|es)(?=\/|$)/i, "/" + locale);
    return NextResponse.redirect(canonicalUrl, 308);
  }

  const requestHeaders = new Headers(request.headers);
  requestHeaders.delete("x-vervfy-route-language");
  if (locale) requestHeaders.set("x-vervfy-route-language", locale === "pt" ? "pt-BR" : locale);
  requestHeaders.set("x-nonce", nonce);
  requestHeaders.set("Content-Security-Policy", csp);

  const response = NextResponse.next({ request: { headers: requestHeaders } });
  response.headers.set("Content-Security-Policy", csp);
  return response;
}

export const config = {
  matcher: [
    {
      source: "/((?!api|backend-auth|logout|_next/static|_next/image|favicon.ico|sw.js).*)",
      missing: [
        { type: "header", key: "next-router-prefetch" },
        { type: "header", key: "purpose", value: "prefetch" },
      ],
    },
  ],
};
