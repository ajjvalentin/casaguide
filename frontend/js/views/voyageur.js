/* Offre « Guide Voyageur » (V2-54 Mission C) — tunnel PUBLIC, sans compte.

   Routes (toutes publiques, cf. app.js, AVANT la porte propriétaire) :
     #/voyageur                     → page de l'offre (prix lu de la config)
     #/voyageur/adresse             → adresse + géocodage + AJUSTEMENT du point sur carte
                                       → récapitulatif → Stripe Checkout
     #/voyageur/merci/{token}       → paiement reçu ; polling ; lien + installation PWA
     #/voyageur/reprise/{token}     → reprise après échec (ré-ajuste le point, sans repayer)
     #/voyageur/renvoi              → « Retrouver mon guide » par e-mail

   V2-106 — on ne vend que là où l'on sait livrer : le sélecteur de pays ne propose QUE les
   pays OUVERTS, lus sur le serveur (`GET /api/guest-guides/countries`, jamais en dur) ; un
   seul pays ouvert → préchoisi. « Mon pays n'est pas dans la liste » ouvre une demande
   (tous les pays, lieu facultatif, e-mail ; aucune commande ni paiement). La page de
   l'offre dit où le guide est disponible. Un refus `country_not_open` du serveur (liste
   périmée, lien direct) est expliqué et ouvre la demande — jamais une erreur brute.

   i18n FR/EN/ES (structure prête pour les 7) — chaînes locales à cette vue (le
   back-office n'a pas de dictionnaire d'UI ; le guide livré est nativement 7 langues). */

import { api, ApiError } from "../api.js";
import { el, icon, mount, clear, toast, refreshIcons } from "../ui.js";
import { navigate } from "../nav.js";
import { redirect } from "../redirect.js";
import { countryPicker } from "../components/countrypicker.js";
import { urlFlag, pickerMode } from "../lib/touchmode.js";
import { countryNamesList } from "../lib/countries.js";
import { pinIcon, guardPin, createLoupe, LOUPE } from "../lib/maploupe.js";

