import { cookies, headers } from "next/headers";
import FeaturesPage from "@/components/features-page";
import { featuresContent } from "@/lib/features-content";
import { languageFromAcceptLanguage, languageFromLocale } from "@/lib/language";
import { siteUrl, websiteMetadata } from "@/lib/site-metadata";
import "./features.css";

async function getPageLanguage() {
  const requestHeaders = await headers();
  return languageFromLocale(requestHeaders.get("x-vervfy-route-language")) ??
    languageFromLocale((await cookies()).get("vervfy-language")?.value) ??
    languageFromAcceptLanguage(requestHeaders.get("accept-language"));
}

export async function generateMetadata() {
  const language = await getPageLanguage();
  const { title, description } = featuresContent[language];
  return websiteMetadata(title, description, "/features");
}

export default async function FeaturesRoute() {
  const language = await getPageLanguage();
  const { title, description, sections } = featuresContent[language];
  const pageUrl = new URL("/features", siteUrl).href;
  const structuredData = {
    "@context": "https://schema.org",
    "@graph": [
      {
        "@type": "WebSite",
        "@id": new URL("/#website", siteUrl).href,
        "name": "Vervfy",
        "url": siteUrl.href,
        "inLanguage": language
      },
      {
        "@type": "WebPage",
        "@id": `${pageUrl}#webpage`,
        "url": pageUrl,
        "name": title,
        "description": description,
        "isPartOf": { "@id": new URL("/#website", siteUrl).href },
        "about": { "@id": new URL("/#software", siteUrl).href },
        "inLanguage": language
      },
      {
        "@type": "SoftwareApplication",
        "@id": new URL("/#software", siteUrl).href,
        "name": "Vervfy",
        "url": siteUrl.href,
        "description": description,
        "applicationCategory": "MultimediaApplication",
        "applicationSubCategory": "Personal music player and MP3 library",
        "operatingSystem": "Web",
        "browserRequirements": "A modern web browser with JavaScript enabled",
        "isAccessibleForFree": true,
        "featureList": sections.map(([heading]) => heading),
        "inLanguage": language
      }
    ]
  };

  return (
    <>
      <script
        type="application/ld+json"
        dangerouslySetInnerHTML={{
          __html: JSON.stringify(structuredData).replace(/</g, "\\u003c")
        }}
      />
      <FeaturesPage />
    </>
  );
}
