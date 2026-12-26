import type { Language } from "@/lib/language";

export const MARKETING_LOCALES = ["pt", "fr", "es"] as const;
export type MarketingLocale = (typeof MARKETING_LOCALES)[number];

const localeLanguages: Record<MarketingLocale, Language> = {
  pt: "pt-BR",
  fr: "fr",
  es: "es",
};

export function languageForMarketingLocale(locale: string): Language | null {
  return locale in localeLanguages
    ? localeLanguages[locale as MarketingLocale]
    : null;
}
