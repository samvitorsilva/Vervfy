"use client";

import { useEffect, useState } from "react";
import { usePathname } from "next/navigation";
import { useLanguage } from "@/lib/i18n";
import {
  capturePublicPageView,
  getAnalyticsConsent,
  saveAnalyticsConsent,
  type PublicPage,
} from "@/lib/analytics";

const copy = {
  en: {
    title: "Your privacy choices",
    body: "Allow anonymous product analytics to help improve Vervfy. We only measure public-page categories. No account or music-library details are sent.",
    accept: "Allow analytics",
    reject: "No thanks",
    manage: "Privacy choices",
    policy: "Privacy policy",
  },
  "pt-BR": {
    title: "Suas opções de privacidade",
    body: "Permita análises anônimas do produto para ajudar a melhorar a Vervfy. Medimos apenas categorias de páginas públicas. Nenhum dado da conta ou da biblioteca musical é enviado.",
    accept: "Permitir análises",
    reject: "Não, obrigado",
    manage: "Opções de privacidade",
    policy: "Política de privacidade",
  },
  fr: {
    title: "Vos choix de confidentialité",
    body: "Autorisez des analyses anonymes du produit pour contribuer à améliorer Vervfy. Nous mesurons uniquement les catégories de pages publiques. Aucune donnée du compte ou de la bibliothèque musicale n’est envoyée.",
    accept: "Autoriser l’analyse",
    reject: "Non merci",
    manage: "Choix de confidentialité",
    policy: "Politique de confidentialité",
  },
  es: {
    title: "Tus opciones de privacidad",
    body: "Permite analítica anónima del producto para ayudar a mejorar Vervfy. Solo medimos categorías de páginas públicas. No se envían datos de la cuenta ni de la biblioteca musical.",
    accept: "Permitir analítica",
    reject: "No, gracias",
    manage: "Opciones de privacidad",
    policy: "Política de privacidad",
  },
} as const;

function publicPage(pathname: string): PublicPage | null {
  const path = pathname.replace(/^\/(?:pt|fr|es)(?=\/|$)/, "") || "/";
  if (path === "/") return "home";
  if (path === "/features") return "features";
  if (path === "/privacy") return "privacy";
  if (path === "/terms") return "terms";
  if (path === "/credits") return "credits";
  return null;
}

export default function AnalyticsConsent() {
  const pathname = usePathname();
  const { language } = useLanguage();
  const [choice, setChoice] = useState<"accepted" | "rejected" | null>(null);
  const [open, setOpen] = useState(false);
  const labels = copy[language] ?? copy.en;

  useEffect(() => {
    const savedChoice = getAnalyticsConsent();
    setChoice(savedChoice);
    if (savedChoice === null) setOpen(true);
  }, []);

  useEffect(() => {
    if (choice !== "accepted") return;
    const page = publicPage(pathname);
    if (page) capturePublicPageView(page, language);
  }, [choice, language, pathname]);

  const choose = (next: "accepted" | "rejected") => {
    saveAnalyticsConsent(next);
    setChoice(next);
    setOpen(false);
  };

  return (
    <>
      <button
        type="button"
        className="analytics-privacy-trigger"
        onClick={() => setOpen(true)}
        aria-haspopup="dialog"
      >
        {labels.manage}
      </button>
      {open && (
        <div className="analytics-consent-backdrop">
          <section
            className="analytics-consent-panel"
            role="dialog"
            aria-modal="true"
            aria-labelledby="analytics-consent-title"
          >
            <h2 id="analytics-consent-title">{labels.title}</h2>
            <p>{labels.body}</p>
            <a href={language === "pt-BR" ? "/pt/privacy" : language === "en" ? "/privacy" : `/${language}/privacy`}>
              {labels.policy}
            </a>
            <div className="analytics-consent-actions">
              <button type="button" className="analytics-consent-secondary" onClick={() => choose("rejected")}>
                {labels.reject}
              </button>
              <button type="button" className="analytics-consent-primary" onClick={() => choose("accepted")}>
                {labels.accept}
              </button>
            </div>
          </section>
        </div>
      )}
    </>
  );
}