// ── i18n ─────────────────────────────────────────────────────────────────────
const STRINGS = {
  fr: {
    offer_eyebrow: "Voyageurs", offer_title: "Le guide des environs de votre lieu de vacances",
    offer_promise: "À vie · hors-ligne · 7 langues",
    offer_desc: "Restaurants, plages, commerces, urgences — le guide complet du secteur de votre lieu de vacances, généré pour l'adresse ou le point de votre choix.",
    offer_cta: "Créer mon guide", offer_have: "J'ai déjà acheté un guide",
    addr_title: "Quel lieu voulez-vous explorer ?",
    addr_intro: "Une adresse, un quartier ou un point sur la carte — le guide couvre ses environs.",
    f_address: "Adresse ou lieu", f_postal: "Code postal", f_city: "Ville / commune",
    f_country: "Pays", f_email: "Votre e-mail",
    country_ph: "Choisir un pays", country_none: "Aucun pays ne correspond",
    locate: "Situer sur la carte",
    map_hint: "Déplacez le point (ou touchez la carte) pour marquer précisément le lieu.",
    map_fs_open: "Plein écran",
    map_fs_close: "Quitter le plein écran",
    map_fs_validate: "Valider ce point",
    map_pin: "Repère du logement (faites-le glisser)",
    map_touch_hint: "Un doigt fait défiler la page ; deux doigts déplacent la carte. Plus simple : « Plein écran ».",
    map_mismatch: "Emplacement incertain — vérifiez et déplacez le point sur le lieu voulu.",
    map_notfound: "Nous n'avons pas trouvé cette adresse — placez le point sur votre lieu de séjour.",
    need_precise: "Emplacement imprécis — indiquez une rue ou déplacez le point sur le lieu voulu.",
    geo_error: "Localisation momentanément indisponible — placez le point manuellement sur la carte.",
    choose_area: "Grande ville : choisissez le quartier à explorer.",
    recap: "Guide des environs de {city}", pay: "Payer {price}",
    paying: "Redirection vers le paiement sécurisé…",
    err_fields: "Renseignez l'adresse, la ville, le pays et un e-mail valide.",
    err_locate: "Situez d'abord le lieu sur la carte.",
    merci_title: "Paiement reçu, merci !",
    merci_prep: "Votre guide est en préparation. Vous le recevrez aussi par e-mail dès qu'il est prêt.",
    merci_slow: "La préparation peut prendre 20 à 30 minutes selon la région. Votre guide arrivera par e-mail — vous pouvez fermer cette page en toute tranquillité.",
    merci_held: "La préparation prend plus de temps que prévu. Vous recevrez votre guide par e-mail dès qu'il est complet.",
    merci_ready: "Votre guide est prêt !",
    merci_open: "Ouvrir le guide complet", merci_install: "Installer votre guide",
    merci_preview_ready: "Un aperçu de votre guide est prêt",
    merci_preview_text: "Vous pouvez déjà le consulter. Le guide complet suit dans quelques minutes, sur la même page ; un e-mail vous préviendra à la fin.",
    merci_preview_open: "Voir l'aperçu",
    merci_install_hint: "Ouvrez le guide puis « Ajouter à l'écran d'accueil » pour l'avoir hors-ligne, à vie.",
    merci_failed: "La préparation a rencontré un souci. Un e-mail vous permet de reprendre — sans repayer.",
    merci_reprise: "Reprendre",
    exit_another: "Créer un autre guide", exit_host: "Je suis hôte — créer mon espace",
    reprise_title: "Reprenons votre guide",
    reprise_intro: "Votre paiement est acquis. Ajustez le point du lieu, nous relançons la génération (aucun nouveau paiement).",
    reprise_cta: "Relancer la génération",
    reprise_intro_tech: "Votre paiement est acquis et votre adresse n'est pas en cause : un incident technique de notre côté a interrompu la préparation. Relancez-la — le point ci-dessous est celui de votre commande (aucun nouveau paiement).",
    reprise_done: "C'est reparti ! Vous recevrez votre guide par e-mail sous peu.",
    renvoi_title: "Retrouver mon guide",
    renvoi_intro: "Saisissez l'e-mail utilisé lors de l'achat, nous vous renvoyons le lien de votre guide.",
    renvoi_cta: "Me renvoyer le lien",
    renvoi_done: "Si un guide est associé à cet e-mail, le lien vient de partir.",
    back: "Retour", generic_err: "Une erreur est survenue. Réessayez.",
    offer_where: "Disponible aujourd'hui : {list}.",
    offer_where_none: "Bientôt disponible — dites-nous où vous partez.",
    countries_err: "La liste des pays n'a pas pu être chargée. Rechargez la page.",
    country_missing: "Mon pays n'est pas dans la liste",
    not_open: "Le guide n'est pas encore disponible dans ce pays. Laissez-nous votre e-mail : nous vous préviendrons dès qu'il le sera.",
    req_title: "Prévenez-moi quand mon pays sera disponible",
    req_intro: "Nous ouvrons les pays un par un, dès que nous savons y livrer un guide complet.",
    f_req_place: "Lieu souhaité (facultatif)",
    req_cta: "Me prévenir",
    req_done: "Nous vous préviendrons dès que ce pays sera disponible.",
    req_err: "Choisissez un pays et indiquez un e-mail valide.",
    req_already: "Bonne nouvelle : ce pays est déjà disponible. Il est sélectionné ci-dessus.",
    req_rate: "Trop de demandes depuis cette connexion aujourd'hui. Réessayez demain.",
  },
  en: {
    offer_eyebrow: "Travellers", offer_title: "The guide to the area around your holiday spot",
    offer_promise: "For life · offline · 7 languages",
    offer_desc: "Restaurants, beaches, shops, emergencies — the complete guide to the area around your holiday spot, generated for the address or point of your choice.",
    offer_cta: "Create my guide", offer_have: "I already bought a guide",
    addr_title: "What place do you want to explore?",
    addr_intro: "An address, a neighbourhood or a point on the map — the guide covers its surroundings.",
    f_address: "Address or place", f_postal: "Postcode", f_city: "Town / city",
    f_country: "Country", f_email: "Your e-mail",
    country_ph: "Choose a country", country_none: "No matching country",
    locate: "Locate on the map",
    map_hint: "Drag the point (or tap the map) to mark the place precisely.",
    map_fs_open: "Full screen",
    map_fs_close: "Exit full screen",
    map_fs_validate: "Confirm this point",
    map_pin: "Location pin (drag it)",
    map_touch_hint: "One finger scrolls the page; two fingers move the map. Easier: “Full screen”.",
    map_mismatch: "Location uncertain — check and move the point to the place you mean.",
    map_notfound: "We couldn't find this address — place the point on your holiday spot.",
    need_precise: "Imprecise location — enter a street or move the point to the place you mean.",
    geo_error: "Location temporarily unavailable — place the point manually on the map.",
    choose_area: "Large city: choose the district to explore.",
    recap: "Guide to the area around {city}", pay: "Pay {price}",
    paying: "Redirecting to secure payment…",
    err_fields: "Enter the address, town, country and a valid e-mail.",
    err_locate: "First locate the place on the map.",
    merci_title: "Payment received, thank you!",
    merci_prep: "Your guide is being prepared. You'll also receive it by e-mail as soon as it's ready.",
    merci_slow: "Preparation can take 20 to 30 minutes depending on the area. Your guide will arrive by e-mail — you can safely close this page.",
    merci_held: "Preparation is taking longer than expected. You will receive your guide by e-mail as soon as it is complete.",
    merci_ready: "Your guide is ready!",
    merci_open: "Open the complete guide", merci_install: "Install your guide",
    merci_preview_ready: "A preview of your guide is ready",
    merci_preview_text: "You can already look through it. The complete guide follows in a few minutes, on the same page; an e-mail will let you know when it's done.",
    merci_preview_open: "See the preview",
    merci_install_hint: "Open the guide, then “Add to Home Screen” to keep it offline, for life.",
    merci_failed: "Preparation hit a snag. An e-mail lets you resume — no new payment.",
    merci_reprise: "Resume",
    exit_another: "Create another guide", exit_host: "I'm a host — create my space",
    reprise_title: "Let's finish your guide",
    reprise_intro: "Your payment is secured. Adjust the point of the place and we'll restart generation (no new payment).",
    reprise_cta: "Restart generation",
    reprise_intro_tech: "Your payment is secured and your address is not the problem: a technical issue on our side interrupted the preparation. Restart it — the point below is the one from your order (no new payment).",
    reprise_done: "Off we go! You'll receive your guide by e-mail shortly.",
    renvoi_title: "Find my guide",
    renvoi_intro: "Enter the e-mail you used at purchase and we'll resend your guide link.",
    renvoi_cta: "Resend me the link",
    renvoi_done: "If a guide is linked to this e-mail, the link is on its way.",
    back: "Back", generic_err: "Something went wrong. Please try again.",
    offer_where: "Available today: {list}.",
    offer_where_none: "Coming soon — tell us where you're going.",
    countries_err: "The list of countries couldn't be loaded. Please reload the page.",
    country_missing: "My country isn't listed",
    not_open: "The guide isn't available in this country yet. Leave us your e-mail and we'll let you know as soon as it is.",
    req_title: "Let me know when my country is available",
    req_intro: "We open countries one at a time, as soon as we can deliver a complete guide there.",
    f_req_place: "Place you have in mind (optional)",
    req_cta: "Notify me",
    req_done: "We'll let you know as soon as this country is available.",
    req_err: "Choose a country and enter a valid e-mail.",
    req_already: "Good news: this country is already available. It's selected above.",
    req_rate: "Too many requests from this connection today. Please try again tomorrow.",
  },
  es: {
    offer_eyebrow: "Viajeros", offer_title: "La guía de los alrededores de tu lugar de vacaciones",
    offer_promise: "De por vida · sin conexión · 7 idiomas",
    offer_desc: "Restaurantes, playas, comercios, emergencias — la guía completa de la zona de tu lugar de vacaciones, generada para la dirección o el punto que elijas.",
    offer_cta: "Crear mi guía", offer_have: "Ya he comprado una guía",
    addr_title: "¿Qué lugar quieres explorar?",
    addr_intro: "Una dirección, un barrio o un punto en el mapa — la guía cubre sus alrededores.",
    f_address: "Dirección o lugar", f_postal: "Código postal", f_city: "Ciudad / municipio",
    f_country: "País", f_email: "Tu correo electrónico",
    country_ph: "Elige un país", country_none: "Ningún país coincide",
    locate: "Situar en el mapa",
    map_hint: "Mueve el punto (o toca el mapa) para marcar el lugar con precisión.",
    map_fs_open: "Pantalla completa",
    map_fs_close: "Salir de pantalla completa",
    map_fs_validate: "Confirmar este punto",
    map_pin: "Marcador del alojamiento (arrástrelo)",
    map_touch_hint: "Un dedo desplaza la página; dos dedos mueven el mapa. Más fácil: «Pantalla completa».",
    map_mismatch: "Ubicación incierta — comprueba y mueve el punto al lugar deseado.",
    map_notfound: "No hemos encontrado esta dirección — coloca el punto en tu lugar de estancia.",
    need_precise: "Ubicación imprecisa — indica una calle o mueve el punto al lugar deseado.",
    geo_error: "Localización no disponible por el momento — coloca el punto manualmente en el mapa.",
    choose_area: "Ciudad grande: elige el barrio que quieres explorar.",
    recap: "Guía de los alrededores de {city}", pay: "Pagar {price}",
    paying: "Redirigiendo al pago seguro…",
    err_fields: "Indica la dirección, la ciudad, el país y un correo válido.",
    err_locate: "Sitúa primero el lugar en el mapa.",
    merci_title: "¡Pago recibido, gracias!",
    merci_prep: "Tu guía se está preparando. También la recibirás por correo electrónico en cuanto esté lista.",
    merci_slow: "La preparación puede tardar de 20 a 30 minutos según la zona. Tu guía llegará por correo — puedes cerrar esta página con tranquilidad.",
    merci_held: "La preparación está tardando más de lo previsto. Recibirás tu guía por correo en cuanto esté completa.",
    merci_ready: "¡Tu guía está lista!",
    merci_open: "Abrir la guía completa", merci_install: "Instalar tu guía",
    merci_preview_ready: "Una vista previa de tu guía está lista",
    merci_preview_text: "Ya puedes consultarla. La guía completa llega en unos minutos, en la misma página; un correo te avisará al final.",
    merci_preview_open: "Ver la vista previa",
    merci_install_hint: "Abre la guía y pulsa “Añadir a pantalla de inicio” para tenerla sin conexión, de por vida.",
    merci_failed: "La preparación tuvo un problema. Un correo te permite retomar — sin pagar de nuevo.",
    merci_reprise: "Retomar",
    exit_another: "Crear otra guía", exit_host: "Soy anfitrión — crear mi espacio",
    reprise_title: "Terminemos tu guía",
    reprise_intro: "Tu pago está asegurado. Ajusta el punto del lugar y reiniciamos la generación (sin nuevo pago).",
    reprise_cta: "Reiniciar la generación",
    reprise_intro_tech: "Tu pago está asegurado y tu dirección no es el problema: un incidente técnico por nuestra parte interrumpió la preparación. Reiníciala — el punto de abajo es el de tu pedido (sin nuevo pago).",
    reprise_done: "¡En marcha! Recibirás tu guía por correo en breve.",
    renvoi_title: "Recuperar mi guía",
    renvoi_intro: "Introduce el correo que usaste en la compra y te reenviamos el enlace de tu guía.",
    renvoi_cta: "Reenviarme el enlace",
    renvoi_done: "Si hay una guía asociada a este correo, el enlace acaba de salir.",
    back: "Atrás", generic_err: "Ha ocurrido un error. Inténtalo de nuevo.",
    offer_where: "Disponible hoy: {list}.",
    offer_where_none: "Próximamente — dinos adónde vas.",
    countries_err: "No se ha podido cargar la lista de países. Recarga la página.",
    country_missing: "Mi país no está en la lista",
    not_open: "La guía aún no está disponible en este país. Déjanos tu correo y te avisaremos en cuanto lo esté.",
    req_title: "Avisadme cuando mi país esté disponible",
    req_intro: "Abrimos los países uno a uno, en cuanto sabemos entregar allí una guía completa.",
    f_req_place: "Lugar deseado (opcional)",
    req_cta: "Avisarme",
    req_done: "Te avisaremos en cuanto este país esté disponible.",
    req_err: "Elige un país e indica un correo válido.",
    req_already: "Buenas noticias: este país ya está disponible. Está seleccionado arriba.",
    req_rate: "Demasiadas solicitudes desde esta conexión hoy. Inténtalo mañana.",
  },
};

