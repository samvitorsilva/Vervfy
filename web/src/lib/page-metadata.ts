import { cookies, headers } from "next/headers";
import type { Metadata } from "next";
import { languageFromAcceptLanguage, languageFromLocale, type Language } from "@/lib/language";
import { websiteMetadata } from "@/lib/site-metadata";

const localizedTitles: Record<string, Record<Language, string>> = {
  "/forgot-password": {
    en: "Forgot password",
    "pt-BR": "Esqueceu a senha",
    fr: "Mot de passe oublié",
    es: "Contraseña olvidada",
  },
  "/reset-password": {
    en: "Reset password",
    "pt-BR": "Redefinir senha",
    fr: "Réinitialiser le mot de passe",
    es: "Restablecer contraseña",
  },
  "/credits": {
    en: "Credits and data sources",
    "pt-BR": "Créditos e fontes de dados",
    fr: "Crédits et sources de données",
    es: "Créditos y fuentes de datos",
  },
  "/privacy": {
    en: "Privacy Policy",
    "pt-BR": "Política de Privacidade",
    fr: "Politique de confidentialité",
    es: "Política de privacidad",
  },
  "/terms": {
    en: "Terms and Conditions",
    "pt-BR": "Termos e Condições",
    fr: "Conditions générales",
    es: "Términos y condiciones",
  },
};

const descriptions: Record<string, Record<Language, string>> = {
  "/forgot-password": {
    en: "Request secure password reset instructions for your Vervfy account.",
    "pt-BR": "Solicite instruções seguras para redefinir a senha da sua conta Vervfy.",
    fr: "Demandez des instructions sécurisées pour réinitialiser le mot de passe de votre compte Vervfy.",
    es: "Solicita instrucciones seguras para restablecer la contraseña de tu cuenta de Vervfy.",
  },
  "/reset-password": {
    en: "Choose a new password for your Vervfy account.",
    "pt-BR": "Escolha uma nova senha para sua conta Vervfy.",
    fr: "Choisissez un nouveau mot de passe pour votre compte Vervfy.",
    es: "Elige una contraseña nueva para tu cuenta de Vervfy.",
  },
  "/credits": {
    en: "Attribution, licenses, and data sources used by Vervfy.",
    "pt-BR": "Créditos, licenças e fontes de dados usados pelo Vervfy.",
    fr: "Crédits, licences et sources de données utilisées par Vervfy.",
    es: "Créditos, licencias y fuentes de datos que utiliza Vervfy.",
  },
  "/privacy": {
    en: "How Vervfy handles account, library, and device information.",
    "pt-BR": "Como o Vervfy trata informações da conta, da biblioteca e do dispositivo.",
    fr: "Comment Vervfy traite les informations du compte, de la bibliothèque et de l’appareil.",
    es: "Cómo trata Vervfy la información de la cuenta, la biblioteca y el dispositivo.",
  },
  "/terms": {
    en: "Terms for using the Vervfy music library service.",
    "pt-BR": "Termos para usar o serviço de biblioteca de música Vervfy.",
    fr: "Conditions d’utilisation du service de bibliothèque musicale Vervfy.",
    es: "Condiciones para usar el servicio de biblioteca musical de Vervfy.",
  },
};

export async function pageMetadata(path: string): Promise<Metadata> {
  const cookieStore = await cookies();
  const language =
    languageFromLocale(cookieStore.get("vervfy-language")?.value) ??
    languageFromAcceptLanguage((await headers()).get("accept-language"));
  const titles = localizedTitles[path];
  const description = descriptions[path]?.[language];
  if (!titles || !description) throw new Error(`Unknown metadata path: ${path}`);

  if (path === "/forgot-password" || path === "/reset-password") {
    return { title: titles[language], description, robots: { index: false, follow: false }, referrer: "no-referrer" };
  }
  return websiteMetadata(titles[language], description, path);
}
