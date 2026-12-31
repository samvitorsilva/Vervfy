"use client";

import Link from "next/link";
import LegalDocument from "@/components/legal-document";
import { useLanguage } from "@/lib/i18n";

export default function TermsContent() {
  const { language, t } = useLanguage();
  const privacyHref = language === "en" ? "/privacy" : language === "pt-BR" ? "/pt/privacy" : `/${language}/privacy`;

  return (
    <LegalDocument title="Terms and Conditions">
      <section className="credits-source">
        <h2>{t("Operator and privacy")}</h2>
        <p>
          {t("Vervfy is an independently operated service based in Brazil. Questions about these Terms can be sent to Vervfy at")}{" "}
          <a href="mailto:privacy@vervfy.com">privacy@vervfy.com</a>.
        </p>
        <p>
          <Link href={privacyHref}>{t("Privacy Policy")}</Link>{" "}
          {t("explains what information Vervfy handles, how to make a privacy request, and how account deletion works.")}
        </p>
      </section>


      <section className="credits-source">
        <h2>{t("Free service")}</h2>
        <p>{t("Vervfy is free to use. Vervfy does not currently charge users for access, offer paid subscriptions, or process payments. No purchases or subscription refunds currently apply.")}</p>
      </section>

      <section className="credits-source">
        <h2>{t("Your account")}</h2>
        <p>
          {t("You may use Vervfy only where permitted by applicable law. If you are under the age at which you can legally accept these Terms independently, you must have the involvement or authorization of a parent or legal guardian where required by applicable law. Vervfy does not currently perform age verification. Provide accurate account information and protect your sign-in details. The service supports username/password accounts and Google sign-in. Email is optional for password accounts and is not used to sign in; password recovery is available for eligible password accounts with an email address. Related verification and recovery messages are sent by email. Google-only accounts cannot use password recovery unless they add a password.")}
        </p>
        <p>
          {t("Google-only accounts must add a password before unlinking Google. You are responsible for activity carried out through your account. Sensitive actions may require your current password or a fresh Google sign-in. You may delete your account in account settings. The deletion flow attempts to invalidate sessions and remove primary account records. Vervfy uses automated deletion processing to remove eligible stored files from Backblaze B2 and Supabase. Deletion may take additional time to complete, and some copies may remain temporarily during technical processing or in backups. We do not guarantee immediate removal of every stored copy or removal of offline copies from every device. See the Privacy Policy.")}
        </p>
      </section>

      <section className="credits-source">
        <h2>{t("Your music and other content")}</h2>
        <p>
          {t("Vervfy is a personal music-library tool for audio you upload; it does not provide a licensed music catalogue. You are responsible for ensuring you have the rights or permissions needed to upload, store, sync, play offline, and use audio, artwork, metadata, or lyrics. Do not upload or use content in a way that infringes another person's rights or violates applicable law.")}
        </p>
        <p>
          {t("You retain ownership of your content. Vervfy uses it to provide your library but does not claim ownership or grant rights to third-party material. Third-party lyrics and artwork remain subject to their own terms and rights; Vervfy does not represent that it has commercial licenses or permissions from those providers or rights holders.")}
        </p>
      </section>

      <section className="credits-source">
        <h2>{t("Third-party services and offline playback")}</h2>
        <p>
          {t("Optional lyrics, artwork, and artist-information features depend on LRCLIB, MusicBrainz, Cover Art Archive, TheAudioDB, and Wikipedia as described in the Privacy Policy. They may change terms, limit requests, return inaccurate or unavailable results, or stop service. Vervfy does not control these providers, guarantee their output, or claim a license to content they supply. You must respect applicable provider terms and rights.")}
        </p>
        <p>
          {t("Offline playback may store audio and related cover art or lyrics in this device's browser storage. Use those copies only as permitted by the rights applicable to the content. Browser storage can be cleared or unavailable, and account deletion may not reach offline copies on other devices; manage those copies in each browser.")}
        </p>
      </section>

      <section className="credits-source">
        <h2>{t("Acceptable use")}</h2>
        <p>
          {t("Do not attempt to disrupt, damage, reverse engineer, or gain unauthorized access to Vervfy or its infrastructure. Do not use the service to upload malicious content or interfere with another person’s use of the service.")}
        </p>
      </section>

      <section className="credits-source">
        <h2>{t("Service availability")}</h2>
        <p>
          {t("Vervfy may change, suspend, or discontinue features to maintain or protect the service. Third-party lookup and media services are outside Vervfy’s control and may be unavailable or change their responses.")}
        </p>
        <p>
          {t("Vervfy may restrict or suspend an account when reasonably necessary to protect the service, address misuse, or comply with law. If you cannot access your account to delete it, contact the maintainer.")}
        </p>
      </section>

      <section className="credits-source">
        <h2>{t("Disclaimers and liability")}</h2>
        <p>{t("To the extent permitted by applicable law, the service is provided “as is” and “as available”. The operator does not warrant that it will be uninterrupted, error-free, secure, or suitable for a particular purpose, or that third-party information and media will be accurate or available. This section does not affect rights or warranties that cannot lawfully be excluded.")}</p>
        <p>{t("To the extent permitted by applicable law, the operator is not liable for indirect, incidental, special, consequential, or punitive loss, or for loss of data, profits, or goodwill arising from use of, or inability to use, the service. Nothing in these Terms excludes or limits liability that cannot be excluded or limited under applicable law, including mandatory consumer protections.")}</p>
      </section>

      <section className="credits-source">
        <h2>{t("Applicable law and rights")}</h2>
        <p>
          {t("These Terms must be read with laws that apply to you. Nothing here limits mandatory consumer or data-protection rights under Brazilian law, including the LGPD, when those rules apply.")}
        </p>
      </section>

      <section className="credits-source">
        <h2>{t("Changes to these terms")}</h2>
        <p>
          {t("We may update these Terms as the service changes. The date above shows the latest revision. Any notice or consent required by applicable law will be provided.")}
        </p>
      </section>
    </LegalDocument>
  );
}
