import type { Metadata } from "next";
import { notFound } from "next/navigation";
import Homepage from "@/components/homepage";
import { LanguageProvider } from "@/lib/i18n";
import { homepageFeatures, homepageSeo } from "@/lib/homepage-seo";
import { MARKETING_LOCALES, languageForMarketingLocale } from "@/lib/marketing-locales";
import { siteUrl, websiteMetadata } from "@/lib/site-metadata";

type Props = { params: Promise<{ locale: string }> };

export function generateStaticParams() {
  return MARKETING_LOCALES.map((locale) => ({ locale }));
}

export async function generateMetadata({ params }: Props): Promise<Metadata> {
  const { locale } = await params;
  const language = languageForMarketingLocale(locale);
  if (!language) return {};
  const { title, description } = homepageSeo[language];
  return {
    ...websiteMetadata(title, description, `/${locale}`),
    title: { absolute: title },
  };
}

export default async function LocalizedHomePage({ params }: Props) {
  const { locale } = await params;
  const language = languageForMarketingLocale(locale);
  if (!language) notFound();

  const pageUrl = new URL(`/${locale}`, siteUrl).href;
  const { description } = homepageSeo[language];
  const structuredData = {
    "@context": "https://schema.org",
    "@graph": [
      {
        "@type": "WebSite",
        "@id": new URL("/#website", siteUrl).href,
        name: "Vervfy",
        url: pageUrl,
        inLanguage: language,
      },
      {
        "@type": "SoftwareApplication",
        "@id": new URL("/#software", siteUrl).href,
        name: "Vervfy",
        url: pageUrl,
        applicationCategory: "MultimediaApplication",
        operatingSystem: "Web",
        description,
        inLanguage: language,
        featureList: homepageFeatures[language],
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
      <Homepage localePrefix={`/${locale}`} />
    </LanguageProvider>
  );
}
