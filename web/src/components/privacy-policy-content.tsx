"use client";

import LegalDocument from "@/components/legal-document";
import { useLanguage } from "@/lib/i18n";

export default function PrivacyPolicyContent() {
  const { t, language } = useLanguage();

  return (
    <LegalDocument title="Privacy Policy">
      <section className="credits-source">
        <h2>{t("Who operates Vervfy")}</h2>
        <p>
          {t("Vervfy is an independently operated service based in Brazil. For privacy-related questions and requests, contact Vervfy at")}{" "}
          <a href="mailto:privacy@vervfy.com">privacy@vervfy.com</a>.
        </p>
      </section>

      <section className="credits-source">
        <h2>{t("Children and younger users")}</h2>
        <p>
          {t("Vervfy is available to users of all ages, subject to applicable legal requirements, but is not specifically designed for children. Vervfy does not currently perform age verification. Personal information is handled as described in this Privacy Policy and in accordance with applicable law. Where the law requires parent or legal guardian involvement or authorization, those requirements apply. A parent or legal guardian with a question or request about a child's personal information may contact the maintainer at")}{" "}
          <a href="mailto:privacy@vervfy.com">privacy@vervfy.com</a>.
        </p>
      </section>

      <section className="credits-source">
        <h2>{t("Information handled by the service")}</h2>
        <p>
          {t("Vervfy processes an internal account ID, username, password hash (not your password), optional email and its verification state, Google account identifier when Google sign-in is used, account creation time, profile and artist photos, uploaded audio and its filename and tags, cover images, lyrics you save, playlists, favorites, and listening history.")}
        </p>
        <p>
          {t("Vervfy supports username/password accounts and Google sign-in. Google sign-in requests OpenID Connect identity, email, and basic profile scopes. Google processes the sign-in request; Vervfy receives the stable Google account identifier and may store an email when Google marks it verified. Vervfy does not receive your Google password, request Gmail or Drive access, or store your Google profile name or photo.")}
        </p>
        <p>
          {t("For username/password accounts, email is optional and is not used to sign in. Password recovery sends a one-time email-verification link to unverified addresses, then a separate reset link. Google-only accounts cannot use password recovery. You can link or unlink Google in account settings. Sensitive actions may require your current password or a fresh Google sign-in.")}
        </p>
        <p>
          {t("The app and its hosting infrastructure also process technical request information, including IP address and browser or network details, to deliver the service, manage sessions, prevent abuse, and apply rate limits. Hosting and service-provider log retention has not been independently verified.")}
        </p>
      </section>

      <section className="credits-source">
        <h2>{t("How information is used and shared")}</h2>
        <p>
          {t("We use account and library information to create and maintain accounts, store and play your library, sync it across devices, and provide requested features. We generally rely on the need to perform the service requested by you for account, authentication, library, and recovery functions. We may process technical and security information where necessary to protect accounts and the service, prevent abuse, and apply rate limits, taking applicable legal requirements and your rights into account. Optional product analytics are processed only after you actively opt in. Where a specific legal obligation requires information to be retained or disclosed, we process it for that purpose. The applicable legal basis depends on the purpose and circumstances of each processing activity.")}
        </p>
        <p>
          {t("The public website is served through Vercel. The application and API services run on Render. Supabase PostgreSQL stores account and library records; Redis-compatible infrastructure, when configured, supports sessions and temporary security or rate-limit data. Backblaze B2 is used to store uploaded audio files, with Cloudflare supporting relevant network, DNS, and audio-delivery functions. Resend is used to deliver service emails, including account verification and recovery messages. Google provides Google sign-in and Google Fonts. PostHog provides optional product analytics as described below. Vervfy also uses LRCLIB, MusicBrainz, Cover Art Archive, TheAudioDB, and Wikipedia for requested or automatic lyrics, artwork, and artist-information lookups. These providers may process request and connection information needed to deliver and protect their services. Some providers may process information in countries outside Brazil. Provider locations, applicable transfer mechanisms, and provider-specific log, backup, and retention periods have not all been independently verified.")}
        </p>
        <p>
          {t("Optional LRCLIB lookups send track and artist search terms and, where supplied, album or duration metadata or a search query from the app server to LRCLIB. Cover and artist lookups may send track and artist names to MusicBrainz, artist, title, or album metadata to TheAudioDB, or artist names to Wikipedia; some run automatically while resolving artwork or a profile. MusicBrainz and Cover Art Archive also receive server requests to resolve cover art. Uploaded audio files are not sent to these lookup providers. Shared result caches may retain normalized names, provider IDs, URLs, statuses, and timestamps without an account ID. The browser may load images directly from TheAudioDB or Cover Art Archive and fonts from Google Fonts; those providers can receive your IP address and ordinary browser request information.")}
        </p>
        <p>
          {language === "pt-BR"
            ? "A integração de análise do PostHog está habilitada na versão de produção da Vervfy, mas só envia eventos se você permitir nas opções de privacidade. Quando permitida, a Vervfy envia ao PostHog EU Cloud eventos limitados de análise de produto: categorias de páginas públicas e eventos de cadastro e login bem-sucedidos. Esses eventos de conta usam um identificador pseudônimo unidirecional, derivado no navegador do ID interno da conta, permitindo contar a mesma conta em diferentes dispositivos sem enviar o ID original. Não enviamos nomes de usuário, e-mails, senhas, títulos de músicas, nomes de arquivos, letras ou conteúdo privado da biblioteca. A captura automática de interações, mapas de calor e gravações de sessão ficam desativados. Nenhum evento de análise é enviado antes da sua escolha. O PostHog pode processar dados técnicos da conexão, como endereço IP, ao receber solicitações; os prazos de retenção do provedor não foram verificados."
            : language === "fr"
              ? "L’intégration d’analyse PostHog est activée dans la version de production de Vervfy, mais n’envoie des événements que si vous l’autorisez dans les choix de confidentialité. Lorsqu’elle est autorisée, Vervfy envoie à PostHog EU Cloud des événements limités d’analyse du produit : les catégories de pages publiques ainsi que les inscriptions et connexions réussies. Ces événements de compte utilisent un identifiant pseudonyme à sens unique, dérivé dans votre navigateur de l’identifiant interne du compte. Cela permet de compter un même compte sur plusieurs appareils sans transmettre l’identifiant brut. Nous n’envoyons pas les noms d’utilisateur, adresses e-mail, mots de passe, titres de morceaux, noms de fichiers, paroles ni contenu privé de la bibliothèque. La capture automatique des interactions, les cartes thermiques et les enregistrements de session restent désactivés. Aucun événement analytique n’est envoyé avant votre choix. PostHog peut traiter des données techniques de connexion, comme l’adresse IP, lors de la réception des requêtes ; les durées de conservation du fournisseur n’ont pas été vérifiées."
              : language === "es"
                ? "La integración de analítica de PostHog está habilitada en la versión de producción de Vervfy, pero solo envía eventos si la aceptas en las opciones de privacidad. Cuando la aceptas, Vervfy envía a PostHog EU Cloud eventos limitados de analítica del producto: categorías de páginas públicas y registros e inicios de sesión correctos. Estos eventos de cuenta utilizan un identificador seudónimo unidireccional, derivado en tu navegador del identificador interno de la cuenta. Así se puede contar la misma cuenta en distintos dispositivos sin enviar el identificador original. No enviamos nombres de usuario, correos electrónicos, contraseñas, títulos de canciones, nombres de archivos, letras ni contenido privado de la biblioteca. La captura automática de interacciones, los mapas de calor y las grabaciones de sesiones permanecen desactivados. No se envía ningún evento analítico antes de tu elección. PostHog puede procesar datos técnicos de conexión, como la dirección IP, al recibir solicitudes; no se han verificado los periodos de conservación del proveedor."
                : "The PostHog analytics integration is enabled in Vervfy's production deployment, but it sends events only if you opt in through Privacy choices. When enabled by your choice, Vervfy sends limited product-analytics events to PostHog EU Cloud: public-page categories and successful sign-up and login events. Account events use a one-way pseudonymous identifier derived in your browser from the internal account ID, allowing the same account to be counted across devices without sending the raw ID. We do not send usernames, email addresses, passwords, track titles, filenames, lyrics, or private library content. Automatic interaction capture, heatmaps, and session recordings remain disabled. No analytics events are sent before you make a choice. PostHog may process technical connection data, such as IP address, when receiving requests; the provider’s retention periods have not been verified."}
        </p>
        <p>
          <button
            type="button"
            className="privacy-choice-link"
            onClick={() => window.dispatchEvent(new Event("vervfy:open-privacy-choices"))}
          >
            {language === "pt-BR"
              ? "Abrir opções de privacidade"
              : language === "fr"
                ? "Ouvrir les choix de confidentialité"
                : language === "es"
                  ? "Abrir opciones de privacidad"
                  : "Open Privacy choices"}
          </button>
        </p>
      </section>

      <section className="credits-source">
        <h2>{t("Cookies and browser storage")}</h2>
        <p>
          {t("Vervfy uses an HttpOnly session cookie for up to 30 days; the Secure attribute is enabled when the deployment is HTTPS-only. Google sign-in also uses a temporary security cookie. CSRF tokens protect account actions. When configured, Redis-compatible storage holds session records and temporary rate-limit or security data. Choosing a language stores a vervfy-language cookie for one year and saves language and list-view preferences in local storage. LRCLIB lyrics results are cached in local storage; expired entries are removed when accessed, so an unused entry may remain until browser storage is cleared. The service worker caches app shell and static assets, not account API responses.")}
        </p>
        <p>
          {t("Tracks downloaded for offline listening, with optional covers and saved lyrics, are stored in this browser's IndexedDB without automatic expiry. They remain until removed or browser data is cleared. Account deletion attempts to remove this account's offline copies from the browser where deletion was requested; offline copies on other devices are not reachable through that request.")}
        </p>
        <p>
          {language === "pt-BR"
            ? "Sua escolha de análise e um identificador aleatório do navegador são armazenados localmente. Você pode alterar ou retirar sua escolha a qualquer momento pelo controle Opções de privacidade."
            : language === "fr"
              ? "Votre choix concernant l’analyse et un identifiant aléatoire du navigateur sont stockés localement. Vous pouvez modifier ou retirer votre choix à tout moment avec le contrôle Choix de confidentialité."
              : language === "es"
                ? "Tu elección de analítica y un identificador aleatorio del navegador se almacenan localmente. Puedes cambiar o retirar tu elección en cualquier momento mediante el control Opciones de privacidad."
                : "Your analytics choice and a random browser identifier are stored locally. You can change or withdraw your choice at any time using the Privacy choices control."}
        </p>
        <p>
          {t("Account API responses, including profile photos and track covers, use private, no-store cache headers. The service worker does not cache account API responses.")}
        </p>
      </section>

      <section className="credits-source">
        <h2>{t("International data transfers")}</h2>
        <p>
          {t("Because Vervfy uses service providers that may operate in different countries, personal information may be processed or stored outside Brazil. International transfers will be carried out only in accordance with applicable data-protection law, including the LGPD and its international-transfer requirements. The specific countries and transfer mechanisms used by each provider have not all been independently verified; this Policy does not claim that a particular safeguard applies to every transfer.")}
        </p>
      </section>

      <section className="credits-source">
        <h2>{t("Data security and incidents")}</h2>
        <p>
          {t("Vervfy uses reasonable technical and organizational measures intended to protect personal information, including access controls, protected connections, account authentication, and safeguards provided by its infrastructure providers. No online service or storage system can be guaranteed to be completely secure.")}
        </p>
        <p>
          {t("If Vervfy becomes aware of a security incident involving personal information, it will investigate, take reasonable steps to contain and address the incident, and assess the potential risks and impacts. Vervfy will notify the Brazilian data-protection authority and affected individuals when notification is required by applicable law.")}
        </p>
      </section>

      <section className="credits-source">
        <h2>{t("Retention and deletion")}</h2>
        <p>
          {t("Account and library information is kept while your account is active and for as long as reasonably needed for the purposes described in this Policy, including security, service operation, and applicable legal obligations. When an account is deleted, the service attempts to invalidate sessions, removes primary account database records, and records storage-cleanup obligations. The B2 deletion processor is enabled in the current production configuration; this does not mean that every object, backup, or provider log is removed immediately or that deletion has been independently confirmed for every item. The separate Supabase physical-storage cleanup processor is currently disabled. After a successful server response, the browser attempts to clear cached LRCLIB lyrics and offline data for that account, but this can fail and only affects the browser used for deletion. Offline copies on other devices are not reached. Shared artwork caches may retain normalized names and result URLs without an account ID; their cleanup period is not verified. Provider backups and logs are outside this account-deletion flow, and their retention periods have not been confirmed.")}
        </p>
      </section>

      <section className="credits-source">
        <h2>{t("Your choices and requests")}</h2>
        <p>
          {t("You can update or remove account information in settings, including an optional email or profile photo, change or add a password, link or unlink Google, and request account deletion. To ask about or exercise rights available under the LGPD and other applicable privacy laws, contact the maintainer at")}{" "}
          <a href="mailto:privacy@vervfy.com">privacy@vervfy.com</a>.
        </p>
        <p>
          {t("We may ask for information reasonably needed to verify your identity or that you control the account. We review requests and respond within applicable legal deadlines. If a request cannot be fully fulfilled, we will explain the reason where required by law. You can also clear browser storage in your browser settings.")}
        </p>
      </section>

      <section className="credits-source">
        <h2>{t("Changes to this policy")}</h2>
        <p>
          {t("We may update this Policy when the service, our data practices, or applicable legal requirements change. We will update the revision date and provide additional notice when required by law. Where separate consent is legally required, continued use of Vervfy does not replace that consent.")}
        </p>
      </section>
    </LegalDocument>
  );
}
