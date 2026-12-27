"use client";

import * as React from "react";
import { useEffect, type ComponentType, type ReactNode } from "react";
import ServiceWorkerRegistration from "@/components/service-worker-registration";
import LaunchScreen from "@/components/launch-screen";
import { LanguageProvider, type Language } from "@/lib/i18n";
import type { LanguageDictionary } from "@/lib/language-dictionaries";
import AnalyticsConsent from "@/components/analytics-consent";

// React 19.3 ships this stable component; the installed React 19 type package lags it.
const PageTransition = (React as typeof React & { ViewTransition: ComponentType<{ children: ReactNode; name: string }> }).ViewTransition;

export default function RootProviders({
  children,
  initialLanguage,
  fixedLanguage = false,
  initialDictionary,
}: {
  children: ReactNode;
  initialLanguage: Language;
  fixedLanguage?: boolean;
  initialDictionary: LanguageDictionary;
}) {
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
    <LanguageProvider initialLanguage={initialLanguage} initialDictionary={initialDictionary} fixedLanguage={fixedLanguage}>
      <ServiceWorkerRegistration />
      <LaunchScreen />
      <PageTransition name="page">{children}</PageTransition>
      <AnalyticsConsent />
    </LanguageProvider>
  );
}