let LANG = "fr";
function resolveLang(params) {
  const cand = (params.get("lang") || localStorage.getItem("casaguide:lang")
    || (navigator.language || "fr").slice(0, 2)).toLowerCase();
  LANG = ["fr", "en", "es"].includes(cand) ? cand : "fr";
  return LANG;
}
function tr(key, subs) {
  let s = (STRINGS[LANG] && STRINGS[LANG][key]) || STRINGS.fr[key] || key;
  if (subs) for (const k in subs) s = s.replaceAll(`{${k}}`, subs[k]);
  return s;
}
function money(cts, currency) {
  try {
    return new Intl.NumberFormat(LANG, { style: "currency", currency: (currency || "eur").toUpperCase() })
      .format((cts || 0) / 100);
  } catch (_) { return `${((cts || 0) / 100).toFixed(2)} €`; }
}

// ── Ossature plein-écran (identité, sans session) ────────────────────────────
function shell(...children) {
  return el("div", { class: "auth-wrap" },
    el("div", { class: "card auth-card voyageur-card" },
      el("a", { class: "brand", href: "#/voyageur" },
        el("span", { class: "mark" }, icon("map-pinned", 20)), "Holaguia"),
      ...children));
}
// V2-108 — étape de placement : la carte du parcours s'élargit (≈ 900 px) et la carte
// prend ≥ 60 % de la fenêtre ; au téléphone, le cadre perd ses marges (pleine largeur).
// Classe posée sur la carte du parcours ET son enveloppe ; aucune autre étape ne la porte.
function setPlacing(node, on) {
  const card = node && node.closest ? node.closest(".voyageur-card") : null;
  if (!card) return;
  card.classList.toggle("is-placing", on);
  if (card.parentNode) card.parentNode.classList.toggle("voyageur-placing", on);
}
function backLink(hash) {
  return el("a", { class: "muted-link", href: hash },
    icon("arrow-left", 14), " ", tr("back"));
}
// Portes de sortie (V2-64) : depuis la page merci (et le pied du parcours), toujours un
// chemin — refaire un guide voyageur, ou passer côté hôte (créer son espace).
function exitDoors() {
  return el("div", { class: "voyageur-exits" },
    el("a", { class: "muted-link", href: "#/voyageur" },
      icon("plus", 14), " ", tr("exit_another")),
    el("a", { class: "muted-link", href: "#/login" },
      icon("home", 14), " ", tr("exit_host")));
}

// Tuiles de la carte de placement — la loupe (V2-110) lit LA MÊME source.
const TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png";
const TILE_MAX_ZOOM = 19;

// Journal d'événements (V2-109b) : promesse du module `lib/eventlog.js`, posée par
// `renderVoyageur` SEULEMENT avec `journal=1` ; null sinon (aucun écouteur ajouté).
let journal = null;

// V2-110 — sur l'étape de la carte, le journal note aussi les événements reçus par le
// repère et la carte (pointer*, touch*, contextmenu, dragstart, click ; `move` au plus
// un par 200 ms) et ceux de Leaflet (repère : dragstart, drag limité, dragend ; carte :
// click). Rend la fonction qui retire tout.
function wireMapJournal(log, container, map, marker, loupe) {
  const off = log.watch(container, (t) => (t && t.closest && t.closest(".voyageur-pin") ? "repère" : "carte"));
  const ll = (p) => (p ? `(${p.lat.toFixed(5)},${p.lng.toFixed(5)})` : "");
  let lastDrag = 0;
  const h = {
    dragstart: () => log.note(`leaflet repère dragstart ${ll(marker.getLatLng())} zoom=${map.getZoom()}`),
    drag: () => {
      const t = performance.now();
      if (t - lastDrag < 200) return;
      lastDrag = t;
      log.note(`leaflet repère drag ${ll(marker.getLatLng())}`);
    },
    dragend: () => log.note(`leaflet repère dragend ${ll(marker.getLatLng())}` +
      (loupe ? ` loupe: ${loupe.stats.lastDragTiles} tuile(s) ce glissement, ${loupe.stats.created} au total` : "")),
  };
  const onMapClick = (e) => log.note(`leaflet carte click ${ll(e.latlng)}`);
  for (const k in h) marker.on(k, h[k]);
  map.on("click", onMapClick);
  log.note("carte de placement montée (repère + carte observés)");
  return () => {
    off();
    if (marker.off) for (const k in h) marker.off(k, h[k]);
    if (map.off) map.off("click", onMapClick);
  };
}

