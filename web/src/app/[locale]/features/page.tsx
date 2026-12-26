import { notFound } from "next/navigation";
import type { Metadata } from "next";
import FeaturesPage from "@/components/features-page";
import { LanguageProvider } from "@/lib/i18n";
import { featuresContent } from "@/lib/features-content";
import { MARKETING_LOCALES, languageForMarketingLocale } from "@/lib/marketing-locales";
import { siteUrl, websiteMetadata } from "@/lib/site-metadata";
import "@/app/features/features.css";

type Props = { params: Promise<{ locale: string }> };

export function generateStaticParams() {
  return MARKETING_LOCALES.map((locale) => ({ locale }));
}

export async function generateMetadata({ params }: Props): Promise<Metadata> {
  const { locale } = await params;
  const language = languageForMarketingLocale(locale);
  if (!language) return {};
  const { title, description } = featuresContent[language];
  return websiteMetadata(title, description, `/${locale}/features`);
}

export default async function LocalizedFeaturesPage({ params }: Props) {
  const { locale } = await params;
  const language = languageForMarketingLocale(locale);
  if (!language) notFound();

  const { title, description, sections } = featuresContent[language];
  const pageUrl = new URL(`/${locale}/features`, siteUrl).href;
  const structuredData = {
    "@context": "https://schema.org",
    "@graph": [
      {
        "@type": "WebSite",
        "@id": new URL("/#website", siteUrl).href,
        name: "Vervfy",
        url: new URL(`/${locale}`, siteUrl).href,
        inLanguage: language,
      },
      {
        "@type": "WebPage",
        "@id": `${pageUrl}#webpage`,
        url: pageUrl,
        name: title,
        description,
        isPartOf: { "@id": new URL("/#website", siteUrl).href },
        about: { "@id": new URL("/#software", siteUrl).href },
        inLanguage: language,
      },
      {
        "@type": "SoftwareApplication",
        "@id": new URL("/#software", siteUrl).href,
        name: "Vervfy",
        url: new URL(`/${locale}`, siteUrl).href,
        description,
        applicationCategory: "MultimediaApplication",
        applicationSubCategory: "Personal music player and MP3 library",
        operatingSystem: "Web",
        browserRequirements: "A modern web browser with JavaScript enabled",
        isAccessibleForFree: true,
        featureList: sections.map(([heading]) => heading),
        inLanguage: language,
      },
    ],
  };

  return (
    <LanguageProvider initialLanguage={language} fixedLanguage>
      <script
        type="application/ld+json"
        dangerouslySetInnerHTML={{
          __html: JSON.stringify(structuredData).replace(/</g, "\\u003c"),
        }}
      />
      <FeaturesPage localePrefix={`/${locale}`} />
    </LanguageProvider>
  );
}
