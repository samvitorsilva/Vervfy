import { notFound } from "next/navigation";
import PrivacyPolicyContent from "@/components/privacy-policy-content";
import { LanguageProvider } from "@/lib/i18n";
import { MARKETING_LOCALES, languageForMarketingLocale } from "@/lib/marketing-locales";
import { pageMetadata } from "@/lib/page-metadata";

type Props = { params: Promise<{ locale: string }> };

export function generateStaticParams() {
  return MARKETING_LOCALES.map((locale) => ({ locale }));
}

export async function generateMetadata({ params }: Props) {
  const { locale } = await params;
  if (!languageForMarketingLocale(locale)) return {};
  return pageMetadata("/privacy");
}

export default async function LocalizedPrivacyPolicyPage({ params }: Props) {
  const { locale } = await params;
  const language = languageForMarketingLocale(locale);
  if (!language) notFound();

  return (
    <LanguageProvider initialLanguage={language} fixedLanguage>
      <PrivacyPolicyContent />
    </LanguageProvider>
  );
}