// ── Carte d'ajustement du point (Leaflet global sur le SPA) ──────────────────
// Renvoie un getter () -> {lat, lon} ; `onSet(lat,lon)` notifié à chaque changement.
// `zoom` (V2-68c) cadre le repère de départ : une rue se montre de près, un repère de
// pays de loin — centrer un pays au zoom 16 ne montrerait qu'un champ anonyme.
// `centerOnly` (V2-80) : cadrer sur un REPÈRE (pays, commune) sans en faire un point.
// Le getter reste null tant qu'aucun point n'est posé (un centroïde de pays, ou le repli
// par défaut, n'est jamais une position de commande).
//
// V2-108 — même contrat (signature, getter), mais `container` devient un CADRE : la
// carte Leaflet vit dans un canevas enfant, à côté d'un bouton « Plein écran » et d'une
// barre plein écran (« Valider ce point », « Quitter », touche Échap). Le plein écran est
// un calque CSS (position fixe), pas l'API Fullscreen — absente sur iPhone pour un <div>.
// Au tactile (pointeur grossier), la carte INSÉRÉE dans la page a `dragging: false` : un
// doigt fait défiler la page (Leaflet pose alors `touch-action: pan-x pan-y`), deux doigts
// zooment/déplacent la carte (touchZoom), un tap pose le repère. En plein écran, plus de
// page à faire défiler : `dragging` est réactivé. Chaque changement de taille du cadre
// rappelle `invalidateSize()` (ResizeObserver) ; à l'entrée/sortie du plein écran, centre
// et zoom sont relus avant et reposés après, sans animation.
//
// V2-110 — le repère se déplace au doigt (dans la page comme en plein écran) : icône
// NON-image `L.divIcon` + SVG (l'<img> par défaut ouvrait le menu d'image d'iOS), zone de
// prise 48 × 56 px, pointe = point envoyé, `touch-action: none` et annulation des
// touchstart/touchmove/contextmenu/dragstart sur le repère ; pendant un glissement au
// doigt, loupe (`lib/maploupe.js`) : mêmes tuiles, zoom + 2, au-dessus du doigt.
function mountAdjustMap(container, { lat, lon, zoom, centerOnly }, onSet) {
  // Remontage sur le même cadre (choix d'un quartier) : on détruit l'instance précédente
  // — Leaflet refuse d'initialiser deux fois le même conteneur.
  if (container.__adjust) { try { container.__adjust.destroy(); } catch (_) { /* déjà parti */ } }
  clear(container);
  if (!window.L) { container.textContent = "(carte indisponible)"; return () => null; }
  const hasView = lat != null && lon != null;
  const hasPoint = hasView && !centerOnly;
  let la = hasView ? lat : 40.0, lo = hasView ? lon : -3.7;
  let placed = hasPoint;
  const coarse = !!(window.matchMedia && window.matchMedia("(pointer: coarse)").matches);
  const canvas = el("div", { class: "voyageur-map-canvas" });
  const fsOpen = el("button", { type: "button", class: "voyageur-map-fs" },
    icon("maximize-2", 15), " ", tr("map_fs_open"));
  const fsClose = el("button", { type: "button", class: "voyageur-map-fs-close",
                                 "aria-label": tr("map_fs_close") },
    icon("x", 16), " ", tr("map_fs_close"));
  const fsValidate = el("button", { type: "button", class: "btn btn-primary voyageur-map-fs-ok" },
    icon("check", 16), " ", tr("map_fs_validate"));
  const fsBar = el("div", { class: "voyageur-map-fsbar" }, fsValidate);
  mount(container, canvas, fsOpen, fsClose, fsBar);
  const next = container.nextElementSibling;
  if (coarse && container.parentNode
      && !(next && next.classList.contains("voyageur-map-touch"))) {
    const hint = el("p", { class: "muted small voyageur-map-touch" }, tr("map_touch_hint"));
    container.parentNode.insertBefore(hint, container.nextSibling);
  }
  refreshIcons();
  const map = window.L.map(canvas, { dragging: !coarse })
    .setView([la, lo], hasView ? (zoom || 16) : 5);
  window.L.tileLayer(TILE_URL, { attribution: "© OpenStreetMap", maxZoom: TILE_MAX_ZOOM }).addTo(map);
  // V2-110 : repère NON-image (div + SVG) — l'<img> par défaut ouvrait le menu d'image
  // d'iOS à l'appui long ; garde-fous tactiles posés sur l'élément (lib/maploupe.js).
  const marker = window.L.marker([la, lo], { draggable: true, icon: pinIcon(window.L) }).addTo(map);
  // Les Leaflet simulés minimaux des harnais n'ont pas getElement : sans élément, pas de garde.
  const pin = typeof marker.getElement === "function" ? marker.getElement() : null;
  const lastPointer = pin ? guardPin(pin) : () => null;
  if (pin) pin.setAttribute("aria-label", tr("map_pin"));
  const loupe = pin && map.project ? createLoupe(container, map, { url: TILE_URL, maxZoom: TILE_MAX_ZOOM }) : null;
  let loupeOn = false;
  const set = (a, o) => { la = a; lo = o; placed = true; if (onSet) onSet(la, lo); };
  marker.on("dragstart", () => {
    // Loupe au doigt/stylet seulement (la souris ne cache rien) — réglage LOUPE.withMouse.
    loupeOn = !!loupe && (lastPointer() !== "mouse" || LOUPE.withMouse);
    if (loupeOn) loupe.show(marker.getLatLng());
  });
  marker.on("drag", () => { if (loupeOn) loupe.move(marker.getLatLng()); });
  marker.on("dragend", () => {
    if (loupe) loupe.hide();
    loupeOn = false;
    const p = marker.getLatLng(); set(p.lat, p.lng);
  });
  map.on("click", (e) => { marker.setLatLng(e.latlng); set(e.latlng.lat, e.latlng.lng); });
  // V2-110 : journal (?journal=1) — événements du repère et de la carte, Leaflet compris.
  let offJournal = null, journalGone = false;
  if (journal) {
    journal.then((log) => {
      if (journalGone || !log) return;
      offJournal = wireMapJournal(log, container, map, marker, loupe);
    }).catch(() => { /* diagnostic : jamais bloquant */ });
  }
  setTimeout(() => map.invalidateSize(), 80);
  let ro = null;
  if (window.ResizeObserver) {
    ro = new ResizeObserver(() => map.invalidateSize());
    ro.observe(container);
  }

  // Plein écran : relit centre + zoom, bascule la classe, invalide la taille, repose.
  let full = false;
  const resize = (on) => {
    const c = map.getCenter ? map.getCenter() : null;
    const z = map.getZoom ? map.getZoom() : null;
    full = on;
    container.classList.toggle("is-fullscreen", on);
    document.documentElement.classList.toggle("voyageur-map-locked", on);
    if (coarse && map.dragging) { if (on) map.dragging.enable(); else map.dragging.disable(); }
    map.invalidateSize({ pan: false });
    if (c && z != null) map.setView(c, z, { animate: false });
  };
  const onKey = (e) => { if (e.key === "Escape" && full) { e.preventDefault(); exitFull(); } };
  const enterFull = () => {
    if (full) return;
    resize(true);
    document.addEventListener("keydown", onKey);
    fsValidate.focus();
  };
  const exitFull = () => {
    if (!full) return;
    resize(false);
    document.removeEventListener("keydown", onKey);
    fsOpen.focus();
  };
  fsOpen.onclick = enterFull;
  fsClose.onclick = exitFull;
  fsValidate.onclick = exitFull;      // le point est déjà retenu : valider = revenir au parcours
  container.__adjust = {
    loupe,                            // V2-110 : stats des tuiles lues par les harnais
    destroy() {
      exitFull();
      if (ro) ro.disconnect();
      journalGone = true;
      if (offJournal) offJournal();
      if (loupe) loupe.destroy();
      map.remove();
      container.__adjust = null;
    },
  };

  if (hasPoint && onSet) onSet(la, lo);
  // V2-80 : sans point posé, AUCUNE position — avant, le getter rendait le repli
  // (40.0, -3.7) : une reprise cliquée sans toucher la carte régénérait le guide au
  // centre de l'Espagne. Le serveur garde alors le point de la commande.
  return () => (placed ? { lat: la, lon: lo } : null);
}

