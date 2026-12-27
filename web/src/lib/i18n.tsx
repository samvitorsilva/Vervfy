"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useState, useSyncExternalStore, type ReactNode } from "react";
import { featuresContent } from "@/lib/features-content";
import { homepageSeo } from "@/lib/homepage-seo";
import { usePathname, useRouter } from "next/navigation";
import { languageFromLocale, type Language } from "@/lib/language";
import { loadLanguageDictionary, type LanguageDictionary } from "./language-dictionaries";

export type { Language } from "@/lib/language";



interface LanguageContextValue {
  language: Language;
  setLanguage: (language: Language) => Promise<void>;
  t: (text: string) => string;
  translateError: (message: string, fallback: string) => string;
}

const LanguageContext = createContext<LanguageContextValue>({
  language: "en",
  setLanguage: async () => undefined,
  t: (text) => text,
  translateError: (message, fallback) => message || fallback,
});

let activeLanguage: Language | null = null;
const languageListeners = new Set<() => void>();
const pageMetadata: Record<string, readonly [string, string]> = {
  "/": ["Your personal cloud music player for your own MP3 collection.", "Upload your music, organize playlists and favorites, and find lyrics and artist details in one place."],
  "/login": ["Log in", "Log in to your Vervfy account to access your music library."],
  "/register": ["Create an account", "Create a Vervfy account to organize and listen to your music library."],
  "/forgot-password": ["Forgot password", "Request secure password reset instructions for your Vervfy account."],
  "/reset-password": ["Reset password", "Choose a new password for your Vervfy account."],
  "/credits": ["Credits and data sources", "Attribution, licenses, and data sources used by Vervfy."],
  "/privacy": ["Privacy Policy", "How Vervfy handles account, library, and device information."],
  "/terms": ["Terms and Conditions", "Terms for using the Vervfy music library service."],
};

function subscribeLanguage(listener: () => void): () => void {
  languageListeners.add(listener);
  return () => languageListeners.delete(listener);
}

function currentLanguage(fallback: Language): Language {
  if (activeLanguage) return activeLanguage;
  if (typeof window === "undefined") return fallback;

  try {
    const saved = languageFromLocale(window.localStorage.getItem("vervfy:language"));
    if (saved) return saved;
  } catch (error) {
    console.warn("Could not read the saved language preference.", error);
  }
  return fallback;
}

function updateLanguage(language: Language): void {
  if (activeLanguage === language) return;
  activeLanguage = language;
  for (const listener of languageListeners) listener();
}

