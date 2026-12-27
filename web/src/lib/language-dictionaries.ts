import type { Language } from "./language";

export interface LanguageDictionary {
  portuguese: Record<string, string> | null;
  frenchSpanish: Record<string, readonly [string, string]> | null;
}

export async function loadLanguageDictionary(language: Language): Promise<LanguageDictionary> {
  if (language === "pt-BR") {
    const { translations } = await import("./translations/pt");
    return { portuguese: translations, frenchSpanish: null };
  }
  if (language === "fr" || language === "es") {
    const { frenchSpanishTranslations } = await import("./translations/fr-es");
    return { portuguese: null, frenchSpanish: frenchSpanishTranslations };
  }
  return { portuguese: null, frenchSpanish: null };
}