// Cadrage de la carte selon ce que le géocodage a su rendre (V2-68c). Un repère large
// (commune/code postal/pays) se montre de loin — le client zoome vers chez lui.
const HINT_ZOOM = { city: 12, postal: 12, country: 6 };
function startZoom(geo, precise) {
  if (!geo.found) return HINT_ZOOM[geo.hint_level] || 10;
  return precise ? 16 : 13;      // centroïde/mismatch : de quoi reconnaître le secteur
}

// ── Dispatcher ────────────────────────────────────────────────────────────────
export function renderVoyageur(root, seg, params) {
  resolveLang(params);
  // V2-109b : journal d'événements à l'écran, SEULEMENT avec `journal=1` dans l'adresse —
  // sans lui, le module n'est pas même chargé (aucun nœud, aucun écouteur).
  if (urlFlag("journal") === "1") {
    journal = journal || import("../lib/eventlog.js").then((m) => m.installEventLog({ header: [
      navigator.userAgent,
      "pointer:coarse=" + (window.matchMedia ? matchMedia("(pointer: coarse)").matches : "?") +
        " maxTouchPoints=" + navigator.maxTouchPoints + " sélecteur=" + pickerMode(),
    ] }));
    journal.catch(() => { journal = null; /* diagnostic : jamais bloquant */ });
  }
  const step = seg[0] || "";
  if (step === "adresse") return renderAdresse(root);
  if (step === "merci") return renderMerci(root, seg[1]);
  if (step === "reprise") return renderReprise(root, seg[1]);
  if (step === "renvoi") return renderRenvoi(root);
  return renderOffer(root);
}

// ── 1. Offre ──────────────────────────────────────────────────────────────────
async function renderOffer(root) {
  let price = "";
  // V2-106 : où le guide est disponible — la MÊME liste que le sélecteur de pays, lue sur
  // le serveur, noms dans la langue de la page. Liste injoignable → la mention se tait.
  const [offer, open] = await Promise.allSettled([api.guestOffer(), api.guestCountries()]);
  if (offer.status === "fulfilled" && offer.value) {
    price = money(offer.value.price_cts, offer.value.currency);
  } /* prix indisponible : le CTA reste sans montant */
  const codes = open.status === "fulfilled" && open.value && Array.isArray(open.value.countries)
    ? open.value.countries : null;
  const where = codes === null ? null
    : el("p", { class: "voyageur-where" }, icon("map-pin", 14), " ",
         codes.length ? tr("offer_where", { list: countryNamesList(codes, LANG) })
                      : tr("offer_where_none"));
  mount(root, shell(
    el("p", { class: "eyebrow" }, tr("offer_eyebrow")),
    el("h1", {}, tr("offer_title")),
    el("p", { class: "voyageur-promise" }, tr("offer_promise")),
    where,
    el("p", { class: "muted" }, tr("offer_desc")),
    el("div", { class: "voyageur-price" }, price),
    el("button", { class: "btn btn-primary btn-block",
      onClick: () => navigate("#/voyageur/adresse") },
      tr("offer_cta") + (price ? ` — ${price}` : "")),
    el("a", { class: "muted-link center", href: "#/voyageur/renvoi" }, tr("offer_have")),
  ));
}

// ── 2. Adresse + carte + récapitulatif → Checkout ────────────────────────────
// Pays OUVERTS à la vente (V2-106) : la seule liste proposée, lue sur le serveur. null =
// liste injoignable (le sélecteur reste vide, la demande de pays reste possible).
async function loadOpenCountries() {
  try {
    const r = await api.guestCountries();
    return r && Array.isArray(r.countries) ? r.countries : null;
  } catch (_) { return null; }
}

// Refus « pays non ouvert » du serveur (V2-106) — liste périmée ou lien direct.
function isNotOpen(e) {
  return e instanceof ApiError && !!e.detail && e.detail.code === "country_not_open";
}

// « Mon pays n'est pas dans la liste » (V2-106) : pays (TOUS les pays), lieu souhaité
// (facultatif), e-mail → `POST /api/guest-guides/country-requests`. Aucune commande, aucun
// paiement. Un pays déjà ouvert n'est pas « demandé » : il est choisi dans le tunnel.
let REQ_SEQ = 0;
function countryRequestBox({ openCodes, mainEmail, onAlreadyOpen }) {
  const id = `country-request-${++REQ_SEQ}`;
  const picker = countryPicker({ lang: LANG, placeholder: tr("country_ph"),
                                 noMatch: tr("country_none") });
  const place = el("input", { type: "text", maxlength: "200", autocomplete: "off" });
  const email = el("input", { type: "email", autocomplete: "email", maxlength: "254" });
  const err = el("div", { class: "errbox hidden", role: "alert" });
  const ok = el("div", { class: "okbox hidden", role: "status" });
  const btn = el("button", { class: "btn btn-primary btn-block", type: "submit" }, tr("req_cta"));
  const showErr = (m) => { err.textContent = m; err.classList.remove("hidden"); };
  const form = el("form", {
    novalidate: true,
    onsubmit: async (e) => {
      e.preventDefault();
      err.classList.add("hidden");
      const cc = picker.code;
      const em = email.value.trim();
      picker.input.classList.toggle("input-error", !cc);
      if (!cc || !/.+@.+\..+/.test(em)) return showErr(tr("req_err"));
      if (openCodes.includes(cc)) {
        onAlreadyOpen(cc);
        ok.textContent = tr("req_already"); ok.classList.remove("hidden");
        return;
      }
      btn.disabled = true;
      try {
        await api.guestCountryRequest({ country_code: cc, place: place.value.trim() || null,
                                        email: em, lang: LANG });
        ok.textContent = tr("req_done"); ok.classList.remove("hidden");
        form.classList.add("hidden");
      } catch (e2) {
        btn.disabled = false;
        showErr(e2 instanceof ApiError && e2.status === 429 ? tr("req_rate") : tr("generic_err"));
      }
    },
  },
    el("div", { class: "field" },
      el("label", { class: "combo-label", for: picker.input.id }, tr("f_country")),
      picker.node),
    el("label", { class: "field" }, el("span", {}, tr("f_req_place")), place),
    el("label", { class: "field" }, el("span", {}, tr("f_email")), email),
    err, btn);
  const node = el("section", { class: "voyageur-request hidden", id, "aria-labelledby": `${id}-t` },
    el("h2", { id: `${id}-t` }, tr("req_title")),
    el("p", { class: "muted small" }, tr("req_intro")),
    ok, form);
  return {
    node, picker,
    get isOpen() { return !node.classList.contains("hidden"); },
    /** Ouvre la demande, préremplie avec `code` (et l'e-mail déjà saisi plus haut). */
    open(code) {
      node.classList.remove("hidden");
      if (code) picker.choose(code);
      if (!email.value) email.value = mainEmail() || "";
      if (!form.classList.contains("hidden")) ok.classList.add("hidden");
      node.scrollIntoView({ behavior: "smooth", block: "nearest" });
    },
    close() { node.classList.add("hidden"); },
  };
}

