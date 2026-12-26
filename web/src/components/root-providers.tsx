"use client";

import * as React from "react";
import { useEffect, useRef, type ComponentType, type ReactNode } from "react";
import { usePlayerStore } from "@/store/player-store";
import { installPlaybackController } from "@/lib/playback-controller";
import LiquidGlass from "@/components/liquid-glass";
import ServiceWorkerRegistration from "@/components/service-worker-registration";
import LaunchScreen from "@/components/launch-screen";
import { LanguageProvider, type Language } from "@/lib/i18n";
import AnalyticsConsent from "@/components/analytics-consent";

// React 19.3 ships this stable component; the installed React 19 type package lags it.
const PageTransition = (React as typeof React & { ViewTransition: ComponentType<{ children: ReactNode; name: string }> }).ViewTransition;

export default function RootProviders({
  children,
  initialLanguage,
  fixedLanguage = false,
}: {
  children: ReactNode;
  initialLanguage: Language;
  fixedLanguage?: boolean;
}) {
  const audioRef = useRef<HTMLAudioElement>(null);
  const standbyAudioRef = useRef<HTMLAudioElement>(null);
  const setAudioElement = usePlayerStore((store) => store.setAudioElement);

  useEffect(() => {
    const audioElement = audioRef.current;
    const standbyAudioElement = standbyAudioRef.current;
    if (!audioElement || !standbyAudioElement) return;
    try {
      const saved = window.localStorage.getItem("vervfy:crossfade");
      const value: unknown = saved ? JSON.parse(saved) : null;
      if (value && typeof value === "object" && "enabled" in value && typeof value.enabled === "boolean" && "seconds" in value && typeof value.seconds === "number") {
        usePlayerStore.getState().setCrossfade(value.enabled, value.seconds);
      }
    } catch { /* Keep the default playback preference. */ }
    setAudioElement(audioElement);
    const disposePlaybackController = installPlaybackController(audioElement, standbyAudioElement);
    return () => {
      disposePlaybackController();
      setAudioElement(null);
    };
  }, [setAudioElement]);

  useEffect(() => {
    let openTimer: ReturnType<typeof setTimeout> | undefined;
    let resetTimer: ReturnType<typeof setTimeout> | undefined;
    const onPointerOver = (event: PointerEvent) => {
      if (!(event.target instanceof Element) || !event.target.closest(".rail-btn[data-tip]")) return;
      if (event.relatedTarget instanceof Element && event.target.closest(".rail-btn[data-tip]") === event.relatedTarget.closest(".rail-btn[data-tip]")) return;
      clearTimeout(resetTimer);
      openTimer = setTimeout(() => document.documentElement.classList.add("tooltip-warm"), 300);
    };
    const onPointerOut = (event: PointerEvent) => {
      if (!(event.target instanceof Element) || !event.target.closest(".rail-btn[data-tip]")) return;
      if (event.relatedTarget instanceof Element && event.target.closest(".rail-btn[data-tip]") === event.relatedTarget.closest(".rail-btn[data-tip]")) return;
      clearTimeout(openTimer);
      resetTimer = setTimeout(() => document.documentElement.classList.remove("tooltip-warm"), 700);
    };
    document.addEventListener("pointerover", onPointerOver);
    document.addEventListener("pointerout", onPointerOut);
    return () => {
      clearTimeout(openTimer);
      clearTimeout(resetTimer);
      document.removeEventListener("pointerover", onPointerOver);
      document.removeEventListener("pointerout", onPointerOut);
      document.documentElement.classList.remove("tooltip-warm");
    };
  }, []);

  return (
    <LanguageProvider initialLanguage={initialLanguage} fixedLanguage={fixedLanguage}>
      <ServiceWorkerRegistration />
      <LaunchScreen />
      <LiquidGlass />
      <PageTransition name="page">{children}</PageTransition>
      <AnalyticsConsent />
      <audio ref={audioRef} crossOrigin="anonymous" preload="metadata" playsInline hidden />
      <audio ref={standbyAudioRef} crossOrigin="anonymous" preload="none" playsInline hidden />
    </LanguageProvider>
  );
}
