"use client";

import { useEffect, useRef, useState } from "react";
import {
  getPrivateArtwork,
  PRIVATE_ARTWORK_INVALIDATED,
} from "@/lib/private-artwork-cache";
import { SESSION_ENDED } from "@/lib/session-events";

export default function ResilientImage({
  src,
  fallbackSrc,
  className,
  cacheAccountId,
}: {
  src: string;
  fallbackSrc: string;
  className?: string;
  cacheAccountId?: string | null;
}) {
  const [imageSrc, setImageSrc] = useState(cacheAccountId ? fallbackSrc : src);
  const [retried, setRetried] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [nearViewport, setNearViewport] = useState(false);
  const [refreshVersion, setRefreshVersion] = useState(0);
  const imageRef = useRef<HTMLImageElement>(null);

  useEffect(() => {
    if (!cacheAccountId) return;
    const element = imageRef.current;
    if (!element || typeof IntersectionObserver === "undefined") {
      const frame = requestAnimationFrame(() => setNearViewport(true));
      return () => cancelAnimationFrame(frame);
    }
    const observer = new IntersectionObserver(
      (entries) => {
        if (!entries.some((entry) => entry.isIntersecting)) return;
        setNearViewport(true);
        observer.disconnect();
      },
      { rootMargin: "160px" },
    );
    observer.observe(element);
    return () => observer.disconnect();
  }, [cacheAccountId, src]);

  useEffect(() => {
    if (cacheAccountId && !nearViewport) return;
    let active = true;
    let objectUrl: string | null = null;
    const showOriginal = () => {
      if (active) setImageSrc(src);
    };
    if (!cacheAccountId) {
      showOriginal();
    } else {
      void getPrivateArtwork(cacheAccountId, src).then((blob) => {
        if (!active) return;
        if (blob) {
          objectUrl = URL.createObjectURL(blob);
          setImageSrc(objectUrl);
        } else {
          showOriginal();
        }
      });
    }
    const onSessionEnd = () => {
      active = false;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
      setImageSrc(fallbackSrc);
      setLoaded(true);
    };
    window.addEventListener(SESSION_ENDED, onSessionEnd);
    const onArtworkInvalidated = (event: Event) => {
      const detail = (event as CustomEvent<{ accountId?: string; trackId?: string }>).detail;
      if (detail?.accountId !== cacheAccountId || !detail.trackId) return;
      if (
        !new URL(src, window.location.href).pathname.startsWith(
          `/api/tracks/${encodeURIComponent(detail.trackId)}/cover`,
        )
      ) return;
      if (objectUrl) {
        URL.revokeObjectURL(objectUrl);
        objectUrl = null;
      }
      setLoaded(false);
      setImageSrc(fallbackSrc);
      setRefreshVersion((version) => version + 1);
    };
    window.addEventListener(PRIVATE_ARTWORK_INVALIDATED, onArtworkInvalidated);
    return () => {
      active = false;
      window.removeEventListener(SESSION_ENDED, onSessionEnd);
      window.removeEventListener(PRIVATE_ARTWORK_INVALIDATED, onArtworkInvalidated);
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [nearViewport, cacheAccountId, src, fallbackSrc, refreshVersion]);

  return (
    <img
      ref={imageRef}
      className={`${className ?? ""} media-image${loaded ? " media-image-ready" : ""}`}
      src={imageSrc}
      alt=""
      loading="lazy"
      decoding="async"
      onLoad={() => setLoaded(true)}
      onError={() => {
        if (imageSrc === fallbackSrc) {
          setLoaded(true);
          return;
        }
        if (!retried) {
          setRetried(true);
          try {
            const retryUrl = new URL(src, window.location.href);
            retryUrl.searchParams.set("vervfy-retry", String(Date.now()));
            setImageSrc(retryUrl.href);
          } catch {
            setImageSrc(fallbackSrc);
          }
          return;
        }
        setImageSrc(fallbackSrc);
      }}
    />
  );
}