async function renderAdresse(root) {
  const openCodes = await loadOpenCountries();
  const fields = {
    address_line1: el("input", { type: "text", autocomplete: "street-address" }),
    postal_code: el("input", { type: "text", autocomplete: "postal-code" }),
    city: el("input", { type: "text", required: true }),
    email: el("input", { type: "email", required: true, autocomplete: "email" }),
  };
  // V2-103 : pays choisi par son NOM (liste filtrée, langue de la page) ; l'API reçoit
  // toujours le code ISO à deux lettres (`country.code`). V2-106 : la liste est celle des
  // pays OUVERTS (serveur) ; un seul pays ouvert → préchoisi, sinon le champ démarre vide.
  const country = countryPicker({ lang: LANG, placeholder: tr("country_ph"),
                                  noMatch: tr("country_none"), codes: openCodes || [] });
  if (openCodes && openCodes.length === 1) country.choose(openCodes[0]);
  const request = countryRequestBox({
    openCodes: openCodes || [],
    mainEmail: () => fields.email.value.trim(),
    onAlreadyOpen: (cc) => country.choose(cc),
  });
  const missingLink = el("button", {
    type: "button", class: "link-btn muted-link country-missing",
    "aria-controls": request.node.id, "aria-expanded": "false",
  }, tr("country_missing"));
  missingLink.onclick = () => {
    if (request.isOpen) request.close(); else request.open(null);
    missingLink.setAttribute("aria-expanded", String(request.isOpen));
  };
  const errBox = el("div", { class: "errbox hidden" });
  const mapWrap = el("div", { class: "voyageur-mapwrap hidden" });
  const hoodsBox = el("div", { class: "voyageur-hoods hidden" });
  const mapEl = el("div", { class: "voyageur-map" });
  const mapMsg = el("p", { class: "muted small" });
  const recap = el("div", { class: "voyageur-recap hidden" });
  let getPoint = () => null;

  const field = (key, label) =>
    el("label", { class: "field" }, el("span", {}, label), fields[key]);

  const locateBtn = el("button", { class: "btn btn-block", type: "button" }, tr("locate"));
  const showErr = (m) => { errBox.textContent = m; errBox.classList.remove("hidden"); };
  const hideErr = () => errBox.classList.add("hidden");
  // Le serveur refuse ce pays (V2-106) : on le DIT, on retire la carte et on ouvre la
  // demande préremplie avec ce pays — jamais d'erreur brute, jamais de paiement.
  const notOpen = (cc) => {
    showErr(tr("not_open"));
    mapWrap.classList.add("hidden");
    setPlacing(mapWrap, false);
    request.open(cc);
    missingLink.setAttribute("aria-expanded", "true");
  };

  locateBtn.onclick = async () => {
    hideErr();
    const city = fields.city.value.trim();
    const cc = country.code;
    country.input.classList.toggle("input-error", !cc);
    const email = fields.email.value.trim();
    if (!city || cc.length !== 2 || !/.+@.+\..+/.test(email)) {
      return showErr(tr("err_fields"));
    }
    const addr1 = fields.address_line1.value.trim() || null;
    const pc = fields.postal_code.value.trim() || null;
    locateBtn.disabled = true;
    try {
      let geo = { found: false };
      let geoErr = false;
      try {
        geo = await api.guestGeocode({ address_line1: addr1, postal_code: pc, city, country_code: cc });
      } catch (e) {
        if (isNotOpen(e)) return notOpen(cc);                  // V2-106 : pays non ouvert
        geo = { found: false }; geoErr = true;                 // réseau/timeout → placement manuel
      }
      // Précision (V2-68 p1) : rue/quartier OK ; « city »/mismatch/introuvable = imprécis
      // → on IMPOSE un ancrage (choix de quartier pour une grande ville, sinon ajustement).
      const precise = geo.found && (geo.accuracy === "rooftop" || geo.accuracy === "street");

      // État d'ancrage : « validé » si PRÉCIS, ou AJUSTÉ à la main, ou quartier CHOISI.
      // `anchorCity` porte le quartier retenu (titre « Shibuya »). syncPay et payBtn sont
      // définis AVANT `mountAdjustMap` (V2-68b) : `mountAdjustMap` appelle `onSet` de
      // façon SYNCHRONE au montage quand un point est fourni → référencer syncPay après
      // le levait en zone morte (le tunnel gelait). On ignore ce 1er appel de montage
      // (`mounted`) pour ne PAS débloquer le paiement sans ajustement réel du client.
      let anchored = precise;
      let anchorCity = city;
      // Type d'ancrage (V2-96b), enregistré avec la commande puis sur le guide : adresse
      // trouvée et acceptée telle quelle, point placé/déplacé à la main, ou quartier
      // choisi sans toucher au point. L'onglet « Arriver » guide vers le LOGEMENT dans
      // les deux premiers cas, vers le SECTEUR dans le troisième.
      let anchorKind = precise ? "address" : null;
      const payBtn = el("button", { class: "btn btn-primary btn-block", type: "button" },
        tr("pay", { price: "" }).trim());
      let priceLabel = tr("pay", { price: "" }).trim();
      const syncPay = () => {
        payBtn.disabled = !anchored;
        payBtn.textContent = priceLabel;
      };
      api.guestOffer().then((o) => { priceLabel = tr("pay", { price: money(o.price_cts, o.currency) }); syncPay(); })
        .catch(() => {});
      payBtn.onclick = async () => {
        const pt = getPoint();
        if (!anchored || !pt || pt.lat == null) return showErr(tr("err_locate"));
        payBtn.disabled = true; payBtn.textContent = tr("paying");
        try {
          const r = await api.guestCheckout({
            email, city: anchorCity, country_code: cc,
            address_line1: addr1, postal_code: pc,
            region: anchorCity !== city ? city : null,   // quartier choisi → ville en région
            lat: pt.lat, lon: pt.lon, anchor_kind: anchorKind, lang: LANG });
          redirect(r.url);
        } catch (e) {
          payBtn.disabled = false;
          if (isNotOpen(e)) return notOpen(cc);                // V2-106 : pays non ouvert
          showErr(e instanceof ApiError ? e.message : tr("generic_err"));
        }
      };

      // Puces de quartier — ancrage précis en un tap (V2-68 p2), montées à l'arrivée
      // de la liste (asynchrone, cf. plus bas) et non plus avant la carte.
      const showHoods = (hoods) => {
        clear(hoodsBox);
        mapMsg.textContent = tr("need_precise");
        hoodsBox.appendChild(el("p", { class: "muted small" }, tr("choose_area")));
        const chips = el("div", { class: "hood-chips" });
        hoods.forEach((h) => {
          const b = el("button", { class: "btn hood-chip", type: "button" }, h.name);
          b.onclick = () => {
            let m2 = false;
            getPoint = mountAdjustMap(mapEl, { lat: h.lat, lon: h.lon, zoom: 14 }, () => {
              if (!m2) return; anchored = true; anchorKind = "placed"; syncPay();
            });
            m2 = true;
            anchorCity = h.name;            // le guide s'ancre et se titre sur le quartier
            anchored = true;                // choisir un quartier VAUT ancrage
            anchorKind = "neighborhood";    // … mais le point reste le centre du quartier
            [...chips.children].forEach((c) => c.classList.remove("on"));
            b.classList.add("on");
            const h2 = recap.querySelector("h2");
            if (h2) h2.textContent = tr("recap", { city: anchorCity });
            mapMsg.textContent = tr("map_hint");
            syncPay();
          };
          chips.appendChild(b);
        });
        hoodsBox.appendChild(chips);
        hoodsBox.classList.remove("hidden");
      };

      // Carte d'ajustement, CENTRÉE sur le point retourné (même imprécis). Le 1er `onSet`
      // (appel synchrone du montage) est ignoré → un point imprécis ne débloque PAS le
      // paiement tant que le client ne l'a pas déplacé.
      mapWrap.classList.remove("hidden");
      setPlacing(mapWrap, true);       // V2-108 : AVANT le montage → Leaflet naît à la bonne taille
      // Repère de départ (V2-68c) : le point trouvé, ou — adresse introuvable — le
      // repère servi par l'API (commune → code postal → pays). Un géocodage
      // infructueux OUVRE le placement manuel, il ne ferme jamais le parcours.
      const start = { lat: geo.lat != null ? geo.lat : null,
                      lon: geo.lon != null ? geo.lon : null,
                      zoom: startZoom(geo, precise) };
      let mounted = false;
      getPoint = mountAdjustMap(mapEl, start, () => {
        if (!mounted) return;              // montage : pas une interaction du client
        anchored = true; anchorKind = "placed"; syncPay();
      });
      mounted = true;

      // UN SEUL chemin, « pose le point » : imprécision, mismatch, adresse introuvable ou
      // panne de géocodage aboutissent tous à la même carte de placement, avec un message
      // qui dit ce qui s'est passé. Jamais d'impasse (V2-68b p3, V2-68c p1-2).
      clear(hoodsBox);
      hoodsBox.classList.add("hidden");
      mapMsg.textContent = precise ? tr("map_hint")
        : (geo.found ? tr("need_precise")
                     : (geoErr ? tr("geo_error") : tr("map_notfound")));

      clear(recap);
      mount(recap, el("h2", {}, tr("recap", { city: anchorCity })), payBtn);
      recap.classList.remove("hidden");
      syncPay();
      // V2-108 : la carte agrandie s'amène en haut d'écran ; le bouton de paiement reste
      // visible, collé en bas (`.voyageur-recap` sticky) tant qu'on parcourt la carte.
      mapWrap.scrollIntoView({ behavior: "smooth", block: "start" });

      // Les quartiers d'une grande ville (V2-68 p2) sont un RACCOURCI, jamais un
      // PRÉALABLE : leur résolution passe par Overpass et peut demander près d'une minute
      // (48,7 s mesurés sur « Xërxë, XK » — deux miroirs en timeout avant la liste vide).
      // Les attendre gelait tout le parcours — bouton grisé, ni carte ni message — ce que
      // le client décrit comme « ça s'arrête ». Ils arrivent donc APRÈS, et seulement si
      // le client n'a pas déjà posé son point entre-temps (ne rien bouger sous son doigt).
      if (!precise && geo.found) {
        api.guestNeighborhoods({ address_line1: addr1, postal_code: pc, city, country_code: cc })
          .then((hoods) => { if (hoods && hoods.length && !anchored) showHoods(hoods); })
          .catch(() => { /* pas de quartiers : l'ajustement du point suffit */ });
      }
    } finally {
      locateBtn.disabled = false;          // TOUJOURS réarmé — jamais grisé sans issue
    }
  };

  if (openCodes === null) showErr(tr("countries_err"));
  mount(root, shell(
    el("h1", {}, tr("addr_title")),
    el("p", { class: "muted" }, tr("addr_intro")),
    errBox,
    field("address_line1", tr("f_address")),
    el("div", { class: "field-row" },
      field("postal_code", tr("f_postal")), field("city", tr("f_city"))),
    el("div", { class: "field-row" },
      // <div>, pas <label> englobant : un clic dans la liste ne doit pas « recliquer » le champ
      el("div", { class: "field" },
        el("label", { class: "combo-label", for: country.input.id }, tr("f_country")),
        country.node,
        missingLink),
      field("email", tr("f_email"))),
    request.node,
    locateBtn,
    mapWrap,
    backLink("#/voyageur"),
  ));
  mount(mapWrap, hoodsBox, mapEl, mapMsg, recap);
}

