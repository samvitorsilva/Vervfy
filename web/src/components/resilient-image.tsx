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
  const retriedRef = useRef(false);
  const nearViewportRef = useRef(false);
  const [refreshVersion, setRefreshVersion] = useState(0);
  const imageRef = useRef<HTMLImageElement>(null);

  useEffect(() => {
    let active = true;
    let objectUrl: string | null = null;
    let observer: IntersectionObserver | null = null;

    const showOriginal = () => {
      if (active) setImageSrc(src);
    };

    const loadArtwork = () => {
      if (!cacheAccountId) {
        showOriginal();
        return;
      }
      void getPrivateArtwork(cacheAccountId, src).then((blob) => {
        if (!active) return;
        if (blob) {
          objectUrl = URL.createObjectURL(blob);
          setImageSrc(objectUrl);
        } else {
          showOriginal();
        }
      });
    };

    if (!cacheAccountId || nearViewportRef.current) {
      loadArtwork();
    } else {
      const element = imageRef.current;
      if (!element || typeof IntersectionObserver === "undefined") {
        loadArtwork();
      } else {
        observer = new IntersectionObserver(
          (entries) => {
            if (!entries.some((entry) => entry.isIntersecting)) return;
            nearViewportRef.current = true;
            observer?.disconnect();
            loadArtwork();
          },
          { rootMargin: "400px" },
        );
        observer.observe(element);
      }
    }

    const onSessionEnd = () => {
      active = false;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
      setImageSrc(fallbackSrc);
      imageRef.current?.classList.add("media-image-ready");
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
      imageRef.current?.classList.remove("media-image-ready");
      setImageSrc(fallbackSrc);
      setRefreshVersion((version) => version + 1);
    };
    window.addEventListener(PRIVATE_ARTWORK_INVALIDATED, onArtworkInvalidated);
    return () => {
      active = false;
      observer?.disconnect();
      window.removeEventListener(SESSION_ENDED, onSessionEnd);
      window.removeEventListener(PRIVATE_ARTWORK_INVALIDATED, onArtworkInvalidated);
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [cacheAccountId, src, fallbackSrc, refreshVersion]);

  return (
    <img
      ref={imageRef}
      className={`${className ?? ""} media-image`}
      src={imageSrc}
      alt=""
      width={300}
      height={300}
      loading="lazy"
      decoding="async"
      onLoad={(event) => event.currentTarget.classList.add("media-image-ready")}
      onError={() => {
        if (imageSrc === fallbackSrc) {
          imageRef.current?.classList.add("media-image-ready");
          return;
        }
        if (!retriedRef.current) {
          retriedRef.current = true;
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
