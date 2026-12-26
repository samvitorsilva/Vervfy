import type { Metadata } from "next";
import { cookies, headers } from "next/headers";
import Homepage from "@/components/homepage";
import { siteUrl, websiteMetadata } from "@/lib/site-metadata";

import { homepageFeatures, homepageSeo } from "@/lib/homepage-seo";
import { languageFromAcceptLanguage, languageFromLocale } from "@/lib/language";

async function homepageLanguage() {
  return languageFromLocale((await cookies()).get("vervfy-language")?.value) ??
    languageFromAcceptLanguage((await headers()).get("accept-language"));
}

export async function generateMetadata(): Promise<Metadata> {
  const { title, description } = homepageSeo[await homepageLanguage()];
  return {
    ...websiteMetadata(title, description, "/"),
    title: { absolute: title },
  };
}

export default async function HomePage() {
  const language = await homepageLanguage();
  const { description } = homepageSeo[language];
  const structuredData = {
    "@context": "https://schema.org",
    "@graph": [
      {
        "@type": "WebSite",
        "@id": new URL("/#website", siteUrl).href,
        name: "Vervfy",
        url: new URL("/", siteUrl).href,
        inLanguage: language,
      },
      {
        "@type": "SoftwareApplication",
        "@id": new URL("/#software", siteUrl).href,
        name: "Vervfy",
        url: new URL("/", siteUrl).href,
        applicationCategory: "MultimediaApplication",
        operatingSystem: "Web",
        description,
        inLanguage: language,
        featureList: homepageFeatures[language],
      },
    ],
  };

  return (
    <>
      <script
        type="application/ld+json"
        dangerouslySetInnerHTML={{
          __html: JSON.stringify(structuredData).replace(/</g, "\\u003c"),
        }}
      />
      <Homepage />
    </>
  );
}