// ── 3. Merci (polling + installation) ────────────────────────────────────────
function renderMerci(root, token) {
  const status = el("div", { class: "voyageur-status" });
  // Portes de sortie TOUJOURS présentes (V2-64) : quel que soit l'état, l'utilisateur
  // n'est jamais bloqué sur cette page.
  mount(root, shell(el("h1", {}, tr("merci_title")), status, exitDoors()));
  refreshIcons();
  if (!token) { status.textContent = tr("generic_err"); return; }
  // V2-102b : la page du guide (même origine) y lit la commande pour « Revenir à ma
  // commande » si l'aperçu est dépublié. Commodité locale, jamais une autorisation.
  try { localStorage.setItem("casaguide:guest-order", token); } catch (_) { /* privé */ }

  let stopped = false;
  let shownSlow = false;
  const startedAt = Date.now();
  // Au-delà de ce délai, message honnête (20-30 min selon la région, arrive par e-mail,
  // « vous pouvez fermer la page ») — l'ancien « ~10 minutes » était faux hors zones denses.
  const SLOW_AFTER_MS = 12 * 60 * 1000;
  // V2-102b : l'aperçu publié pendant la génération (`preview_url`) est PROPOSÉ (bouton),
  // jamais imposé — sauf si le serveur le demande (`preview_auto_open`, réglage
  // CASAGUIDE_GUEST_PREVIEW_AUTO_OPEN). La page continue d'interroger la commande.
  let previewUrl = null;
  const preparing = (slow) => {
    if (previewUrl) return;          // l'aperçu proposé reste à l'écran (le message lent ne le remplace pas)
    mount(status,
      el("div", { class: "spinner-inline" }, icon("loader", 22)),
      el("p", { class: "muted" }, tr(slow ? "merci_slow" : "merci_prep")));
    refreshIcons();
  };
  preparing(false);

  const previewReady = (order) => {
    if (previewUrl === order.preview_url) return;
    previewUrl = order.preview_url;
    mount(status,
      el("div", { class: "okbox" }, tr("merci_preview_ready")),
      el("p", { class: "muted" }, tr("merci_preview_text")),
      el("a", { class: "btn btn-primary btn-block", href: previewUrl }, tr("merci_preview_open")),
      el("div", { class: "spinner-inline" }, icon("loader", 22)));
    refreshIcons();
    if (order.preview_auto_open) {
      let opened = false;
      try {
        opened = sessionStorage.getItem(`casaguide:preview-opened:${token}`) === "1";
        sessionStorage.setItem(`casaguide:preview-opened:${token}`, "1");
      } catch (_) { /* privé */ }
      if (!opened) redirect(previewUrl);   // une fois : le retour arrière ne reboucle pas
    }
  };

  const ready = (order) => {
    stopped = true;
    const guideUrl = order.guide_url;
    const openBtn = el("a", { class: "btn btn-primary btn-block", href: guideUrl },
      tr("merci_open"));
    const installBtn = el("a", { class: "btn btn-block", href: guideUrl },
      icon("download", 16), " ", tr("merci_install"));
    mount(status,
      el("div", { class: "okbox" }, tr("merci_ready")),
      openBtn, installBtn,
      el("p", { class: "muted small" }, tr("merci_install_hint")));
    refreshIcons();
  };
  // V2-107 — commande RETENUE (guide incomplet après la relance immédiate) : message
  // calme, plus de roue qui tourne ; « Voir l'aperçu » s'il existe. La page continue
  // d'interroger (lentement) : la livraison complète l'emporte dès qu'elle arrive.
  let heldShown = null;
  const held = (order) => {
    const key = order.preview_url || "";
    if (heldShown === key) return;
    heldShown = key;
    const parts = [el("div", { class: "infobox voyageur-held" }, tr("merci_held"))];
    if (order.preview_url) {
      parts.push(el("a", { class: "btn btn-primary btn-block", href: order.preview_url },
        tr("merci_preview_open")));
    }
    mount(status, ...parts);
    refreshIcons();
  };
  const failed = () => {
    stopped = true;
    mount(status,
      el("div", { class: "errbox" }, tr("merci_failed")),
      el("a", { class: "btn btn-primary btn-block", href: `#/voyageur/reprise/${token}` },
        tr("merci_reprise")));
  };

  // La page CONCLUT toujours : 'done' → arrêt du polling + lien du guide ; 'failed' →
  // lien de reprise ; au-delà de N minutes → message honnête, on ralentit le polling mais
  // on continue (si la génération aboutit encore, on affiche le guide). Le backend garantit
  // par ailleurs qu'aucune commande payée ne reste orpheline (chien de garde V2-64).
  const poll = async () => {
    if (stopped) return;
    try {
      const o = await api.guestOrder(token);
      if (o.status === "done" && o.guide_url) return ready(o);
      if (o.status === "failed") return failed();
      if (o.status === "held") {
        held(o);
        setTimeout(poll, 60000);
        return;
      }
      if (o.status === "generating" && o.preview_url) previewReady(o);
    } catch (_) { /* transitoire : on re-tente */ }
    if (stopped) return;
    if (!shownSlow && heldShown === null && Date.now() - startedAt > SLOW_AFTER_MS) {
      shownSlow = true;
      preparing(true);
    }
    setTimeout(poll, shownSlow ? 15000 : 4000);
  };
  poll();
}