export function LanguageProvider({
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
  const pathname = usePathname();
  const router = useRouter();
  const getLanguage = useCallback(
    () => fixedLanguage ? initialLanguage : currentLanguage(initialLanguage),
    [fixedLanguage, initialLanguage],
  );
  const getServerLanguage = useCallback(() => initialLanguage, [initialLanguage]);
  const language = useSyncExternalStore(
    subscribeLanguage,
    getLanguage,
    getServerLanguage,
  );
  const [dictionary, setDictionary] = useState<LanguageDictionary>(initialDictionary);

  const setLanguage = useCallback(async (next: Language) => {
    if (fixedLanguage) {
      try {
        window.localStorage.setItem("vervfy:language", next);
      } catch (error) {
        console.warn("Could not save the language preference in this browser.", error);
      }
      document.cookie = `vervfy-language=${next}; Path=/; Max-Age=31536000; SameSite=Lax${window.location.protocol === "https:" ? "; Secure" : ""}`;
      document.documentElement.lang = next;
      const basePath = pathname.replace(/^\/(?:pt|fr|es)(?=\/|$)/, "") || "/";
      const prefix = next === "en" ? "" : next === "pt-BR" ? "/pt" : `/${next}`;
      router.push(`${prefix}${basePath === "/" ? "" : basePath}` || "/");
      return;
    }
    const nextDictionary = await loadLanguageDictionary(next);
    try {
      window.localStorage.setItem("vervfy:language", next);
    } catch (error) {
      console.warn("Could not save the language preference in this browser.", error);
    }
    document.cookie = `vervfy-language=${next}; Path=/; Max-Age=31536000; SameSite=Lax${window.location.protocol === "https:" ? "; Secure" : ""}`;
    document.documentElement.lang = next;
    setDictionary(nextDictionary);
    updateLanguage(next);
  }, [fixedLanguage, pathname, router]);

  const t = useCallback(
    (text: string) => {
      if (language === "pt-BR") return dictionary.portuguese?.[text] ?? text;
      if (language === "fr") return dictionary.frenchSpanish?.[text]?.[0] ?? text;
      if (language === "es") return dictionary.frenchSpanish?.[text]?.[1] ?? text;
      return text;
    },
    [language, dictionary],
  );
  const translateError = useCallback(
    (message: string, fallback: string) => {
      const hasTranslation = Boolean(message) && (
        language === "pt-BR"
          ? Object.hasOwn(dictionary.portuguese ?? {}, message)
          : language === "fr" || language === "es"
            ? Object.hasOwn(dictionary.frenchSpanish ?? {}, message)
            : true
      );
      return hasTranslation ? t(message) : t(fallback);
    },
    [language, t, dictionary],
  );

  useEffect(() => {
    document.documentElement.lang = language;
    const contentPath = pathname.replace(/^\/(?:pt|fr|es)(?=\/|$)/, "") || "/";
    const [title, description] =
      pageMetadata[contentPath] ?? ["Page not found", "The requested Vervfy page could not be found."];
    const translatedTitle = contentPath === "/" ? homepageSeo[language].title : `${contentPath === "/features" ? featuresContent[language].title : t(title)} | Vervfy`;
    const translatedDescription = contentPath === "/" ? homepageSeo[language].description : contentPath === "/features" ? featuresContent[language].description : t(description);
    const applyMetadata = () => {
      if (contentPath === "/" || contentPath === "/features") {
        for (const selector of ['meta[property="og:description"]', 'meta[name="twitter:description"]']) {
          const element = document.querySelector(selector);
          if (element?.getAttribute("content") !== translatedDescription) element?.setAttribute("content", translatedDescription);
        }
        for (const selector of ['meta[property="og:title"]', 'meta[name="twitter:title"]']) {
          const element = document.querySelector(selector);
          if (element?.getAttribute("content") !== translatedTitle) element?.setAttribute("content", translatedTitle);
        }
      }
      if (document.title !== translatedTitle) document.title = translatedTitle;
      const meta = document.querySelector('meta[name="description"]');
      if (meta?.getAttribute("content") !== translatedDescription) {
        meta?.setAttribute("content", translatedDescription);
      }
    };
    applyMetadata();
    const observer = new MutationObserver(applyMetadata);
    observer.observe(document.head, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ["content"] });
    return () => observer.disconnect();
  }, [language, pathname, t]);

  const value = useMemo<LanguageContextValue>(
    () => ({ language, setLanguage, t, translateError }),
    [language, setLanguage, t, translateError],
  );

  return <LanguageContext.Provider value={value}>{children}</LanguageContext.Provider>;
}

export function useLanguage(): LanguageContextValue {
  return useContext(LanguageContext);
}

export function LanguageSelect({ className = "" }: { className?: string }) {
  const { language, setLanguage, t } = useLanguage();
  return (
    <label className={`language-select ${className}`.trim()}>
      <span>{t("Language")}</span>
      <select
        aria-label={t("Language")}
        value={language}
        onChange={(event) => {
          const nextLanguage = event.currentTarget.value;
          setLanguage(languageFromLocale(nextLanguage) ?? "en");
        }}
      >
        <option value="en">English</option>
        <option value="pt-BR">Português (Brasil)</option>
        <option value="fr">Français</option>
        <option value="es">Español</option>
      </select>
    </label>
  );
}
