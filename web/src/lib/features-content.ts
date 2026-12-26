import type { Language } from "@/lib/language";

type FeaturesContent = {
  title: string;
  description: string;
  heading: string;
  intro: string;
  link: string;
  sections: readonly (readonly [string, string])[];
};

export const featuresContent: Record<Language, FeaturesContent> = {
  en: {
    title: "Personal music player with lyrics and artist insights",
    description: "Vervfy is a polished personal music player for your own collection. Upload music, organize playlists and favorites, follow available lyrics, explore artist insights and save tracks for offline listening.",
    heading: "A personal music player built around your own collection.",
    intro: "Vervfy is a premium-feeling personal music player, ready to use from the moment you arrive. Bring your own audio collection into a considered web experience built around listening, discovery and the details that make each track yours.",
    link: "Explore Vervfy features",
    sections: [
      ["A premium experience, from the start", "Vervfy brings your personal collection into a focused, thoughtfully designed music app. Playback, your library and music details come together in one place, so you can spend less time managing files and more time enjoying what you already own."],
      ["Bring your own music", "Upload your audio files, including MP3s. Vervfy reads song tags and embedded artwork to help organize your library. Each account has its own separate collection."],
      ["Set the pace of playback", "Play, pause, seek and skip tracks. Use the queue to see what is next, or change the flow with shuffle and repeat."],
      ["Build playlists for the moment", "Create and name playlists, add tracks from your library and remove them when your plans change."],
      ["Keep favorites close", "Save tracks to your liked songs and return to them from the favorites view."],
      ["Follow the words", "Read synchronized lyrics that follow playback when timed lyrics are available, or view plain lyrics. Vervfy can use embedded lyrics, saved custom lyrics or optional LRCLIB lookups; matches are not available for every song."],
      ["Find more about the artist", "Open an artist profile to read a biography when information is available. Artist details depend on available records and lookups, so some profiles may have no biography."],
      ["Save tracks for offline listening", "Choose Download for offline on a track while connected. Saved audio stays in this browser on this device, subject to available browser storage. Unsaved tracks and online lookups still need a connection; clearing browser data removes local downloads."],
    ],
  },
  "pt-BR": {
    title: "Player de música pessoal com letras e informações sobre artistas",
    description: "O Vervfy é um player de música pessoal, com uma experiência refinada para sua própria coleção. Envie músicas, organize playlists e favoritos, acompanhe letras disponíveis, conheça artistas e salve faixas para ouvir offline.",
    heading: "Um player de música pessoal feito para sua própria coleção.",
    intro: "O Vervfy é um player de música pessoal com uma experiência premium desde o primeiro acesso. Traga sua coleção de áudio para um ambiente web cuidadosamente projetado para ouvir, descobrir e aproveitar os detalhes de cada faixa.",
    link: "Explore os recursos do Vervfy",
    sections: [
      ["Uma experiência premium desde o início", "O Vervfy reúne sua coleção pessoal em um aplicativo de música pensado nos detalhes. Reprodução, biblioteca e informações sobre as músicas ficam em um só lugar, para você passar menos tempo organizando arquivos e mais tempo aproveitando o que já é seu."],
      ["Traga suas próprias músicas", "Envie seus arquivos de áudio, incluindo MP3s. O Vervfy lê as tags das músicas e as capas incorporadas para ajudar a organizar sua biblioteca. Cada conta tem sua própria coleção separada."],
      ["Escolha o ritmo da reprodução", "Reproduza, pause, avance, volte e pule faixas. Veja o que vem a seguir na fila ou mude a sequência com os modos aleatório e de repetição."],
      ["Crie playlists para cada momento", "Crie e nomeie playlists, adicione faixas da sua biblioteca e remova-as quando seus planos mudarem."],
      ["Tenha seus favoritos por perto", "Salve faixas nas músicas curtidas e volte a elas pela seção de favoritos."],
      ["Acompanhe as letras", "Leia letras sincronizadas com a reprodução quando houver marcações de tempo ou veja letras simples. O Vervfy pode usar letras incorporadas, letras personalizadas salvas ou buscas opcionais no LRCLIB; nem toda música tem uma correspondência."],
      ["Saiba mais sobre o artista", "Abra o perfil de um artista para ler uma biografia quando houver informações. Os detalhes dependem dos registros e das buscas disponíveis, por isso alguns perfis podem não ter biografia."],
      ["Salve faixas para ouvir offline", "Escolha Baixar para ouvir sem internet em uma faixa enquanto estiver conectado. O áudio salvo fica neste navegador e dispositivo, sujeito ao espaço disponível. Faixas não salvas e buscas online precisam de conexão; limpar os dados do navegador remove os downloads locais."],
    ],
  },
  fr: {
    title: "Lecteur de musique personnel avec paroles et infos sur les artistes",
    description: "Vervfy est un lecteur de musique personnel soigné pour votre propre collection. Importez votre musique, organisez vos playlists et favoris, consultez les paroles disponibles, découvrez les artistes et enregistrez des morceaux hors ligne.",
    heading: "Un lecteur de musique personnel conçu pour votre propre collection.",
    intro: "Vervfy est un lecteur de musique personnel à l’expérience soignée et premium dès la première visite. Retrouvez votre collection audio dans un espace web conçu avec attention pour l’écoute, la découverte et les détails qui rendent chaque morceau unique.",
    link: "Découvrir les fonctionnalités de Vervfy",
    sections: [
      ["Une expérience premium dès le départ", "Vervfy rassemble votre collection personnelle dans une application musicale conçue avec soin. Lecture, bibliothèque et informations musicales sont réunies au même endroit, pour passer moins de temps à gérer des fichiers et davantage à profiter de votre musique."],
      ["Importez votre musique", "Importez vos fichiers audio, dont vos MP3. Vervfy lit les métadonnées et les pochettes intégrées pour vous aider à organiser votre bibliothèque. Chaque compte possède sa propre collection séparée."],
      ["Choisissez le rythme de lecture", "Lancez, mettez en pause, avancez dans un morceau ou passez au suivant. Consultez la file d’attente ou changez l’ordre avec la lecture aléatoire et la répétition."],
      ["Créez des playlists pour chaque moment", "Créez et nommez des playlists, ajoutez des morceaux de votre bibliothèque et retirez-les selon vos envies."],
      ["Gardez vos favoris à portée de main", "Ajoutez des morceaux à vos titres aimés et retrouvez-les dans la vue des favoris."],
      ["Suivez les paroles", "Lisez les paroles synchronisées avec la lecture quand elles sont minutées, ou consultez les paroles simples. Vervfy peut utiliser des paroles intégrées, des paroles personnalisées enregistrées ou des recherches facultatives sur LRCLIB ; tous les morceaux n’ont pas de résultat."],
      ["Découvrez l’artiste", "Ouvrez le profil d’un artiste pour lire sa biographie lorsque des informations sont disponibles. Ces détails dépendent des données et des recherches disponibles ; certains profils peuvent ne pas avoir de biographie."],
      ["Enregistrez des morceaux pour une écoute hors ligne", "Choisissez Télécharger pour écouter hors ligne sur un morceau lorsque vous êtes connecté. L’audio reste dans ce navigateur, sur cet appareil, selon l’espace disponible. Les morceaux non enregistrés et les recherches en ligne nécessitent une connexion ; effacer les données du navigateur supprime les téléchargements locaux."],
    ],
  },
  es: {
    title: "Reproductor de música personal con letras e información de artistas",
    description: "Vervfy es un reproductor de música personal y cuidado para tu propia colección. Sube música, organiza listas y favoritos, consulta letras disponibles, descubre artistas y guarda canciones para escucharlas sin conexión.",
    heading: "Un reproductor de música personal diseñado para tu propia colección.",
    intro: "Vervfy es un reproductor de música personal con una experiencia cuidada y premium desde el primer momento. Reúne tu colección de audio en un espacio web diseñado para escuchar, descubrir y disfrutar los detalles que hacen tuya cada canción.",
    link: "Explora las funciones de Vervfy",
    sections: [
      ["Una experiencia premium desde el principio", "Vervfy reúne tu colección personal en una aplicación musical diseñada con atención. La reproducción, tu biblioteca y la información musical están en un mismo lugar, para que dediques menos tiempo a gestionar archivos y más a disfrutar de tu música."],
      ["Trae tu propia música", "Sube tus archivos de audio, incluidos los MP3. Vervfy lee las etiquetas de las canciones y las portadas integradas para ayudarte a organizar tu biblioteca. Cada cuenta tiene su propia colección separada."],
      ["Elige el ritmo de reproducción", "Reproduce, pausa, busca un momento y salta canciones. Consulta qué viene después en la cola o cambia el orden con los modos aleatorio y de repetición."],
      ["Crea listas para cada momento", "Crea y nombra listas de reproducción, añade canciones de tu biblioteca y elimínalas de la lista cuando cambien tus planes."],
      ["Ten tus favoritos a mano", "Guarda canciones entre tus favoritas y vuelve a ellas desde la vista de favoritos."],
      ["Sigue las letras", "Lee letras sincronizadas con la reproducción cuando tengan marcas de tiempo, o consulta letras sin sincronizar. Vervfy puede usar letras integradas, letras personalizadas guardadas o búsquedas opcionales en LRCLIB; no todas las canciones tienen resultados."],
      ["Conoce al artista", "Abre el perfil de un artista para leer su biografía cuando haya información. Los detalles dependen de los registros y las búsquedas disponibles, por lo que algunos perfiles pueden no tener biografía."],
      ["Guarda canciones para escucharlas sin conexión", "Elige Descargar para escuchar sin conexión en una canción mientras estés conectado. El audio queda en este navegador y dispositivo, sujeto al espacio disponible. Las canciones no guardadas y las búsquedas online necesitan conexión; borrar los datos del navegador elimina las descargas locales."],
    ],
  },
};
