import type { Language } from "@/lib/language";

type SearchContent = {
  heading: string;
  intro: string;
  howHeading: string;
  howBody: string;
  offlineHeading: string;
  offlineBody: string;
  faqHeading: string;
  faqs: readonly (readonly [string, string])[];
};

const content: Record<Language, SearchContent> = {
  en: {
    heading: "A cloud music player for the music you already own",
    intro: "A cloud music player lets you keep your personal collection accessible through a web browser instead of relying on a single computer or a licensed streaming catalogue. Vervfy is built for that use: upload your own MP3 files, keep their song details and embedded artwork, and play your collection in one personal library.",
    howHeading: "How to listen to your own music online",
    howBody: "Create a Vervfy account, upload the music files you own, and open your library in a modern browser. From there, play tracks, organize playlists, save favorites and view lyrics or artist information when matching details are available. Your account has its own separate library; Vervfy does not provide a catalogue of commercial music.",
    offlineHeading: "Online playback and offline listening",
    offlineBody: "You can play your uploaded music while connected, and choose individual tracks to download for offline playback in the same browser on the same device. Offline availability depends on browser storage. Tracks you have not downloaded, and online lyrics or artist lookups, still need an internet connection.",
    faqHeading: "Cloud music player questions",
    faqs: [
      ["Can I stream my own MP3 collection online?", "Yes. Upload your own MP3 files to Vervfy and play them from your personal library in a supported web browser."],
      ["Is Vervfy a music streaming catalogue like Spotify?", "No. Vervfy is a personal music player for files you provide. It does not include a licensed catalogue of commercial songs."],
      ["Can I listen without an internet connection?", "You can download selected tracks in your browser while online and play those saved tracks offline on that device. Unsaved tracks still require a connection."],
      ["Does Vervfy include lyrics and artist biographies?", "Lyrics and artist information can appear when embedded, saved or lookup data is available. Coverage varies by track and artist."]
    ]
  },
  "pt-BR": {
    heading: "Um player de música na nuvem para as músicas que já são suas",
    intro: "Um player de música na nuvem permite acessar sua coleção pessoal pelo navegador, sem depender de um único computador ou de um catálogo de streaming comercial. O Vervfy foi feito para isso: envie seus próprios arquivos MP3, mantenha os detalhes das faixas e as capas incorporadas e ouça tudo em uma biblioteca pessoal.",
    howHeading: "Como ouvir suas próprias músicas online",
    howBody: "Crie uma conta no Vervfy, envie os arquivos de música que você possui e abra sua biblioteca em um navegador moderno. Depois, reproduza faixas, organize playlists, salve favoritos e consulte letras ou informações de artistas quando houver dados correspondentes. Sua conta tem uma biblioteca separada; o Vervfy não oferece um catálogo de músicas comerciais.",
    offlineHeading: "Reprodução online e audição offline",
    offlineBody: "Você pode ouvir as músicas enviadas enquanto estiver conectado e escolher faixas individuais para baixar e reproduzir offline no mesmo navegador e dispositivo. A disponibilidade offline depende do armazenamento do navegador. Faixas que não foram baixadas e buscas online por letras ou artistas ainda precisam de conexão.",
    faqHeading: "Dúvidas sobre player de música na nuvem",
    faqs: [
      ["Posso ouvir minha coleção de MP3 online?", "Sim. Envie seus próprios arquivos MP3 para o Vervfy e reproduza-os pela sua biblioteca pessoal em um navegador compatível."],
      ["O Vervfy é um serviço de streaming como o Spotify?", "Não. O Vervfy é um player pessoal para os arquivos que você fornece. Ele não inclui um catálogo licenciado de músicas comerciais."],
      ["Posso ouvir música sem internet?", "Você pode baixar faixas selecionadas pelo navegador enquanto estiver online e reproduzi-las offline nesse mesmo dispositivo. Faixas não salvas ainda precisam de conexão."],
      ["O Vervfy oferece letras e biografias de artistas?", "Letras e informações sobre artistas podem aparecer quando há dados incorporados, salvos ou disponíveis em buscas. A cobertura varia conforme a faixa e o artista."]
    ]
  },
  fr: {
    heading: "Un lecteur de musique dans le cloud pour votre propre collection",
    intro: "Un lecteur de musique dans le cloud permet d'accéder à sa collection personnelle depuis un navigateur, sans dépendre d'un seul ordinateur ni d'un catalogue de streaming commercial. Vervfy est conçu pour cet usage : importez vos propres fichiers MP3, conservez les informations des morceaux et les pochettes intégrées, puis écoutez votre collection dans une bibliothèque personnelle.",
    howHeading: "Comment écouter sa propre musique en ligne",
    howBody: "Créez un compte Vervfy, importez les fichiers audio que vous possédez et ouvrez votre bibliothèque dans un navigateur récent. Vous pouvez ensuite lire vos morceaux, organiser des playlists, enregistrer vos favoris et consulter les paroles ou les informations sur les artistes lorsque les données correspondantes sont disponibles. Chaque compte possède sa propre bibliothèque ; Vervfy ne fournit pas de catalogue de musique commerciale.",
    offlineHeading: "Écoute en ligne et hors connexion",
    offlineBody: "Écoutez les morceaux importés lorsque vous êtes connecté et téléchargez certains titres pour les lire hors ligne dans le même navigateur et sur le même appareil. La disponibilité hors connexion dépend du stockage du navigateur. Les morceaux non téléchargés et les recherches en ligne de paroles ou d'informations sur les artistes nécessitent toujours une connexion.",
    faqHeading: "Questions sur le lecteur de musique cloud",
    faqs: [
      ["Puis-je écouter ma collection MP3 en ligne ?", "Oui. Importez vos propres fichiers MP3 dans Vervfy et écoutez-les depuis votre bibliothèque personnelle avec un navigateur compatible."],
      ["Vervfy est-il un service de streaming comme Spotify ?", "Non. Vervfy est un lecteur personnel pour les fichiers que vous fournissez. Il ne comprend pas de catalogue sous licence de musique commerciale."],
      ["Puis-je écouter ma musique sans connexion Internet ?", "Vous pouvez télécharger certains morceaux dans votre navigateur lorsque vous êtes connecté, puis les lire hors ligne sur cet appareil. Les morceaux non enregistrés nécessitent une connexion."],
      ["Vervfy propose-t-il des paroles et des biographies ?", "Les paroles et les informations sur les artistes peuvent apparaître lorsque des données intégrées, enregistrées ou trouvées sont disponibles. La couverture varie selon les morceaux et les artistes."]
    ]
  },
  es: {
    heading: "Un reproductor de música en la nube para tu propia colección",
    intro: "Un reproductor de música en la nube permite acceder a tu colección personal desde un navegador, sin depender de un solo ordenador ni de un catálogo de streaming comercial. Vervfy está pensado para eso: sube tus propios archivos MP3, conserva los datos de las canciones y las portadas integradas, y escucha tu colección en una biblioteca personal.",
    howHeading: "Cómo escuchar tu propia música online",
    howBody: "Crea una cuenta en Vervfy, sube los archivos de música que tienes y abre tu biblioteca en un navegador moderno. Después puedes reproducir canciones, organizar listas, guardar favoritos y consultar letras o información de artistas cuando haya datos disponibles. Cada cuenta tiene su propia biblioteca; Vervfy no ofrece un catálogo de música comercial.",
    offlineHeading: "Reproducción online y escucha sin conexión",
    offlineBody: "Puedes reproducir la música que has subido mientras tienes conexión y descargar canciones concretas para escucharlas sin conexión en el mismo navegador y dispositivo. La disponibilidad offline depende del almacenamiento del navegador. Las canciones no descargadas y las búsquedas online de letras o artistas siguen necesitando conexión.",
    faqHeading: "Preguntas sobre reproductores de música en la nube",
    faqs: [
      ["¿Puedo escuchar mi colección de MP3 online?", "Sí. Sube tus propios archivos MP3 a Vervfy y reprodúcelos desde tu biblioteca personal en un navegador compatible."],
      ["¿Vervfy es un servicio de streaming como Spotify?", "No. Vervfy es un reproductor personal para los archivos que aportas. No incluye un catálogo con licencia de canciones comerciales."],
      ["¿Puedo escuchar música sin conexión a Internet?", "Puedes descargar canciones seleccionadas desde el navegador mientras estás conectado y reproducirlas sin conexión en ese mismo dispositivo. Las canciones no guardadas necesitan conexión."],
      ["¿Vervfy incluye letras y biografías de artistas?", "Las letras y la información de artistas pueden mostrarse cuando hay datos integrados, guardados o disponibles mediante búsquedas. La cobertura varía según la canción y el artista."]
    ]
  }
};

export default function HomepageSearchContent({ language }: { language: Language }) {
  const page = content[language];
  return (
    <section className="homepage-search-content" aria-labelledby="homepage-search-heading">
      <div className="homepage-search-intro">
        <h2 id="homepage-search-heading">{page.heading}</h2>
        <p>{page.intro}</p>
      </div>
      <div className="homepage-search-grid">
        <section>
          <h3>{page.howHeading}</h3>
          <p>{page.howBody}</p>
        </section>
        <section>
          <h3>{page.offlineHeading}</h3>
          <p>{page.offlineBody}</p>
        </section>
      </div>
      <section className="homepage-search-faq" aria-labelledby="homepage-search-faq-heading">
        <h2 id="homepage-search-faq-heading">{page.faqHeading}</h2>
        <div className="homepage-search-grid">
          {page.faqs.map(([question, answer]) => (
            <section key={question}>
              <h3>{question}</h3>
              <p>{answer}</p>
            </section>
          ))}
        </div>
      </section>
    </section>
  );
}
