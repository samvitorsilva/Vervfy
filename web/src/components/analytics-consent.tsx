"use client";

import { useEffect, useRef, useState } from "react";
import { usePathname } from "next/navigation";
import { useLanguage } from "@/lib/i18n";
import {
  captureAccountEvent,
  capturePublicPageView,
  getAnalyticsConsent,
  saveAnalyticsConsent,
  type PublicPage,
} from "@/lib/analytics";

const copy = {
  en: {
    title: "Your privacy choices",
    body: "Allow privacy-preserving analytics to improve Vervfy. We measure public-page categories and successful sign-ups and logins using a pseudonymous account identifier. No usernames, emails, or music-library details are sent.",
    accept: "Allow analytics",
    reject: "No thanks",
    manage: "Privacy choices",
    policy: "Privacy policy",
  },
  "pt-BR": {
    title: "Suas opções de privacidade",
    body: "Permita análises de produto que preservam a privacidade. Medimos categorias de páginas públicas e cadastros e logins bem-sucedidos com um identificador pseudônimo. Não enviamos nomes de usuário, e-mails ou dados da biblioteca musical.",
    accept: "Permitir análises",
    reject: "Não, obrigado",
    manage: "Opções de privacidade",
    policy: "Política de privacidade",
  },
  fr: {
    title: "Vos choix de confidentialité",
    body: "Autorisez des analyses du produit respectueuses de la vie privée. Nous mesurons les catégories de pages publiques ainsi que les inscriptions et connexions réussies à l’aide d’un identifiant pseudonyme. Aucun nom d’utilisateur, e-mail ni contenu de bibliothèque musicale n’est envoyé.",
    accept: "Autoriser l’analyse",
    reject: "Non merci",
    manage: "Choix de confidentialité",
    policy: "Politique de confidentialité",
  },
  es: {
    title: "Tus opciones de privacidad",
    body: "Permite analítica del producto que protege la privacidad. Medimos categorías de páginas públicas y registros e inicios de sesión correctos mediante un identificador seudónimo. No enviamos nombres de usuario, correos electrónicos ni datos de la biblioteca musical.",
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
  const [consentLoaded, setConsentLoaded] = useState(false);
  const [open, setOpen] = useState(false);
  const handledAuthMarker = useRef<string | null>(null);
  const labels = copy[language] ?? copy.en;

  useEffect(() => {
    const timer = window.setTimeout(() => {
      const savedChoice = getAnalyticsConsent();
      setChoice(savedChoice);
      setConsentLoaded(true);
      if (savedChoice === null) setOpen(true);
    }, 0);

    return () => window.clearTimeout(timer);
  }, []);

  useEffect(() => {
    if (choice !== "accepted") return;
    if (new URLSearchParams(window.location.search).has("vervfy_auth")) return;
    const page = publicPage(pathname);
    if (page) capturePublicPageView(page, language);
  }, [choice, language, pathname]);

  useEffect(() => {
    if (choice === null) return;
    const url = new URL(window.location.href);
    const marker = url.searchParams.get("vervfy_auth");
    if (marker !== "signup" && marker !== "login") {
      handledAuthMarker.current = null;
      return;
    }
    if (handledAuthMarker.current === marker) return;

    const clearMarker = () => {
      const current = new URL(window.location.href);
      current.searchParams.delete("vervfy_auth");
      window.history.replaceState(window.history.state, "", current.pathname + current.search + current.hash);
    };

    if (choice === "rejected") {
      clearMarker();
      handledAuthMarker.current = marker;
      return;
    }

    let cancelled = false;
    let retryTimer: ReturnType<typeof setTimeout> | undefined;
    let attempts = 0;
    const retryDelays = [1000, 2000, 4000, 8000, 15000];

    const verifyAndCapture = async () => {
      try {
        const response = await fetch("/api/me", {
          credentials: "same-origin",
          cache: "no-store",
        });
        if (!response.ok) {
          throw new Error(`session_http_${response.status}`);
        }
        const account = (await response.json()) as { id?: unknown };
        if (typeof account.id !== "string" || !account.id) {
          throw new Error("account_identifier_unavailable");
        }
        const queued = await captureAccountEvent(
          marker === "signup" ? "account_signed_up" : "account_logged_in",
          account.id,
          language,
        );
        if (!queued) throw new Error("account_event_not_queued");
        if (cancelled) return;
        handledAuthMarker.current = marker;
        clearMarker();
      } catch (error) {
        const reason = error instanceof Error ? error.message : "unknown_error";
        console.warn("[Vervfy analytics] Account event verification failed:", reason);
        if (cancelled) return;
        if (attempts >= retryDelays.length) return;
        const delay = retryDelays[attempts++];
        retryTimer = setTimeout(() => {
          if (!cancelled) void verifyAndCapture();
        }, delay);
      }
    };

    void verifyAndCapture();
    return () => {
      cancelled = true;
      if (retryTimer !== undefined) clearTimeout(retryTimer);
    };
  }, [choice, language, pathname]);

  const choose = (next: "accepted" | "rejected") => {
    saveAnalyticsConsent(next);
    setChoice(next);
    setOpen(false);
  };

  return (
    <>
      {consentLoaded && choice === null && (
        <button
          type="button"
          className="analytics-privacy-trigger"
          onClick={() => setOpen(true)}
          aria-haspopup="dialog"
        >
          {labels.manage}
        </button>
      )}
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
