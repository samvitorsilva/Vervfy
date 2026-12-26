"use client";

import { useLayoutEffect, useRef } from "react";
import { usePlayerStore } from "@/store/player-store";
import { installPlaybackController } from "@/lib/playback-controller";
import LiquidGlass from "@/components/liquid-glass";

/**
 * Mount only while the authenticated player is active. Public marketing pages
 * should not initialize audio playback or the artwork glass effect.
 */
export default function PlayerRuntime() {
  const audioRef = useRef<HTMLAudioElement>(null);
  const standbyAudioRef = useRef<HTMLAudioElement>(null);
  const setAudioElement = usePlayerStore((store) => store.setAudioElement);

  useLayoutEffect(() => {
    const audioElement = audioRef.current;
    const standbyAudioElement = standbyAudioRef.current;
    if (!audioElement || !standbyAudioElement) return;

    try {
      const saved = window.localStorage.getItem("vervfy:crossfade");
      const value: unknown = saved ? JSON.parse(saved) : null;
      if (
        value &&
        typeof value === "object" &&
        "enabled" in value &&
        typeof value.enabled === "boolean" &&
        "seconds" in value &&
        typeof value.seconds === "number"
      ) {
        usePlayerStore.getState().setCrossfade(value.enabled, value.seconds);
      }
    } catch {
      /* Keep the default playback preference. */
    }

    setAudioElement(audioElement);
    const disposePlaybackController = installPlaybackController(
      audioElement,
      standbyAudioElement,
    );

    return () => {
      disposePlaybackController();
      setAudioElement(null);
    };
  }, [setAudioElement]);

  return (
    <>
      <LiquidGlass />
      <audio
        ref={audioRef}
        crossOrigin="anonymous"
        preload="metadata"
        playsInline
        hidden
      />
      <audio
        ref={standbyAudioRef}
        crossOrigin="anonymous"
        preload="none"
        playsInline
        hidden
      />
    </>
  );
}