// ── 4. Reprise (ré-ajuste le point, sans repayer) ────────────────────────────
function renderReprise(root, token) {
  const errBox = el("div", { class: "errbox hidden" });
  const okBox = el("div", { class: "okbox hidden" });
  const mapEl = el("div", { class: "voyageur-map" });
  let getPoint = () => null;
  const cta = el("button", { class: "btn btn-primary btn-block", type: "button" },
    tr("reprise_cta"));
  cta.onclick = async () => {
    const pt = getPoint();
    cta.disabled = true;
    try {
      await api.guestRetry(token, pt && pt.lat != null ? { lat: pt.lat, lon: pt.lon } : {});
      okBox.textContent = tr("reprise_done"); okBox.classList.remove("hidden");
      errBox.classList.add("hidden"); cta.classList.add("hidden");
    } catch (e) {
      cta.disabled = false;
      errBox.textContent = e instanceof ApiError ? e.message : tr("generic_err");
      errBox.classList.remove("hidden");
    }
  };
  const intro = el("p", { class: "muted" }, tr("reprise_intro"));
  mount(root, shell(
    el("h1", {}, tr("reprise_title")),
    intro,
    okBox, errBox, mapEl,
    el("p", { class: "muted small" }, tr("map_hint")),
    el("div", { class: "voyageur-actions" }, cta),
  ));
  setPlacing(mapEl, true);           // V2-108 : même carte agrandie que le parcours
  // V2-80 — la carte s'ouvre sur le point ENREGISTRÉ de la commande, à défaut sur son
  // PAYS (`map_start`, calculé côté serveur) — jamais l'Espagne par défaut pour une
  // commande indonésienne. Le texte suit le MOTIF : un incident technique n'est pas une
  // adresse à corriger. Si le suivi est injoignable, la carte garde son repli historique.
  api.guestOrder(token).then((o) => {
    if (o && o.failure_kind === "technical") intro.textContent = tr("reprise_intro_tech");
    const st = o && o.map_start;
    // zoom < 16 = repère (pays/commune), pas le point de la commande → cadrage seul.
    getPoint = mountAdjustMap(mapEl, st ? { lat: st.lat, lon: st.lon, zoom: st.zoom,
                                            centerOnly: st.zoom < 16 }
                                        : { lat: null, lon: null }, () => {});
  }).catch(() => {
    getPoint = mountAdjustMap(mapEl, { lat: null, lon: null }, () => {});
  });
}

// ── 5. Renvoi (« Retrouver mon guide ») ──────────────────────────────────────
function renderRenvoi(root) {
  const emailInput = el("input", { type: "email", required: true, autocomplete: "email" });
  const okBox = el("div", { class: "okbox hidden" });
  const btn = el("button", { class: "btn btn-primary btn-block", type: "submit" },
    tr("renvoi_cta"));
  const form = el("form", {
    onsubmit: async (e) => {
      e.preventDefault();
      btn.disabled = true;
      try { await api.guestResend({ email: emailInput.value.trim() }); } catch (_) {}
      okBox.textContent = tr("renvoi_done"); okBox.classList.remove("hidden");
      form.classList.add("hidden");
    },
  }, el("label", { class: "field" }, el("span", {}, tr("f_email")), emailInput), btn);
  mount(root, shell(
    el("h1", {}, tr("renvoi_title")),
    el("p", { class: "muted" }, tr("renvoi_intro")),
    okBox, form,
    backLink("#/voyageur"),
  ));
}
