"""Rendu HTML du guide voyageur (M-08, §3.2 du CdC).

L'endpoint public `GET /g/{token}` sert une **page HTML** (et non plus le JSON
brut) : contenu rendu côté serveur pour être robuste (accessible sans JS,
consultable hors-ligne après mise en cache, testable) puis enrichi côté client
par les modules de `frontend/guide/` (carte Leaflet, filtres, visionneuse,
QR wifi, PWA).

Principes :
  * tout est déjà en base — aucun appel externe (invariant 4) ;
  * les secrets (wifi, boîte à clés) ne sont **jamais** dans ce HTML : ils sont
    chargés à la demande via `GET /g/{token}/secrets` (déchiffrement à la
    demande, §8) et injectés côté client dans les emplacements réservés ;
  * échappement systématique du contenu propriétaire (`html.escape`) : le
    Markdown est transformé après échappement — aucun HTML injectable.

L'identité visuelle (sable/mer, Fraunces + Instrument Sans, cartes « distance
d'abord », liseré de couleur de chapitre) est celle du prototype validé
`guide_preview.html`, industrialisée dans `frontend/guide/guide.css`.
"""
from __future__ import annotations

import datetime as _dt
import html
import json
import re
import unicodedata
import urllib.parse as _url
from pathlib import Path
from typing import Any

from enrich import airports as _airports                 # V2-96d : ordre des aéroports
from enrich.sector import display_place as _guest_place   # V2-97 : libellé du lieu
from enrich import overpass as _overpass                 # V2-89 : règles tabac par pays
from enrich import content_rules as _content_rules       # V2-98 : qualité du contenu

from . import i18n as _i18n_mod
from .assets import versioned
from .poi_icons import category_icon_svg, category_rank

# Noms de jours localisés (V2-33) : Babel/CLDR est l'équivalent SERVEUR d'un
# `Intl.DateTimeFormat(locale, {weekday:'long'})` — même source de vérité (CLDR),
# donc SSR et client rendent le même mot. Aucune clé i18n, 7 langues gratuites.
try:
    from babel import Locale as _BabelLocale       # V2-59 : noms de pays localisés (CLDR)
    from babel.dates import format_date as _babel_format_date
    from babel.dates import format_time as _babel_format_time
except Exception:  # pragma: no cover — Babel est une dépendance déclarée
    _BabelLocale = None
    _babel_format_date = None
    _babel_format_time = None
# 2024-01-01 est un LUNDI (ISO weekday 1) → jour n = pivot + (n-1) jours.
_WEEKDAY_PIVOT = _dt.date(2024, 1, 1)

# Locale Open Graph par langue (M-25) : repli fr_FR.
# og:locale par langue rendue (V2-51b : fr_FR s'affichait sur les pages de/it/nl/sq).
_OG_LOCALE = {"fr": "fr_FR", "en": "en_GB", "es": "es_ES", "it": "it_IT",
              "de": "de_DE", "nl": "nl_NL", "sq": "sq_AL"}

# Les 7 langues offertes par le produit (registre V2-21a). Sert au test d'exhaustivité
# des dictionnaires i18n auto-suffisants EN CODE (_UI7, _EMERGENCY_LABELS).
GUIDE_LANGS = ("fr", "en", "es", "it", "de", "nl", "sq")

# Libellés d'interface du guide qui doivent être AUTO-SUFFISANTS dans les 7 langues, EN
# CODE (V2-51b) — indépendamment de l'overlay `ui_translations` en base (qui, non peuplé
# pour une langue, laissait fuiter le français : « Horaires indicatifs » en DE). Rendus
# par `_t7`. Un test d'exhaustivité vérifie les 7 langues pour chaque clé.
_UI7: dict[str, dict[str, str]] = {
    "hours_indicative": {"fr": "Horaires indicatifs", "en": "Indicative hours",
                         "es": "Horario orientativo", "it": "Orari indicativi",
                         "de": "Zeiten ohne Gewähr", "nl": "Indicatieve openingstijden",
                         "sq": "Orari orientues"},
    "hours_closed": {"fr": "fermé", "en": "closed", "es": "cerrado", "it": "chiuso",
                     "de": "geschlossen", "nl": "gesloten", "sq": "mbyllur"},
    # V2-62b : sur-titre de la vignette de partage (og:image). Peint en capitales
    # par `build_og_image` → la vignette suit la langue du lien partagé.
    "og_eyebrow": {"fr": "Votre guide de séjour", "en": "Your stay guide",
                   "es": "Tu guía de estancia", "it": "La tua guida di soggiorno",
                   "de": "Ihr Aufenthaltsguide", "nl": "Uw verblijfsgids",
                   "sq": "Udhëzuesi juaj i qëndrimit"},
    # V2-102b — écran de l'APERÇU (guide voyageur à l'étape `preview`). `{list}` = les
    # rubriques encore en préparation, construites depuis `/data.preview` (jamais en dur).
    "preview_banner": {
        "fr": "Aperçu de votre guide. Encore en préparation : {list}. "
              "Tout arrive dans une minute ou deux.",
        "en": "Preview of your guide. Still being prepared: {list}. "
              "Everything arrives in a minute or two.",
        "es": "Vista previa de tu guía. Aún en preparación: {list}. "
              "Todo llega en un minuto o dos.",
        "it": "Anteprima della tua guida. Ancora in preparazione: {list}. "
              "Tutto arriva tra un minuto o due.",
        "de": "Vorschau Ihres Guides. Noch in Vorbereitung: {list}. "
              "Alles folgt in ein bis zwei Minuten.",
        "nl": "Voorbeeld van uw gids. Nog in voorbereiding: {list}. "
              "Alles volgt binnen een minuut of twee.",
        "sq": "Pamje paraprake e udhëzuesit tuaj. Ende në përgatitje: {list}. "
              "Gjithçka vjen për një a dy minuta."},
    # Même bandeau quand aucune rubrique en attente n'a de place dans la page.
    "preview_banner_nolist": {
        "fr": "Aperçu de votre guide. Le guide complet arrive dans une minute ou deux.",
        "en": "Preview of your guide. The complete guide arrives in a minute or two.",
        "es": "Vista previa de tu guía. La guía completa llega en un minuto o dos.",
        "it": "Anteprima della tua guida. La guida completa arriva tra un minuto o due.",
        "de": "Vorschau Ihres Guides. Der vollständige Guide folgt in ein bis zwei Minuten.",
        "nl": "Voorbeeld van uw gids. De volledige gids volgt binnen een minuut of twee.",
        "sq": "Pamje paraprake e udhëzuesit tuaj. Udhëzuesi i plotë vjen për një a dy "
              "minuta."},
    # V2-107 — guide RETENU (incomplet après la relance immédiate) : plus de promesse
    # « une minute ou deux ».
    "preview_banner_held": {
        "fr": "La préparation prend plus de temps que prévu. Vous recevrez votre guide "
              "par e-mail dès qu'il est complet.",
        "en": "Preparation is taking longer than expected. You will receive your guide "
              "by e-mail as soon as it is complete.",
        "es": "La preparación está tardando más de lo previsto. Recibirás tu guía por "
              "correo en cuanto esté completa.",
        "it": "La preparazione richiede più tempo del previsto. Riceverai la tua guida "
              "via e-mail non appena sarà completa.",
        "de": "Die Vorbereitung dauert länger als erwartet. Sie erhalten Ihren Guide per "
              "E-Mail, sobald er vollständig ist.",
        "nl": "De voorbereiding duurt langer dan verwacht. U ontvangt uw gids per e-mail "
              "zodra hij compleet is.",
        "sq": "Përgatitja po zgjat më shumë se sa pritej. Do ta merrni udhëzuesin tuaj "
              "me e-mail sapo të jetë i plotë."},
    "preview_pending": {
        "fr": "En préparation — arrive dans une minute ou deux.",
        "en": "Being prepared — arriving in a minute or two.",
        "es": "En preparación — llega en un minuto o dos.",
        "it": "In preparazione — arriva tra un minuto o due.",
        "de": "In Vorbereitung — folgt in ein bis zwei Minuten.",
        "nl": "In voorbereiding — volgt binnen een minuut of twee.",
        "sq": "Në përgatitje — vjen për një a dy minuta."},
    "preview_done": {"fr": "Votre guide est complet.", "en": "Your guide is complete.",
                     "es": "Tu guía está completa.", "it": "La tua guida è completa.",
                     "de": "Ihr Guide ist vollständig.", "nl": "Uw gids is compleet.",
                     "sq": "Udhëzuesi juaj është i plotë."},
    "preview_reload": {
        "fr": "La préparation prend plus de temps que prévu : rechargez la page dans "
              "quelques minutes.",
        "en": "Preparation is taking longer than expected: reload the page in a few "
              "minutes.",
        "es": "La preparación tarda más de lo previsto: recarga la página en unos minutos.",
        "it": "La preparazione richiede più tempo del previsto: ricarica la pagina tra "
              "qualche minuto.",
        "de": "Die Vorbereitung dauert länger als erwartet: Laden Sie die Seite in ein "
              "paar Minuten neu.",
        "nl": "De voorbereiding duurt langer dan verwacht: laad de pagina over een paar "
              "minuten opnieuw.",
        "sq": "Përgatitja po zgjat më shumë se sa pritej: ringarkoni faqen pas pak "
              "minutash."},
    "preview_gone": {
        "fr": "Cet aperçu n'est plus disponible : la préparation de votre guide a "
              "rencontré un souci. Un e-mail vous permet de la reprendre, sans repayer.",
        "en": "This preview is no longer available: preparing your guide hit a snag. "
              "An e-mail lets you resume — no new payment.",
        "es": "Esta vista previa ya no está disponible: la preparación de tu guía tuvo "
              "un problema. Un correo te permite retomarla, sin pagar de nuevo.",
        "it": "Questa anteprima non è più disponibile: la preparazione della tua guida "
              "ha avuto un problema. Un'e-mail ti permette di riprenderla, senza pagare "
              "di nuovo.",
        "de": "Diese Vorschau ist nicht mehr verfügbar: Bei der Vorbereitung Ihres Guides "
              "ist ein Problem aufgetreten. Per E-Mail können Sie sie fortsetzen, ohne "
              "erneut zu zahlen.",
        "nl": "Dit voorbeeld is niet meer beschikbaar: bij het voorbereiden van uw gids "
              "ging iets mis. Via een e-mail kunt u verdergaan, zonder opnieuw te betalen.",
        "sq": "Kjo pamje paraprake nuk është më e disponueshme: përgatitja e udhëzuesit "
              "tuaj hasi një problem. Një email ju lejon ta rifilloni, pa paguar sërish."},
    "preview_gone_link": {"fr": "Revenir à ma commande", "en": "Back to my order",
                          "es": "Volver a mi pedido", "it": "Torna al mio ordine",
                          "de": "Zurück zu meiner Bestellung",
                          "nl": "Terug naar mijn bestelling",
                          "sq": "Kthehu te porosia ime"},
    # V2-67 : bouton « écouter » du nom local (prononciation par l'appareil).
    "listen": {"fr": "Écouter", "en": "Listen", "es": "Escuchar", "it": "Ascolta",
               "de": "Anhören", "nl": "Beluisteren", "sq": "Dëgjo"},
    # V2-96b — onglet « Arriver » du guide voyageur (premier onglet) et ses libellés.
    "tab_arrive": {"fr": "Arriver", "en": "Getting there", "es": "Cómo llegar",
                   "it": "Come arrivare", "de": "Anreise", "nl": "Aankomst",
                   "sq": "Si të arrini"},
    # Bandeau quand le point n'est PAS l'adresse (quartier choisi, précision « commune ») :
    # on guide vers le secteur, jamais « vers le logement ».
    "nav_take_me_area": {"fr": "Me guider vers le secteur", "en": "Take me to the area",
                         "es": "Llévame a la zona", "it": "Portami nella zona",
                         "de": "Zur Gegend navigieren", "nl": "Breng me naar de buurt",
                         "sq": "Më çoni në zonë"},
    "gps_area": {"fr": "Coordonnées GPS du secteur", "en": "GPS coordinates of the area",
                 "es": "Coordenadas GPS de la zona", "it": "Coordinate GPS della zona",
                 "de": "GPS-Koordinaten der Gegend", "nl": "GPS-coördinaten van de buurt",
                 "sq": "Koordinatat GPS të zonës"},
    # « Venir depuis l'aéroport » : itinéraire Google Maps en transports en commun.
    "transit_route": {"fr": "Itinéraire en transports en commun",
                      "en": "Public transport route", "es": "Ruta en transporte público",
                      "it": "Percorso con i mezzi pubblici",
                      "de": "Route mit öffentlichen Verkehrsmitteln",
                      "nl": "Route met het openbaar vervoer",
                      "sq": "Itinerar me transport publik"},
    # Un FAIT relevé dans OSM — jamais la promesse d'une liaison vers le logement.
    "airport_rail_station": {"fr": "Gare ferroviaire à l'aéroport : {name}",
                             "en": "Railway station at the airport: {name}",
                             "es": "Estación de tren en el aeropuerto: {name}",
                             "it": "Stazione ferroviaria all'aeroporto: {name}",
                             "de": "Bahnhof am Flughafen: {name}",
                             "nl": "Treinstation op de luchthaven: {name}",
                             "sq": "Stacion hekurudhor në aeroport: {name}"},
    # V2-96e : ce que OSM dit MÉTRO (`station=subway`) à l'aéroport. Un fait de source,
    # sans planificateur ferroviaire, jamais la promesse d'une liaison vers le logement.
    "airport_metro_station": {"fr": "Métro à l'aéroport : {name}",
                              "en": "Metro at the airport: {name}",
                              "es": "Metro en el aeropuerto: {name}",
                              "it": "Metropolitana all'aeroporto: {name}",
                              "de": "U-Bahn am Flughafen: {name}",
                              "nl": "Metro op de luchthaven: {name}",
                              "sq": "Metro në aeroport: {name}"},
    # V2-112 : aéroport joignable SEULEMENT par ferry (aucun autre par la route) — le
    # temps n'est pas « en voiture », il comprend une traversée.
    "drive_ferry": {"fr": "min, traversée en ferry comprise",
                    "en": "min, including a ferry crossing",
                    "es": "min, travesía en ferry incluida",
                    "it": "min, traversata in traghetto inclusa",
                    "de": "Min., inklusive Fährüberfahrt",
                    "nl": "min, inclusief overtocht per veerboot",
                    "sq": "min, përfshirë kalimin me traget"},
    "rail_planner": {"fr": "Horaires des trains ({operator})",
                     "en": "Train times ({operator})", "es": "Horarios de trenes ({operator})",
                     "it": "Orari dei treni ({operator})", "de": "Zugverbindungen ({operator})",
                     "nl": "Treintijden ({operator})", "sq": "Oraret e trenave ({operator})"},
    # V2-71 : titre de l'encart « activités du secteur » (surf, randonnée…).
    "activities_title": {"fr": "Activités du secteur", "en": "Activities in the area",
                         "es": "Actividades de la zona", "it": "Attività della zona",
                         "de": "Aktivitäten in der Umgebung", "nl": "Activiteiten in de buurt",
                         "sq": "Aktivitete në zonë"},
    # V2-71c : libellé de repli du lien de preuve des activités (sinon le domaine).
    "learn_more": {"fr": "En savoir plus", "en": "Learn more", "es": "Más información",
                   "it": "Scopri di più", "de": "Mehr erfahren", "nl": "Meer info",
                   "sq": "Mëso më shumë"},
    # V2-73f : une activité est SITUÉE (cercle d'approximation), pas pointée — la popup
    # le dit. Lu par `app.js` (data-approx-label), jamais un point mensongèrement précis.
    "approx_position": {"fr": "Position approximative", "en": "Approximate location",
                        "es": "Ubicación aproximada", "it": "Posizione approssimativa",
                        "de": "Ungefährer Standort", "nl": "Locatie bij benadering",
                        "sq": "Vendndodhje e përafërt"},
    # V2-80 : onglet Urgences d'un guide voyageur sans pharmacie/hôpital publiés (Seminyak :
    # OSM ignore apotek et klinik, le web n'a rien rendu de plaçable). Dit ce qui manque,
    # rappelle que les numéros d'urgence — rendus juste en dessous — restent valables.
    "vital_none_pharmacy": {
        "fr": "Nous n'avons pas trouvé de pharmacie cartographiée à proximité — les numéros d'urgence ci-dessous restent valables.",
        "en": "We couldn't find a mapped pharmacy nearby — the emergency numbers below remain valid.",
        "es": "No hemos encontrado ninguna farmacia cartografiada cerca — los números de emergencia de abajo siguen siendo válidos.",
        "it": "Non abbiamo trovato farmacie mappate nelle vicinanze — i numeri di emergenza qui sotto restano validi.",
        "de": "Wir haben in der Nähe keine kartierte Apotheke gefunden — die Notrufnummern unten gelten weiterhin.",
        "nl": "We hebben in de buurt geen gekarteerde apotheek gevonden — de alarmnummers hieronder blijven geldig.",
        "sq": "Nuk gjetëm asnjë farmaci të hartografuar në afërsi — numrat e urgjencës më poshtë mbeten të vlefshëm."},
    "vital_none_hospital": {
        "fr": "Nous n'avons pas trouvé d'hôpital ni de clinique cartographiés à proximité — les numéros d'urgence ci-dessous restent valables.",
        "en": "We couldn't find a mapped hospital or clinic nearby — the emergency numbers below remain valid.",
        "es": "No hemos encontrado ningún hospital ni clínica cartografiados cerca — los números de emergencia de abajo siguen siendo válidos.",
        "it": "Non abbiamo trovato ospedali o cliniche mappati nelle vicinanze — i numeri di emergenza qui sotto restano validi.",
        "de": "Wir haben in der Nähe kein kartiertes Krankenhaus und keine Klinik gefunden — die Notrufnummern unten gelten weiterhin.",
        "nl": "We hebben in de buurt geen gekarteerd ziekenhuis of kliniek gevonden — de alarmnummers hieronder blijven geldig.",
        "sq": "Nuk gjetëm asnjë spital apo klinikë të hartografuar në afërsi — numrat e urgjencës më poshtë mbeten të vlefshëm."},
    "vital_none_both": {
        "fr": "Nous n'avons trouvé ni pharmacie ni hôpital cartographiés à proximité — les numéros d'urgence ci-dessous restent valables.",
        "en": "We couldn't find a mapped pharmacy or hospital nearby — the emergency numbers below remain valid.",
        "es": "No hemos encontrado ninguna farmacia ni hospital cartografiados cerca — los números de emergencia de abajo siguen siendo válidos.",
        "it": "Non abbiamo trovato né farmacie né ospedali mappati nelle vicinanze — i numeri di emergenza qui sotto restano validi.",
        "de": "Wir haben in der Nähe weder eine kartierte Apotheke noch ein Krankenhaus gefunden — die Notrufnummern unten gelten weiterhin.",
        "nl": "We hebben in de buurt geen gekarteerde apotheek of ziekenhuis gevonden — de alarmnummers hieronder blijven geldig.",
        "sq": "Nuk gjetëm as farmaci as spital të hartografuar në afërsi — numrat e urgjencës më poshtë mbeten të vlefshëm."},
    # V2-89 : puce « vend du tabac » — dans les pays SANS rubrique tabac (CH, DE…), le
    # dépannage se lit sur le commerce lui-même, posée seulement quand c'est SÛR.
    "sells_tobacco": {"fr": "Vend du tabac", "en": "Sells tobacco", "es": "Vende tabaco",
                      "it": "Vende tabacchi", "de": "Verkauft Tabak", "nl": "Verkoopt tabak",
                      "sq": "Shet duhan"},
    # V2-73g : lien de la popup d'activité vers la fiche du POI apparié (cohérence interne).
    "see_in_guide": {"fr": "Voir dans le guide", "en": "See in the guide",
                     "es": "Ver en la guía", "it": "Vedi nella guida",
                     "de": "Im Reiseführer ansehen", "nl": "Bekijk in de gids",
                     "sq": "Shihe në udhëzues"},
    # V2-71b : accès d'un équipement sportif (repli factuel).
    "access_public": {"fr": "accès libre", "en": "open access", "es": "acceso libre",
                      "it": "accesso libero", "de": "frei zugänglich", "nl": "vrij toegankelijk",
                      "sq": "hyrje e lirë"},
    "access_private": {"fr": "accès réservé", "en": "members only", "es": "acceso reservado",
                       "it": "accesso riservato", "de": "nur für Mitglieder",
                       "nl": "alleen leden", "sq": "vetëm anëtarë"},
    "nearest_of_network": {"fr": "station la plus proche", "en": "nearest station",
                           "es": "estación más cercana", "it": "stazione più vicina",
                           "de": "nächste Station", "nl": "dichtstbijzijnde station",
                           "sq": "stacioni më i afërt"},
    # V2-56 : badge d'un pick éditorial « réputé/incontournable » du secteur.
    "reputed": {"fr": "Réputé", "en": "Popular", "es": "Popular", "it": "Rinomato",
                "de": "Beliebt", "nl": "Populair", "sq": "I njohur"},
    # V2-54 Mission C : pieds de guide voyageur (acquisition B2B + pont Holaquetal).
    "b2b_lead": {
        # V2-96e : l'hôte AJOUTE — ce guide n'est plus présenté comme inférieur
        # (« bien mieux » dévalorisait le guide que le voyageur venait d'acheter).
        "fr": "Ce guide a été généré automatiquement. Votre hôte peut vous offrir "
              "encore plus : un guide personnalisé de son logement, avec toutes les "
              "informations utiles à votre séjour (arrivée, wifi, ses adresses "
              "préférées).",
        "en": "This guide was generated automatically. Your host can offer you even "
              "more: a personalised guide to their accommodation, with all the useful "
              "information for your stay (arrival, wifi, their favourite places).",
        "es": "Esta guía se ha generado automáticamente. Tu anfitrión puede ofrecerte "
              "aún más: una guía personalizada de su alojamiento, con toda la "
              "información útil para tu estancia (llegada, wifi, sus lugares "
              "favoritos).",
        "de": "Dieser Reiseführer wurde automatisch erstellt. Ihr Gastgeber kann Ihnen "
              "noch mehr bieten: einen persönlichen Führer zu seiner Unterkunft, mit "
              "allen nützlichen Informationen für Ihren Aufenthalt (Anreise, WLAN, "
              "seine Lieblingsadressen).",
        "nl": "Deze gids is automatisch gegenereerd. Je gastheer kan je nog meer "
              "bieden: een persoonlijke gids voor zijn accommodatie, met alle nuttige "
              "informatie voor je verblijf (aankomst, wifi, zijn favoriete adressen).",
        "it": "Questa guida è stata generata automaticamente. Il tuo host può offrirti "
              "ancora di più: una guida personalizzata del suo alloggio, con tutte le "
              "informazioni utili per il tuo soggiorno (arrivo, wifi, i suoi indirizzi "
              "preferiti).",
        "sq": "Ky udhëzues u krijua automatikisht. Mikpritësi juaj mund t'ju ofrojë "
              "edhe më shumë: një udhëzues të personalizuar të akomodimit të tij, me "
              "të gjitha informacionet e dobishme për qëndrimin tuaj (mbërritja, wifi, "
              "adresat e tij të preferuara)."},
    "b2b_link": {
        "fr": "Découvrir l'offre pour les hôtes", "en": "See the offer for hosts",
        "es": "Ver la oferta para anfitriones", "de": "Angebot für Gastgeber ansehen",
        "nl": "Bekijk het aanbod voor gastheren", "it": "Scopri l'offerta per gli host",
        "sq": "Shihni ofertën për mikpritësit"},
    "bridge_lead": {
        "fr": "Vous cherchez un logement dans ce secteur ?",
        "en": "Looking for a place to stay in this area?",
        "es": "¿Buscas alojamiento en esta zona?",
        "de": "Suchen Sie eine Unterkunft in dieser Gegend?",
        "nl": "Op zoek naar een verblijf in deze omgeving?",
        "it": "Cerchi un alloggio in questa zona?",
        "sq": "Po kërkoni një vend për të qëndruar në këtë zonë?"},
    "bridge_link": {
        "fr": "Voir les logements", "en": "Browse accommodation",
        "es": "Ver alojamientos", "de": "Unterkünfte ansehen",
        "nl": "Accommodaties bekijken", "it": "Vedi gli alloggi",
        "sq": "Shiko akomodimet"},
    # V2-64 : porte de sortie du pied du guide voyageur — refaire un guide pour un
    # autre lieu de séjour (retour au tunnel public /#/voyageur).
    "another_lead": {
        "fr": "Un autre séjour en vue ?",
        "en": "Another trip coming up?",
        "es": "¿Otro viaje a la vista?",
        "de": "Steht eine weitere Reise an?",
        "nl": "Nog een reis op komst?",
        "it": "Un altro viaggio in vista?",
        "sq": "Një udhëtim tjetër në horizont?"},
    "another_link": {
        "fr": "Créer un autre guide", "en": "Create another guide",
        "es": "Crear otra guía", "de": "Einen weiteren Reiseführer erstellen",
        "nl": "Nog een gids maken", "it": "Crea un'altra guida",
        "sq": "Krijo një udhëzues tjetër"},
    # V2-67 pièce 5 : 2e porte de sortie du pied du guide voyageur (annoncée V2-64).
    "host_link": {
        "fr": "Je suis hôte — créer mon espace", "en": "I'm a host — create my space",
        "es": "Soy anfitrión — crear mi espacio", "de": "Ich bin Gastgeber — Bereich anlegen",
        "nl": "Ik ben gastheer — mijn ruimte aanmaken", "it": "Sono un host — crea il mio spazio",
        "sq": "Jam mikpritës — krijo hapësirën time"},
    # V2-54 Mission C : installation PWA (bouton natif + repli iOS) sur le guide guest.
    "install_cta": {
        "fr": "Installer l'application", "en": "Install the app",
        "es": "Instalar la aplicación", "de": "App installieren",
        "nl": "App installeren", "it": "Installa l'app", "sq": "Instalo aplikacionin"},
    "install_ios": {
        "fr": "Pour l'installer : appuyez sur Partager, puis « Sur l'écran d'accueil ».",
        "en": "To install: tap Share, then “Add to Home Screen”.",
        "es": "Para instalar: pulsa Compartir y luego “Añadir a pantalla de inicio”.",
        "de": "Zum Installieren: auf Teilen tippen, dann „Zum Home-Bildschirm“.",
        "nl": "Installeren: tik op Delen en dan “Zet op beginscherm”.",
        "it": "Per installare: tocca Condividi, poi “Aggiungi a Home”.",
        "sq": "Për ta instaluar: prek Ndaj, pastaj “Shto në ekranin bazë”."},
    # V2-62 : métadonnées de partage d'un GUIDE VOYAGEUR (guest). Le wording
    # propriétaire (« Guide du logement », « arrivée, wifi… ») ment sur un guide qui
    # n'a ni arrivée ni wifi. Suffixe de titre + description VÉRIDIQUES, 7 langues,
    # suivant `lang` comme og:locale (acquis V2-51b). `{place}` = « <lieu>, <pays> ».
    "share_title_suffix_guest": {
        "fr": "Guide de séjour", "en": "Stay guide", "es": "Guía de estancia",
        "it": "Guida di soggiorno", "de": "Reiseführer",
        "nl": "Verblijfsgids", "sq": "Udhëzues qëndrimi"},
    "share_desc_guest": {
        "fr": "Le guide des environs : restaurants, plages, commerces, urgences — "
              "{place}. Hors-ligne, 7 langues.",
        "en": "The guide to the area: restaurants, beaches, shops, emergencies — "
              "{place}. Offline, 7 languages.",
        "es": "La guía de los alrededores: restaurantes, playas, comercios, urgencias — "
              "{place}. Sin conexión, 7 idiomas.",
        "it": "La guida della zona: ristoranti, spiagge, negozi, emergenze — "
              "{place}. Offline, 7 lingue.",
        "de": "Der Guide für die Umgebung: Restaurants, Strände, Geschäfte, Notfälle — "
              "{place}. Offline, 7 Sprachen.",
        "nl": "De gids voor de omgeving: restaurants, stranden, winkels, noodgevallen — "
              "{place}. Offline, 7 talen.",
        "sq": "Udhëzuesi i zonës: restorante, plazhe, dyqane, urgjenca — "
              "{place}. Jashtë linje, 7 gjuhë."},
}


def _t7(lang: str, key: str) -> str:
    """Libellé d'un dictionnaire AUTO-SUFFISANT 7 langues (V2-51b). L'overlay de
    relecture (`ui_translations`) garde la priorité (correction), puis le code 7 langues,
    puis le français — JAMAIS de fuite vers le français pour une langue offerte."""
    return (_i18n_mod.overlaid(_i18n_mod.ui_key(key))
            or _UI7[key].get(lang) or _UI7[key]["fr"])


def _speak_lang(country_code: str | None) -> str | None:
    """Étiquette BCP47 (« ja-JP », « el-GR », « ru-RU »…) pour faire PRONONCER le nom
    local par l'appareil (V2-67, speechSynthesis). None pour un pays à écriture latine
    (ou inconnu) → aucun bouton « écouter ». Réutilise la table pays→langue de la moisson
    (V2-66) — une seule source de vérité."""
    from enrich.overpass import country_language      # import différé (pas de cycle)
    cc = (country_code or "").strip().upper()
    lang = country_language(cc)
    return f"{lang}-{cc}" if lang else None


def og_eyebrow(lang: str | None) -> str:
    """Sur-titre localisé de la vignette de partage (V2-62b), en CAPITALES — mêmes
    7 langues que le reste du guide (repli FR pour une langue inconnue). Appelé par
    les endpoints `…/og-image.png?lang=` : la vignette suit la langue du lien."""
    return _t7(lang or "fr", "og_eyebrow").upper()

# ── Couleurs de chapitre (alignées sur frontend/js/constants.js) ─────────────
_CHAPTER_COLORS: dict[str, str] = {
    "A": "#546E7A", "B": "#0E5A73", "C": "#2E7D32", "D": "#C62828",
    "E": "#6A1B9A", "F": "#EF6C00", "G": "#0277BD", "H": "#00695C", "I": "#6D4C41",
}
_CHAPTER_ORDER = ["A", "B", "C", "D", "E", "F", "G", "H", "I"]

# Activités du secteur (V2-73) : PROMUES en vrai chapitre de l'onglet « Autour » — le
# contenu qui différencie le produit. Famille synthétique `ACT` (hors seed, hors POI),
# sa propre couleur, placée EN TÊTE de l'ordre des familles du sommaire, et pseudo-
# catégorie `activities` sur la carte (marqueur distinct). Le libellé vient de
# `_UI7["activities_title"]` (7 langues déjà là, hors inventaire i18n voyageur).
_ACT_CHAPTER = "ACT"
_ACT_CATEGORY = "activities"
_CHAPTER_COLORS[_ACT_CHAPTER] = "#AD1457"   # magenta profond, distinct de toutes les familles
# Ordre des familles du sommaire : activités d'abord (différenciateur), puis le seed.
_FAMILY_ORDER = [_ACT_CHAPTER, *_CHAPTER_ORDER]

# Trois espaces à onglets (V2-09) : les retours testeurs unanimes (« trop
# d'informations ») imposent de casser le rouleau unique. On répartit le contenu
# SANS rien retirer :
#   · home      « Le logement »   : arrivée, maison, vie pratique, infos (+ wifi/secrets)
#   · emergency « Urgences »      : barre SOS en grand, santé (chap. D), numéros utiles
#   · around    « Autour de vous » : carte + tous les autres lieux (E/F/G/H + commerces C)
# Un chapitre voit ses SECTIONS et ses POI potentiellement dans des espaces
# différents (seul le chapitre C : sections → home, commerces → around).
# Listes de lieux repliées (V2-09) : nombre de cartes visibles par catégorie
# avant le bouton « Voir les N autres ».
_POI_VISIBLE = 4

_TAB_ORDER = ["home", "emergency", "around"]
# Ancres d'URL FIXES (non localisées) : liens profonds + retour arrière stables.
# « arrive » (V2-96b) : premier onglet du guide VOYAGEUR (comment rejoindre le point).
_TAB_HASH = {"home": "logement", "emergency": "urgences", "around": "autour",
             "arrive": "arriver"}
_SECTION_TAB = {"A": "home", "B": "home", "C": "home", "D": "emergency",
                "E": "around", "F": "around", "G": "around", "H": "around",
                "I": "home"}
_POI_TAB = {"A": "home", "B": "home", "C": "around", "D": "emergency",
            "E": "around", "F": "around", "G": "around", "H": "around",
            "I": "home"}

# Dérogations PAR SECTION (retour terrain 18/07) : les sections « coquilles »
# commerçantes du chapitre C (leur contenu réel = des lieux) suivent leurs POI
# dans « Autour de vous » — sans quoi elles restent orphelines et vides dans
# « Le logement ». Seule C_trash (poubelles & tri) est un vrai contenu maison.
_SECTION_TAB_OVERRIDES = {
    "C_supermarkets": "around", "C_markets": "around", "C_shops": "around",
    "C_malls": "around", "C_laundry": "around",
}

# Titres de chapitre CONTEXTUALISÉS par onglet (retour terrain 19/07) : le
# chapitre C étant écartelé entre deux onglets, son nom générique « Vie
# pratique » apparaîtrait DEUX fois pour des contenus différents. Côté
# logement il ne coiffe que le tri des déchets ; côté « Autour de vous », des
# commerces. Clé : (chapitre, onglet) → libellés par langue.
_CHAPTER_TAB_NAMES: dict[tuple[str, str], dict[str, str]] = {
    ("C", "home"): {"fr": "Vie pratique — déchets & tri",
                    "en": "Everyday life — waste & recycling",
                    "es": "Vida práctica — basura y reciclaje"},
    ("C", "around"): {"fr": "Commerces & services",
                      "en": "Shops & services",
                      "es": "Comercios y servicios"},
}

# Catégories « point de départ du trajet » : rendues comme blocs d'itinéraire
# « en un tap » dans la section qui les déclare (A_arrival), et non en cartes
# POI ordinaires (M-14). La gare routière (bus_station, M-21) rejoint les
# aéroports/gares — hub d'arrivée fréquent là où il n'y a pas de gare ferroviaire.
# V2-96b — ORDRE d'affichage des trajets, règle EXPLICITE écrite une fois : aéroports,
# puis gares, puis gares routières (avant : effet du tri alphabétique SQL sur le code
# de catégorie, qui mettait les gares routières AVANT les gares). Vaut pour la section
# d'arrivée du guide de logement ET l'onglet « Arriver » du guide voyageur.
_TRANSPORT_ORDER = ("airport", "train_station", "bus_station")
_TRANSPORT_CATEGORIES = frozenset(_TRANSPORT_ORDER)


def order_transport(pois: list[dict]) -> list[dict]:
    """Trajets dans l'ordre `_TRANSPORT_ORDER` (tri STABLE : à catégorie égale, l'ordre
    reçu est gardé), puis les aéroports par motif (`airports.order_airports`, V2-96d :
    principal, second…). PURE."""
    ranked = sorted(pois, key=lambda p: (_TRANSPORT_ORDER.index(p["category_code"])
                                         if p.get("category_code") in _TRANSPORT_ORDER
                                         else len(_TRANSPORT_ORDER)))
    return _airports.order_airports(ranked)

# Carte des urgences : « le proche d'abord » (V2-63). Dans l'urgence on cherche le
# lieu voisin, pas la province — une carte de 33 pastilles cadrée jusqu'à 45 km est
# illisible. On garde les N plus proches par catégorie de santé/sécurité (tri par
# distance) pour les PASTILLES de la carte ; les listes SSR gardent tout (repli V2-09).
# Le CADRAGE initial se concentre en plus sur le rayon utile, côté client (`fitEmergency`).
# Source unique, configurable ici (hôpital plafonné bas mais rayon large : le plus
# proche + les urgences 24 h).
_EMERGENCY_MAP_CAPS = {
    "hospital": 3, "doctor": 4, "pharmacy": 5, "veterinary": 3, "police": 3,
}
_EMERGENCY_MAP_CAP_DEFAULT = 4

# Noms de chapitre localisés (M-09). Le français reste la source/repli.
_CHAPTER_NAMES: dict[str, dict[str, str]] = {
    "fr": {"A": "Arrivée & départ", "B": "Le logement", "C": "Vie pratique",
           "D": "Urgences & santé", "E": "Services à la demande",
           "F": "Restaurants & sorties", "G": "Activités & tourisme",
           "H": "Transports", "I": "Informations"},
    "en": {"A": "Arrival & departure", "B": "The home", "C": "Everyday life",
           "D": "Emergencies & health", "E": "On-demand services",
           "F": "Dining & going out", "G": "Activities & sightseeing",
           "H": "Getting around", "I": "Information"},
    "es": {"A": "Llegada y salida", "B": "El alojamiento", "C": "Vida práctica",
           "D": "Urgencias y salud", "E": "Servicios a demanda",
           "F": "Restaurantes y salidas", "G": "Actividades y turismo",
           "H": "Transporte", "I": "Información"},
}

# Libellés lisibles de quelques valeurs techniques de select (cf. constants.js),
# localisés (M-09).
_OPTION_LABELS: dict[str, dict[str, str]] = {
    "private": {"fr": "Place privée", "en": "Private space", "es": "Plaza privada"},
    "street": {"fr": "Stationnement dans la rue", "en": "Street parking",
               "es": "Aparcamiento en la calle"},
    "public": {"fr": "Parking public", "en": "Public car park",
               "es": "Aparcamiento público"},
}

# Dictionnaire statique des libellés fixes de l'interface du guide (M-09, §9).
# Toute clé absente d'une langue retombe sur le français.
_UI: dict[str, dict[str, str]] = {
    "fr": {
        "eyebrow": "Votre guide de séjour", "all": "Tout",
        "walk": "min à pied", "drive": "min en voiture",
        "call": "Appeler", "email": "Email", "route": "Itinéraire",
        "website": "Site web", "yes": "Oui", "no": "Non",
        "hours_indicative": "Horaires indicatifs", "hours_closed": "fermé",
        "license": "Licence touristique", "pdf": "Document PDF",
        "photo": "Photo", "enlarge": "Agrandir la photo",
        "good_to_know": "Bon à savoir sur place", "waste": "Poubelles & tri",
        "noise": "Tranquillité du voisinage", "numbers": "Tous les numéros utiles",
        "filter": "Filtrer par thème", "lang": "Langue",
        "cuisine_filter": "Filtrer par cuisine",
        "services_grid": "Services autour de vous",
        "back_services": "↑ Retour aux services", "back_top": "↑ Haut de page",
        "search_placeholder": "Rechercher dans le guide",
        "search_none": "Aucun résultat exact — suggestions :",
        "search_clear": "Effacer",
        "tabs": "Espaces du guide", "tab_home": "Le logement",
        "tab_emergency": "Urgences", "tab_around": "Autour de vous",
        "show_more": "Voir les {n} autres", "show_less": "Réduire",
        "nav_to_home": "Itinéraire vers le logement", "open_in": "Ouvrir dans",
        "nav_take_me": "Me guider vers le logement", "view_route": "Voir l'itinéraire",
        "go_there": "Y aller", "maps_apple": "Plans",
        "address": "Adresse", "gps": "Coordonnées GPS",
        "copy": "Copier", "copied": "Copié ✓",
        "title_suffix": "Guide du logement", "home": "Votre logement",
        "share_desc": "Tout pour votre séjour : arrivée, wifi, urgences, commerces, "
                      "restaurants et carte du quartier.",
        "footer": "Guide propulsé par Holaguia — données OpenStreetMap. Bon séjour !",
        "watermark": "Créé avec Holaguia",
        "request_service": "Demander ce service", "request_note": "Votre message (facultatif)",
        "request_send": "Envoyer la demande", "request_cancel": "Annuler",
        "request_sent": "Demande envoyée ✓",
        "request_intro": "Votre demande sera transmise à votre hôte, qui vous répondra.",
        "request_error": "Envoi impossible. Réessayez dans un instant.",
        "stay_hello": "Bonjour {name},", "stay_hello_generic": "Bienvenue !",
        "stay_dates": "Votre séjour du {start} au {end}",
        "showcase_banner": "Aperçu du guide",
        "example_tag": "exemple", "wifi_title": "Connexion Wifi",
        "wifi_network": "Réseau", "wifi_password": "Mot de passe",
        "wifi_scan": "Scannez pour vous connecter automatiquement au Wifi.",
        "keybox_title": "Boîte à clés", "keybox_code": "Code",
        "send_subject": "Votre guide — {property}",
        "send_hello": "Bonjour {name},", "send_hello_generic": "Bonjour,",
        "send_intro": "Voici le lien de votre guide :",
        "send_signoff": "Au plaisir de vous accueillir !",
    },
    "en": {
        "eyebrow": "Your stay guide", "all": "All",
        "walk": "min walk", "drive": "min by car",
        "call": "Call", "email": "Email", "route": "Directions",
        "website": "Website", "yes": "Yes", "no": "No",
        "hours_indicative": "Indicative hours", "hours_closed": "closed",
        "license": "Tourist licence", "pdf": "PDF document",
        "photo": "Photo", "enlarge": "Enlarge photo",
        "good_to_know": "Good to know", "waste": "Waste & recycling",
        "noise": "Neighbourhood quiet", "numbers": "All useful numbers",
        "filter": "Filter by theme", "lang": "Language",
        "cuisine_filter": "Filter by cuisine",
        "services_grid": "Services around you",
        "back_services": "↑ Back to services", "back_top": "↑ Back to top",
        "search_placeholder": "Search the guide",
        "search_none": "No exact match — suggestions:",
        "search_clear": "Clear",
        "tabs": "Guide sections", "tab_home": "The home",
        "tab_emergency": "Emergencies", "tab_around": "Around you",
        "show_more": "Show {n} more", "show_less": "Show less",
        "nav_to_home": "Directions to the property", "open_in": "Open in",
        "nav_take_me": "Take me to the property", "view_route": "View route",
        "go_there": "Get directions", "maps_apple": "Apple Maps",
        "address": "Address", "gps": "GPS coordinates",
        "copy": "Copy", "copied": "Copied ✓",
        "title_suffix": "Property guide", "home": "Your accommodation",
        "share_desc": "Everything for your stay: check-in, wifi, emergencies, shops, "
                      "restaurants and a map of the area.",
        "footer": "Guide powered by Holaguia — OpenStreetMap data. Enjoy your stay!",
        "watermark": "Created with Holaguia",
        "request_service": "Request this service", "request_note": "Your message (optional)",
        "request_send": "Send request", "request_cancel": "Cancel",
        "request_sent": "Request sent ✓",
        "request_intro": "Your request will be sent to your host, who will get back to you.",
        "request_error": "Could not send. Please try again shortly.",
        "stay_hello": "Hello {name},", "stay_hello_generic": "Welcome!",
        "stay_dates": "Your stay from {start} to {end}",
        "showcase_banner": "Guide preview",
        "example_tag": "example", "wifi_title": "Wifi connection",
        "wifi_network": "Network", "wifi_password": "Password",
        "wifi_scan": "Scan to connect to the Wifi automatically.",
        "keybox_title": "Key box", "keybox_code": "Code",
        "send_subject": "Your guide — {property}",
        "send_hello": "Hello {name},", "send_hello_generic": "Hello,",
        "send_intro": "Here is the link to your guide:",
        "send_signoff": "Looking forward to welcoming you!",
    },
    "es": {
        "eyebrow": "Tu guía de estancia", "all": "Todo",
        "walk": "min a pie", "drive": "min en coche",
        "call": "Llamar", "email": "Correo", "route": "Cómo llegar",
        "website": "Sitio web", "yes": "Sí", "no": "No",
        "hours_indicative": "Horario orientativo", "hours_closed": "cerrado",
        "license": "Licencia turística", "pdf": "Documento PDF",
        "photo": "Foto", "enlarge": "Ampliar la foto",
        "good_to_know": "Bueno saber en el lugar", "waste": "Basura y reciclaje",
        "noise": "Tranquilidad del vecindario", "numbers": "Todos los números útiles",
        "filter": "Filtrar por tema", "lang": "Idioma",
        "cuisine_filter": "Filtrar por cocina",
        "services_grid": "Servicios a tu alrededor",
        "back_services": "↑ Volver a los servicios", "back_top": "↑ Volver arriba",
        "search_placeholder": "Buscar en la guía",
        "search_none": "Sin coincidencias exactas — sugerencias:",
        "search_clear": "Borrar",
        "tabs": "Espacios de la guía", "tab_home": "El alojamiento",
        "tab_emergency": "Emergencias", "tab_around": "A tu alrededor",
        "show_more": "Ver {n} más", "show_less": "Reducir",
        "nav_to_home": "Cómo llegar al alojamiento", "open_in": "Abrir en",
        "nav_take_me": "Llévame al alojamiento", "view_route": "Ver ruta",
        "go_there": "Cómo llegar", "maps_apple": "Mapas",
        "address": "Dirección", "gps": "Coordenadas GPS",
        "copy": "Copiar", "copied": "Copiado ✓",
        "title_suffix": "Guía del alojamiento", "home": "Tu alojamiento",
        "share_desc": "Todo para tu estancia: llegada, wifi, urgencias, comercios, "
                      "restaurantes y mapa del barrio.",
        "footer": "Guía con tecnología de Holaguia — datos de OpenStreetMap. ¡Feliz estancia!",
        "watermark": "Creado con Holaguia",
        "request_service": "Solicitar este servicio", "request_note": "Tu mensaje (opcional)",
        "request_send": "Enviar solicitud", "request_cancel": "Cancelar",
        "request_sent": "Solicitud enviada ✓",
        "request_intro": "Tu solicitud se enviará a tu anfitrión, que te responderá.",
        "request_error": "No se pudo enviar. Inténtalo de nuevo en un momento.",
        "stay_hello": "Hola {name},", "stay_hello_generic": "¡Bienvenido/a!",
        "stay_dates": "Tu estancia del {start} al {end}",
        "showcase_banner": "Vista previa de la guía",
        "example_tag": "ejemplo", "wifi_title": "Conexión Wifi",
        "wifi_network": "Red", "wifi_password": "Contraseña",
        "wifi_scan": "Escanea para conectarte automáticamente al Wifi.",
        "keybox_title": "Caja de llaves", "keybox_code": "Código",
        "send_subject": "Tu guía — {property}",
        "send_hello": "Hola {name}:", "send_hello_generic": "Hola:",
        "send_intro": "Aquí tienes el enlace de tu guía:",
        "send_signoff": "¡Te esperamos!",
    },
}

# Noms lisibles des langues (natifs) pour le sélecteur.
_LANG_LABELS = {"fr": "Français", "en": "English", "es": "Español",
                "de": "Deutsch", "nl": "Nederlands"}

# Libellés localisés des types de cuisine courants (M-16). Clés = valeurs OSM
# normalisées (`overpass._norm_cuisine`). Toute valeur absente retombe sur la
# valeur brute (embellie). N'a pas vocation à être exhaustif : on couvre les
# cuisines les plus fréquentes en zone touristique.
_CUISINE_LABELS: dict[str, dict[str, str]] = {
    "italian": {"fr": "Italien", "en": "Italian", "es": "Italiano"},
    "pizza": {"fr": "Pizza", "en": "Pizza", "es": "Pizza"},
    "spanish": {"fr": "Espagnol", "en": "Spanish", "es": "Español"},
    "tapas": {"fr": "Tapas", "en": "Tapas", "es": "Tapas"},
    "seafood": {"fr": "Fruits de mer", "en": "Seafood", "es": "Marisco"},
    "fish": {"fr": "Poisson", "en": "Fish", "es": "Pescado"},
    "mediterranean": {"fr": "Méditerranéen", "en": "Mediterranean", "es": "Mediterráneo"},
    "french": {"fr": "Français", "en": "French", "es": "Francés"},
    "asian": {"fr": "Asiatique", "en": "Asian", "es": "Asiático"},
    "chinese": {"fr": "Chinois", "en": "Chinese", "es": "Chino"},
    "japanese": {"fr": "Japonais", "en": "Japanese", "es": "Japonés"},
    "sushi": {"fr": "Sushi", "en": "Sushi", "es": "Sushi"},
    "thai": {"fr": "Thaïlandais", "en": "Thai", "es": "Tailandés"},
    "indian": {"fr": "Indien", "en": "Indian", "es": "Indio"},
    "mexican": {"fr": "Mexicain", "en": "Mexican", "es": "Mexicano"},
    "american": {"fr": "Américain", "en": "American", "es": "Americano"},
    "burger": {"fr": "Burger", "en": "Burger", "es": "Hamburguesa"},
    "kebab": {"fr": "Kebab", "en": "Kebab", "es": "Kebab"},
    "greek": {"fr": "Grec", "en": "Greek", "es": "Griego"},
    "vegetarian": {"fr": "Végétarien", "en": "Vegetarian", "es": "Vegetariano"},
    "vegan": {"fr": "Végan", "en": "Vegan", "es": "Vegano"},
    "steak_house": {"fr": "Grillades", "en": "Steakhouse", "es": "Carnes"},
    "barbecue": {"fr": "Grillades", "en": "Barbecue", "es": "Barbacoa"},
    "chicken": {"fr": "Poulet", "en": "Chicken", "es": "Pollo"},
    "ice_cream": {"fr": "Glaces", "en": "Ice cream", "es": "Helados"},
    "coffee_shop": {"fr": "Café", "en": "Coffee shop", "es": "Cafetería"},
    "cafe": {"fr": "Café", "en": "Café", "es": "Cafetería"},
    "sandwich": {"fr": "Sandwichs", "en": "Sandwich", "es": "Bocadillos"},
    "breakfast": {"fr": "Petit-déjeuner", "en": "Breakfast", "es": "Desayuno"},
    "international": {"fr": "International", "en": "International", "es": "Internacional"},
    "regional": {"fr": "Régional", "en": "Regional", "es": "Regional"},
}

# Sous-types sport/loisir (V2-71) : puce comme les cuisines, libellés EN DUR 7 langues
# (fr, en, es, it, de, nl, sq). Valeur inconnue → repli embelli (underscores → espaces).
_SUBTYPE_LABELS: dict[str, dict[str, str]] = {
    # V2-77 : la chicha. Pas une catégorie (trop de niche pour le sommaire) mais une
    # caractéristique du LIEU — donc une puce, sur le bar/café. Chaque langue avec son
    # mot courant : « chicha » en fr/es, « shisha » ailleurs, « nargjile » en albanais.
    "shisha": {"fr": "Chicha", "en": "Shisha", "es": "Chicha / Cachimba", "it": "Narghilè",
               "de": "Shisha", "nl": "Shisha", "sq": "Nargjile"},
    # V2-77b : les deux visages du tabac. L'estanco est le réseau LICENCIÉ (timbres,
    # tickets, recharges) — chaque langue le nomme avec SON mot ; la cave à cigares est
    # autre chose, et le dire évite la déception de celui qui cherchait un timbre.
    "estanco": {"fr": "Estanco (timbres, tickets)", "en": "Licensed tobacconist",
                "es": "Estanco", "it": "Tabaccheria", "de": "Tabakfachgeschäft",
                "nl": "Tabakszaak (postzegels)", "sq": "Duhanshitës i licencuar"},
    "cigar": {"fr": "Cave à cigares", "en": "Cigar shop", "es": "Casa de puros",
              "it": "Sigareria", "de": "Zigarrenladen", "nl": "Sigarenwinkel",
              "sq": "Dyqan purosh"},
    # V2-89 : boutique spécialisée de cigarette électronique (rangée après cigares/chicha).
    "vape": {"fr": "Cigarette électronique", "en": "E-cigarettes", "es": "Cigarrillo electrónico",
             "it": "Sigaretta elettronica", "de": "E-Zigaretten", "nl": "E-sigaretten",
             "sq": "Cigare elektronike"},
    "soccer": {"fr": "Football", "en": "Football", "es": "Fútbol", "it": "Calcio",
               "de": "Fußball", "nl": "Voetbal", "sq": "Futboll"},
    "tennis": {"fr": "Tennis", "en": "Tennis", "es": "Tenis", "it": "Tennis",
               "de": "Tennis", "nl": "Tennis", "sq": "Tenis"},
    "padel": {"fr": "Padel", "en": "Padel", "es": "Pádel", "it": "Padel",
              "de": "Padel", "nl": "Padel", "sq": "Padel"},
    "basketball": {"fr": "Basket", "en": "Basketball", "es": "Baloncesto", "it": "Basket",
                   "de": "Basketball", "nl": "Basketbal", "sq": "Basketboll"},
    "volleyball": {"fr": "Volley", "en": "Volleyball", "es": "Voleibol", "it": "Pallavolo",
                   "de": "Volleyball", "nl": "Volleybal", "sq": "Volejboll"},
    "swimming": {"fr": "Natation", "en": "Swimming", "es": "Natación", "it": "Nuoto",
                 "de": "Schwimmen", "nl": "Zwemmen", "sq": "Not"},
    "swimming_pool": {"fr": "Piscine", "en": "Swimming pool", "es": "Piscina",
                      "it": "Piscina", "de": "Schwimmbad", "nl": "Zwembad", "sq": "Pishinë"},
    "fitness": {"fr": "Fitness", "en": "Fitness", "es": "Fitness", "it": "Fitness",
                "de": "Fitness", "nl": "Fitness", "sq": "Fitnes"},
    "fitness_centre": {"fr": "Salle de sport", "en": "Gym", "es": "Gimnasio",
                       "it": "Palestra", "de": "Fitnessstudio", "nl": "Sportschool",
                       "sq": "Palestër"},
    "fitness_station": {"fr": "Agrès de plein air", "en": "Outdoor gym",
                        "es": "Gimnasio al aire libre", "it": "Palestra all'aperto",
                        "de": "Outdoor-Fitness", "nl": "Buitengym", "sq": "Palestër jashtë"},
    "climbing": {"fr": "Escalade", "en": "Climbing", "es": "Escalada", "it": "Arrampicata",
                 "de": "Klettern", "nl": "Klimmen", "sq": "Ngjitje"},
    "golf": {"fr": "Golf", "en": "Golf", "es": "Golf", "it": "Golf", "de": "Golf",
             "nl": "Golf", "sq": "Golf"},
    "golf_course": {"fr": "Golf", "en": "Golf course", "es": "Campo de golf",
                    "it": "Campo da golf", "de": "Golfplatz", "nl": "Golfbaan",
                    "sq": "Fushë golfi"},
    "horse_riding": {"fr": "Équitation", "en": "Horse riding", "es": "Equitación",
                     "it": "Equitazione", "de": "Reiten", "nl": "Paardrijden",
                     "sq": "Kalërim"},
    "equestrian": {"fr": "Équitation", "en": "Horse riding", "es": "Equitación",
                   "it": "Equitazione", "de": "Reiten", "nl": "Paardrijden",
                   "sq": "Kalërim"},
    "cycling": {"fr": "Vélo", "en": "Cycling", "es": "Ciclismo", "it": "Ciclismo",
                "de": "Radfahren", "nl": "Wielrennen", "sq": "Çiklizëm"},
    "athletics": {"fr": "Athlétisme", "en": "Athletics", "es": "Atletismo",
                  "it": "Atletica", "de": "Leichtathletik", "nl": "Atletiek",
                  "sq": "Atletikë"},
    "multi": {"fr": "Multisport", "en": "Multi-sport", "es": "Multideporte",
              "it": "Multisport", "de": "Mehrsport", "nl": "Multisport", "sq": "Shumësport"},
    "pitch": {"fr": "Terrain de sport", "en": "Sports pitch", "es": "Cancha deportiva",
              "it": "Campo sportivo", "de": "Sportplatz", "nl": "Sportveld",
              "sq": "Fushë sportive"},
    "sports_centre": {"fr": "Complexe sportif", "en": "Sports centre",
                      "es": "Centro deportivo", "it": "Centro sportivo",
                      "de": "Sportzentrum", "nl": "Sportcentrum", "sq": "Qendër sportive"},
    "stadium": {"fr": "Stade", "en": "Stadium", "es": "Estadio", "it": "Stadio",
                "de": "Stadion", "nl": "Stadion", "sq": "Stadium"},
    "track": {"fr": "Piste d'athlétisme", "en": "Running track", "es": "Pista de atletismo",
              "it": "Pista di atletica", "de": "Laufbahn", "nl": "Atletiekbaan",
              "sq": "Pistë vrapimi"},
    "water_park": {"fr": "Parc aquatique", "en": "Water park", "es": "Parque acuático",
                   "it": "Parco acquatico", "de": "Wasserpark", "nl": "Waterpark",
                   "sq": "Park ujor"},
    "playground": {"fr": "Aire de jeux", "en": "Playground", "es": "Parque infantil",
                   "it": "Parco giochi", "de": "Spielplatz", "nl": "Speeltuin",
                   "sq": "Shesh lojërash"},
    "ice_rink": {"fr": "Patinoire", "en": "Ice rink", "es": "Pista de hielo",
                 "it": "Pista di ghiaccio", "de": "Eisbahn", "nl": "IJsbaan",
                 "sq": "Pistë akulli"},
    "marina": {"fr": "Port de plaisance", "en": "Marina", "es": "Puerto deportivo",
               "it": "Porto turistico", "de": "Yachthafen", "nl": "Jachthaven",
               "sq": "Marinë"},
    "beach_resort": {"fr": "Complexe balnéaire", "en": "Beach resort",
                     "es": "Complejo de playa", "it": "Stabilimento balneare",
                     "de": "Strandbad", "nl": "Strandresort", "sq": "Resort plazhi"},
    "skateboard": {"fr": "Skate", "en": "Skateboarding", "es": "Skate", "it": "Skateboard",
                   "de": "Skaten", "nl": "Skaten", "sq": "Skateboard"},
    "boules": {"fr": "Pétanque", "en": "Pétanque", "es": "Petanca", "it": "Bocce",
               "de": "Boule", "nl": "Jeu de boules", "sq": "Petankë"},
    "bowling": {"fr": "Bowling", "en": "Bowling", "es": "Bolos", "it": "Bowling",
                "de": "Bowling", "nl": "Bowlen", "sq": "Bouling"},
}

# Repli factuel des équipements (V2-71b) : NATURE du lieu en une phrase, quand le modèle
# n'a rien à dire. Différent de la puce (discipline) : ici le TYPE de lieu. 7 langues EN
# DUR. Une clé absente retombe sur le libellé de puce (`_subtype_label`).
_SUBTYPE_NATURE: dict[str, dict[str, str]] = {
    "sports_centre": {"fr": "Complexe sportif", "en": "Sports complex",
                      "es": "Complejo deportivo", "it": "Complesso sportivo",
                      "de": "Sportkomplex", "nl": "Sportcomplex", "sq": "Kompleks sportiv"},
    "pitch": {"fr": "Terrain de sport de plein air", "en": "Outdoor sports pitch",
              "es": "Cancha deportiva al aire libre", "it": "Campo sportivo all'aperto",
              "de": "Sportplatz im Freien", "nl": "Buitensportveld",
              "sq": "Fushë sportive e hapur"},
    "stadium": {"fr": "Stade", "en": "Stadium", "es": "Estadio", "it": "Stadio",
                "de": "Stadion", "nl": "Stadion", "sq": "Stadium"},
    "skateboard": {"fr": "Aire de skate", "en": "Skate park", "es": "Skatepark",
                   "it": "Area skate", "de": "Skatepark", "nl": "Skatepark",
                   "sq": "Skatepark"},
    "swimming_pool": {"fr": "Piscine", "en": "Swimming pool", "es": "Piscina",
                      "it": "Piscina", "de": "Schwimmbad", "nl": "Zwembad",
                      "sq": "Pishinë"},
    "playground": {"fr": "Aire de jeux", "en": "Playground", "es": "Parque infantil",
                   "it": "Parco giochi", "de": "Spielplatz", "nl": "Speeltuin",
                   "sq": "Shesh lojërash"},
    "fitness_station": {"fr": "Agrès de plein air", "en": "Outdoor gym",
                        "es": "Gimnasio al aire libre", "it": "Palestra all'aperto",
                        "de": "Outdoor-Fitness", "nl": "Buitengym", "sq": "Palestër jashtë"},
    "water_park": {"fr": "Parc aquatique", "en": "Water park", "es": "Parque acuático",
                   "it": "Parco acquatico", "de": "Wasserpark", "nl": "Waterpark",
                   "sq": "Park ujor"},
}

_esc = html.escape


def _subtype_label(value: str, lang: str = "fr") -> str:
    """Libellé localisé d'un sous-type sport/loisir (V2-71), 7 langues EN DUR ; repli
    embelli (underscores → espaces, capitalisé) pour une valeur inconnue."""
    d = _SUBTYPE_LABELS.get(value)
    if d:
        return d.get(lang) or d.get("fr") or value
    return value.replace("_", " ").strip().capitalize()


def _sport_fallback(p: dict, lang: str) -> str:
    """Repli FACTUEL d'un équipement sport/loisir SANS description (V2-71b) : une phrase
    composée des seules données connues (NATURE d'après le sous-type + accès si tagué) —
    « Complexe sportif · accès libre ». Jamais d'invention. 7 langues EN DUR (comme les
    puces). Renvoie "" sans sous-type (rien à dire de factuel)."""
    subtype = (p.get("subtype") or "").strip().lower()
    if not subtype:
        return ""
    d = _SUBTYPE_NATURE.get(subtype)
    nature = (d.get(lang) or d.get("fr")) if d else _subtype_label(subtype, lang)
    access = (p.get("access") or "").strip().lower()
    if access == "public":
        nature += f' · {_t7(lang, "access_public")}'
    elif access == "private":
        nature += f' · {_t7(lang, "access_private")}'
    return nature


def _cuisine_label(value: str, lang: str = "fr") -> str:
    """Libellé localisé d'un type de cuisine (M-16). Overlay des langues publiées
    supplémentaires (V2-21a) d'abord, puis le code (FR/EN/ES), puis la valeur brute
    embellie (underscores → espaces, capitalisée)."""
    ov = _i18n_mod.overlaid(_i18n_mod.cuisine_key(value))
    if ov:
        return ov
    d = _CUISINE_LABELS.get(value)
    if d:
        return d.get(lang) or d.get("fr") or value
    return value.replace("_", " ").strip().capitalize()


def _weekday_label(weekday: Any, lang: str = "fr") -> str:
    """Nom du jour (1=lundi … 7=dimanche, ISO) localisé dans la langue du guide via
    Babel/CLDR — l'équivalent serveur d'`Intl.DateTimeFormat` (V2-33) : aucune clé
    i18n, 7 langues gratuites, aligné avec le client. Chaîne vide si le jour est
    absent/invalide ; repli anglais si la locale est inconnue ou Babel absent."""
    try:
        n = int(weekday)
    except (TypeError, ValueError):
        return ""
    if not 1 <= n <= 7 or _babel_format_date is None:
        return ""
    d = _WEEKDAY_PIVOT + _dt.timedelta(days=n - 1)
    try:
        return _babel_format_date(d, "EEEE", locale=lang)
    except Exception:                     # locale inconnue de CLDR → repli anglais
        try:
            return _babel_format_date(d, "EEEE", locale="en")
        except Exception:
            return ""


def _t(lang: str, key: str) -> str:
    """Libellé fixe de l'interface dans `lang`. Priorité à l'overlay des langues
    publiées supplémentaires (V2-21a, `ui_translations`), puis au code (FR/EN/ES),
    puis au français. Pour FR/EN/ES l'overlay est vide → rendu identique."""
    return (_i18n_mod.overlaid(_i18n_mod.ui_key(key))
            or _UI.get(lang, {}).get(key) or _UI["fr"][key])


# Libellés du bloc secrets (wifi + boîte à clés) rendu CÔTÉ CLIENT (V2-39). Les
# secrets sont chiffrés (AES) : app.js les déchiffre/affiche à la demande, donc ces
# libellés ne peuvent pas être posés dans le HTML SSR autour. On les sert dans la
# langue du guide via un blob JSON sur `<body>` (même régime i18n que le reste —
# précédent `ui.search_*` de V2-33) ; app.js les LIT au lieu de porter des chaînes
# en dur. Le QR et les valeurs (SSID/mot de passe) n'en dépendent pas.
_SECRET_LABEL_KEYS = {
    "wifiTitle": "wifi_title", "wifiNetwork": "wifi_network",
    "wifiPassword": "wifi_password", "wifiScan": "wifi_scan",
    "keyboxTitle": "keybox_title", "keyboxCode": "keybox_code",
    "copy": "copy", "copied": "copied",
}


def _secret_labels_json(lang: str) -> str:
    """Blob JSON des libellés du bloc secrets, dans `lang` (posé en `data-secret-
    labels` sur le body, lu par `app.js`). Overlay des langues supplémentaires puis
    repli FR, comme tout `_t`."""
    return json.dumps({js: _t(lang, k) for js, k in _SECRET_LABEL_KEYS.items()},
                      ensure_ascii=False, separators=(",", ":"))


# ── Horaires : normalisation localisée au rendu (V2-34) ──────────────────────
# La donnée STOCKÉE ne bouge pas ; au rendu, un horaire s'affiche en texte humain
# dans la langue du guide (jours par CLDR/Babel — même source que les badges de
# marché V2-33 — et format d'heure du locale, l'anglais gagnant son AM/PM), suffixé
# d'une mention « Horaires indicatifs » LOCALISÉE et SYSTÉMATIQUE (toute source).
# RÈGLE D'OR : jamais dégrader — toute valeur non parsée (règles complexes, PH,
# prose héritée du volet 2, saisie libre) s'affiche TELLE QUELLE ; un horaire brut
# vaut mieux qu'un horaire déformé.
_OSM_DAY_NUM = {"Mo": 1, "Tu": 2, "We": 3, "Th": 4, "Fr": 5, "Sa": 6, "Su": 7}
_OSM_DAY_TOKEN = re.compile(r"^(Mo|Tu|We|Th|Fr|Sa|Su)(?:-(Mo|Tu|We|Th|Fr|Sa|Su))?$")
_OSM_TIME_RANGE = re.compile(r"^(\d{1,2}):([0-5]\d)-(\d{1,2}):([0-5]\d)$")
# Mention stockée par le volet 2 (`claude_enrich.HOURS_INDICATIVE_SUFFIX`) : on la
# retire de la donnée avant d'apposer la mention localisée (jamais deux mentions).
_STORED_HOURS_MENTION = re.compile(r"\s*·\s*Horaires indicatifs\s*$")


def _parse_day_tokens(spec: str) -> list[int] | None:
    """« Mo-Sa » / « Mo,We,Fr » / « Mo » → [rangs ISO], ou None si non reconnu."""
    days: list[int] = []
    for part in spec.split(","):
        m = _OSM_DAY_TOKEN.match(part.strip())
        if not m:
            return None
        a = _OSM_DAY_NUM[m.group(1)]
        b = _OSM_DAY_NUM[m.group(2)] if m.group(2) else a
        if b < a:
            return None  # pas de bouclage sur la semaine (rare) → repli brut
        days.extend(range(a, b + 1))
    return days


def _parse_time_ranges(spec: str) -> list[tuple[int, int, int, int]] | None:
    """« 09:00-21:30 » / « 09:00-13:00,16:00-20:00 » → [(h,m,h,m)], ou None."""
    out: list[tuple[int, int, int, int]] = []
    for part in spec.split(","):
        m = _OSM_TIME_RANGE.match(part.strip())
        if not m:
            return None
        h1, m1, h2, m2 = (int(m.group(1)), int(m.group(2)),
                          int(m.group(3)), int(m.group(4)))
        if h1 > 24 or h2 > 24:
            return None
        out.append((h1, m1, h2, m2))
    return out


def _parse_osm_hours(raw: str):
    """Parse le sous-ensemble courant d'`opening_hours` OSM. Retourne une liste de
    règles `(jours, plages | None-si-fermé)`, ou None si QUOI QUE CE SOIT n'est pas
    reconnu (repli brut — jamais un horaire déformé)."""
    rules = []
    for rule in raw.split(";"):
        toks = rule.split()
        if len(toks) < 2:
            return None                      # besoin d'un jour + horaires/off
        days = _parse_day_tokens(toks[0])
        if days is None:
            return None
        rest = " ".join(toks[1:]).strip()
        if rest.lower() in ("off", "closed"):
            rules.append((days, None))
        else:
            times = _parse_time_ranges(rest.replace(" ", ""))
            if times is None:
                return None
            rules.append((days, times))
    return rules or None


def _fmt_time(h: int, m: int, lang: str) -> str:
    """Heure au format du locale via Babel/CLDR (l'anglais gagne son AM/PM). 24:00
    (fin de journée OSM) → minuit du locale. Repli 24 h si Babel indisponible."""
    if _babel_format_time is None:
        return f"{h % 24:02d}:{m:02d}"
    try:
        return _babel_format_time(_dt.time(h % 24, m), format="short", locale=lang)
    except Exception:
        return f"{h % 24:02d}:{m:02d}"


def _fmt_day_range(days: list[int], lang: str) -> str:
    """Jours localisés (CLDR) : contigus → « lundi–samedi » ; sinon liste."""
    if len(days) == 1:
        return _weekday_label(days[0], lang)
    if days == list(range(days[0], days[-1] + 1)):      # contigus → plage
        return f"{_weekday_label(days[0], lang)}–{_weekday_label(days[-1], lang)}"
    return ", ".join(_weekday_label(d, lang) for d in days)


def _normalize_hours(val: str, lang: str) -> str:
    """Texte d'horaires HUMANISÉ dans `lang`, ou la valeur brute si non parsable
    (règle d'or : jamais dégrader). Ne porte PAS la mention (ajoutée par l'appelant)."""
    if _babel_format_date is None:            # sans Babel, pas de localisation fiable
        return val
    if val.strip() == "24/7":
        return "24/7"                          # universel, aucune traduction utile
    rules = _parse_osm_hours(val)
    if not rules:
        return val                             # brut intact (prose, PH, saisie libre…)
    try:
        parts = []
        for days, times in rules:
            day_txt = _fmt_day_range(days, lang)
            if times is None:
                parts.append(f"{day_txt} {_t7(lang, 'hours_closed')}")
            else:
                rng = ", ".join(f"{_fmt_time(h1, m1, lang)}–{_fmt_time(h2, m2, lang)}"
                                for h1, m1, h2, m2 in times)
                parts.append(f"{day_txt} {rng}")
        return " · ".join(parts)
    except Exception:                          # tout imprévu → repli brut
        return val


def _render_opening_hours(raw: Any, lang: str) -> str:
    """Bloc `.hours` d'une carte de lieu (V2-34) : horaire humanisé + mention
    « Horaires indicatifs » LOCALISÉE et SYSTÉMATIQUE. Vide (ou seulement une
    mention héritée) → RIEN (ni horaire ni mention). La mention stockée par le
    volet 2 est retirée avant d'apposer la mention localisée (jamais deux)."""
    val = _STORED_HOURS_MENTION.sub("", (raw or "").strip()).strip()
    if not val:
        return ""
    human = _normalize_hours(val, lang)
    return (f'<div class="hours">{_esc(human)} · '
            f'{_esc(_t7(lang, "hours_indicative"))}</div>')


def _seed_label(lang: str, key: str, i18n: Any, fallback: str = "") -> str:
    """Libellé de seed localisé (nom de section, catégorie de POI, chapitre par
    onglet…) : overlay des langues supplémentaires (V2-21a) d'abord, puis le
    `name_i18n`/`description_i18n` du seed (FR/EN/ES), puis `fallback`. `key` est
    la clé stable de l'inventaire (`api.i18n.section_name_key(...)` etc.)."""
    return _i18n_mod.overlaid(key) or _i18n(i18n, lang, fallback)


def _section_title(sec: dict, lang: str) -> str:
    """Titre AFFICHÉ d'une section (V2-42), UNE seule source de vérité — tout endroit
    qui montre le nom d'une rubrique passe par ici (aucune divergence). Le titre
    personnalisé du propriétaire (`title_override`) prime sur le nom du modèle : il est
    déjà résolu en langue par `_overlay_translations` (traduit si dispo, sinon la
    source — repli élégant). Vide → nom du modèle du seed (`name_i18n`), au mot près."""
    override = (sec.get("title_override") or "").strip()
    if override:
        return override
    code = sec.get("code", "")
    return _seed_label(lang, _i18n_mod.section_name_key(code),
                       sec.get("name_i18n"), code)


def _i18n(i18n: Any, lang: str = "fr", fallback: str = "") -> str:
    """Valeur localisée d'un libellé i18n (dict {fr,en,es…} ou chaîne).
    Repli : `lang` → fr → en → es → `fallback` (jamais de trou, §9)."""
    if not i18n:
        return fallback
    if isinstance(i18n, str):
        return i18n
    if isinstance(i18n, dict):
        return (i18n.get(lang) or i18n.get("fr") or i18n.get("en")
                or i18n.get("es") or fallback)
    return fallback


def _fr(i18n: Any, fallback: str = "") -> str:
    """Raccourci « langue française » (cahier staff M-13, resté FR)."""
    return _i18n(i18n, "fr", fallback)


# ── Markdown minimal et sûr (paragraphes, gras, listes) ──────────────────────

def _md_to_html(text: str | None) -> str:
    """Transforme un sous-ensemble de Markdown en HTML, **après échappement**.

    Gère : paragraphes (ligne vide), retours à la ligne simples (`<br>`), listes
    à puces (`- ` / `* `) et gras (`**texte**`). Aucun HTML brut n'est conservé
    (le texte est échappé d'abord) : rien d'injectable côté voyageur."""
    if not text:
        return ""
    safe = _esc(text.replace("\r\n", "\n").replace("\r", "\n"))
    blocks = re.split(r"\n[ \t]*\n", safe)
    out: list[str] = []
    for block in blocks:
        lines = [ln.rstrip() for ln in block.split("\n") if ln.strip()]
        if not lines:
            continue
        if all(re.match(r"^[-*]\s+", ln) for ln in lines):
            items = "".join("<li>" + _bold(re.sub(r"^[-*]\s+", "", ln)) + "</li>"
                            for ln in lines)
            out.append(f"<ul>{items}</ul>")
        else:
            out.append("<p>" + "<br>".join(_bold(ln) for ln in lines) + "</p>")
    return "".join(out)


def _bold(text: str) -> str:
    """`**gras**` → `<strong>` (le texte est déjà échappé en amont)."""
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)


# ── Distance « voyageur » : à pied si ≤ 20 min (V2-85), sinon voiture ──────────

# Au-delà de ce temps à pied, une catégorie 'walking' (ex. plage) bascule quand
# même en voiture : rester cohérent (une plage à 90 min ne se fait pas à pied).
_WALK_MODE_MAX = 45


# V2-85 — seuil de PLAUSIBILITÉ PIÉTONNE (mode auto). Au-delà, le temps affiché est celui
# qu'on met vraiment : en voiture. 30 min laissaient passer « pharmacie à 25 min à pied »
# pour un lieu à 2 km d'un camping (Le Grau-du-Roi). Même valeur dans `frontend/guide/
# app.js` et `frontend/js/ui.js` — les trois DOIVENT rester alignés (test source).
_WALK_AUTO_MAX = 20
# Vitesse de l'estimation voiture quand `drive_min` manque (= `enrich.distance._DRIVE_KMH`).
_DRIVE_EST_KMH = 40.0


def _drive_or_estimate(poi: dict) -> int | None:
    """Temps en voiture : le calculé (OSRM), sinon une ESTIMATION depuis la distance
    stockée (route, sinon piétonne) — jamais un repli sur un long temps de marche quand la
    voiture met le lieu à portée (V2-85)."""
    if poi.get("drive_min") is not None:
        return poi["drive_min"]
    d = poi.get("dist_drive_m") or poi.get("dist_walk_m")
    return max(1, round(d / 1000 / _DRIVE_EST_KMH * 60)) if d else None


def _by_ferry(poi: dict) -> bool:
    """Aéroport joignable seulement par ferry (V2-112, `completion_meta._airport.ferry`)."""
    return poi.get("category_code") == "airport" and _airport_meta(poi).get("ferry") is True


def _drive_unit(poi: dict, lang: str) -> str:
    """Unité du temps « en voiture » — sauf traversée en ferry (V2-112)."""
    return _t7(lang, "drive_ferry") if _by_ferry(poi) else _t(lang, "drive")


def _fmt_dist(poi: dict, lang: str = "fr") -> tuple[str, str]:
    """Distance « voyageur » (V2-24). Le mode de trajet préféré de la catégorie
    (`travel_mode`) prime sur l'auto :
      - 'driving'  : toujours en voiture, avec la distance (ex. station-service —
        on y va en voiture même à 400 m) ;
      - 'walking'  : à pied tant que raisonnable (≤ `_WALK_MODE_MAX`), sinon voiture ;
      - None        : auto — à pied si ≤ `_WALK_AUTO_MAX` (20 min, V2-85), sinon voiture.
    Le temps voiture manquant est estimé depuis la distance (V2-85) : une pharmacie à 4 km
    ne s'affiche jamais « 39 min à pied »."""
    walk = poi.get("walk_min")
    drive = _drive_or_estimate(poi)
    mode = poi.get("travel_mode")
    if mode == "driving" and drive is not None:
        return str(drive), _drive_unit(poi, lang)
    if mode == "walking" and walk is not None and (drive is None or walk <= _WALK_MODE_MAX):
        return str(walk), _t(lang, "walk")
    if walk is not None and walk <= _WALK_AUTO_MAX:
        return str(walk), _t(lang, "walk")
    if drive is not None:
        return str(drive), _drive_unit(poi, lang)
    if walk is not None:
        return str(walk), _t(lang, "walk")
    return "–", ""


def _shown_minutes(poi: dict) -> tuple:
    """Clé de tri = le temps EFFECTIVEMENT AFFICHÉ (V2-87), même calcul que `_fmt_dist`
    (marche ≤ 20 min, sinon voiture, voiture estimée si absente). Égalité : distance utile,
    puis nom (ordre stable). Inconnu en dernier."""
    n, _u = _fmt_dist(poi)
    shown = int(n) if n.isdigit() else 10 ** 9
    d = _poi_dist_m(poi)
    return (shown, d if d is not None else 10 ** 9, poi.get("name") or "")


def _norm_locality(s: Any) -> str:
    """Normalise une commune pour COMPARAISON (casse + accents ignorés) — « Vétroz »
    et « vetroz » sont la même commune (V2-38). Ne sert qu'à décider de l'affichage,
    jamais à réécrire la valeur montrée (le nom propre reste tel quel)."""
    base = unicodedata.normalize("NFD", (s or "").strip().casefold())
    return "".join(c for c in base if unicodedata.category(c) != "Mn")


# ── Rendu des champs d'une section (selon field_schema) ──────────────────────

def _render_fields(schema: dict, content: dict, lang: str = "fr",
                   section_code: str = "") -> str:
    rows: list[str] = []
    for f in schema.get("fields", []):
        key = f.get("key")
        val = content.get(key)
        if val is None or val == "":
            continue
        # Libellé du champ : overlay des langues supplémentaires (V2-21a) d'abord
        # (clé scopée par section), puis le `label` du seed (FR/EN/ES), puis la clé
        # brute. Pour FR/EN/ES l'overlay est vide → rendu identique (non-régression).
        label = _esc(_seed_label(lang, _i18n_mod.field_label_key(section_code, key or ""),
                                 f.get("label"), key or ""))
        typ = f.get("type")
        if typ == "bool":
            dd = _t(lang, "yes") if val else _t(lang, "no")
        elif typ == "url":
            u = _esc(str(val))
            dd = f'<a href="{u}" target="_blank" rel="noopener nofollow">{u}</a>'
        elif typ == "phone":
            v = _esc(str(val))
            dd = f'<a href="tel:{_tel(str(val))}">{v}</a>'
        elif typ == "select":
            dd = _esc(_seed_label(lang, _i18n_mod.option_key(str(val)),
                                  _OPTION_LABELS.get(val), str(val)))
        elif typ == "textarea":
            dd = _md_to_html(str(val))
        else:
            dd = _esc(str(val))
        rows.append(f'<div class="frow"><dt>{label}</dt><dd>{dd}</dd></div>')

    # Groupes répétables (équipements, services…)
    repeat = schema.get("repeat")
    if repeat:
        rkey = repeat.get("key")
        arr = content.get(rkey) or []
        cards: list[str] = []
        for item in arr:
            if not isinstance(item, dict):
                continue
            inner: list[str] = []
            for rf in repeat.get("fields", []):
                rv = item.get(rf.get("key"))
                if rv is None or rv == "":
                    continue
                rlabel = _esc(_seed_label(
                    lang, _i18n_mod.repeat_field_label_key(
                        section_code, rkey or "", rf.get("key") or ""),
                    rf.get("label"), ""))
                inner.append(
                    f'<div class="frow"><dt>{rlabel}</dt>'
                    f'<dd>{_md_to_html(str(rv)) if rf.get("type") == "textarea" else _esc(str(rv))}</dd></div>')
            if inner:
                cards.append('<div class="repeat-card"><dl>' + "".join(inner) + "</dl></div>")
        if cards:
            rows.append('<div class="repeat">' + "".join(cards) + "</div>")

    return f'<dl class="fields">{"".join(rows)}</dl>' if rows else ""


def _tel(raw: str) -> str:
    """Numéro cliquable : garde le « + » puis les chiffres."""
    raw = raw.strip()
    plus = raw.startswith("+")
    digits = re.sub(r"\D", "", raw)
    return ("+" if plus else "") + digits


# ── Galerie média d'une section (photos → visionneuse, PDF → lien) ───────────

def _render_media(media: list[dict], lang: str = "fr") -> str:
    if not media:
        return ""
    tiles: list[str] = []
    for m in media:
        url = _esc(m["url"])
        cap = _esc(m.get("caption") or "")
        if m.get("kind") == "photo":
            figcap = f'<figcaption>{cap}</figcaption>' if cap else ""
            tiles.append(
                f'<figure class="gphoto" data-full="{url}" data-caption="{cap}" '
                f'tabindex="0" role="button" aria-label="{_t(lang, "enlarge")}{" : " + cap if cap else ""}">'
                f'<img src="{url}" alt="{cap or _t(lang, "photo")}" loading="lazy">{figcap}</figure>')
        else:
            label = cap or _t(lang, "pdf")
            tiles.append(
                f'<a class="gpdf" href="{url}" target="_blank" rel="noopener">'
                f'<span class="ic">PDF</span><span>{label}</span></a>')
    return f'<div class="gallery">{"".join(tiles)}</div>'


# ── Contacts (§4.D) : boutons appeler / WhatsApp / email ─────────────────────

def _render_contact(contact: dict, lang: str = "fr") -> str:
    btns: list[str] = []
    phone = contact.get("phone")
    wa = contact.get("whatsapp")
    email = contact.get("email")
    if phone:
        btns.append(f'<a class="cbtn call" href="tel:{_tel(phone)}">'
                    f'<b>{_t(lang, "call")}</b><span>{_esc(phone)}</span></a>')
    if wa:
        btns.append(f'<a class="cbtn wa" href="https://wa.me/{_tel(wa).lstrip("+")}" '
                    f'target="_blank" rel="noopener"><b>WhatsApp</b><span>{_esc(wa)}</span></a>')
    if email:
        btns.append(f'<a class="cbtn mail" href="mailto:{_esc(email)}">'
                    f'<b>{_t(lang, "email")}</b><span>{_esc(email)}</span></a>')
    if not btns:
        return ""
    name = _esc(contact.get("name") or "")
    who = f'<p class="contact-who">{name}</p>' if name else ""
    return f'<div class="contact-card">{who}<div class="cbtns">{"".join(btns)}</div></div>'


# ── Navigation « en un tap » (M-14/M-20) : aéroport / gare → logement ────────
# Rendus DANS la section qui déclare ces catégories (A_arrival). En tête, un
# bandeau de navigation universelle (M-20) « Me guider vers le logement » — deux
# gros boutons Google Maps + Waze en destination seule : l'app part de la
# position réelle du voyageur (à l'aéroport comme ailleurs). En dessous, un bloc
# par lieu prédéfini reste un itinéraire de PLANIFICATION (durée en voiture + un
# bouton Google Maps origine→logement). Waze ne supporte pas d'origine → retiré
# des blocs (redondant avec le bandeau). Zéro saisie : tout dérive de la
# géométrie du logement et des POI. Aucun appel externe au rendu (invariant 4).

def _latlon(lat: Any, lon: Any) -> str:
    """Couple « lat,lon » pour une URL de navigation (jamais de virgule décimale)."""
    return f"{lat},{lon}"


def _render_nav_banner(home_lat: Any, home_lon: Any, lang: str = "fr", *,
                       area: bool = False) -> str:
    """Bandeau de navigation universelle (M-20) : « Me guider vers le logement ».
    Deux gros boutons en destination seule (Google Maps + Waze) — l'app démarre de
    la position réelle du voyageur. C'est LE geste principal de la section.

    `area` (V2-96b, guide voyageur) : le point n'est PAS l'adresse (quartier choisi sans
    toucher au point, précision « commune ») → « Me guider vers le secteur »."""
    if home_lat is None or home_lon is None:
        return ""
    home = _latlon(home_lat, home_lon)
    gmaps = f"https://www.google.com/maps/dir/?api=1&destination={home}"
    waze = f"https://waze.com/ul?ll={home}&navigate=yes"
    title = _t7(lang, "nav_take_me_area") if area else _t(lang, "nav_take_me")
    return (f'<div class="nav-banner" aria-label="{_esc(title)}">'
            f'<p class="nav-banner-title">{_esc(title)}</p>'
            f'<div class="nav-banner-btns">'
            f'<a class="nav-btn gmaps" href="{gmaps}" target="_blank" '
            f'rel="noopener">Google Maps</a>'
            f'<a class="nav-btn waze" href="{waze}" target="_blank" '
            f'rel="noopener">Waze</a>'
            f'</div></div>')


# ── Adresse & GPS copiables (M-19) : dans A_arrival, au-dessus des itinéraires ─
# L'adresse complète et les coordonnées GPS (position ajustée par le propriétaire,
# plus fiable que l'adresse en zone mal géocodée) sont affichées avec un bouton
# « Copier » (presse-papiers côté client, repli sélection). À coller dans un taxi,
# un covoiturage ou un GPS tiers.

def _gps_string(lat: Any, lon: Any) -> str:
    """Coordonnées « lat, lon » à 6 décimales (format universel taxi/GPS)."""
    return f"{float(lat):.6f}, {float(lon):.6f}"


def _address_string(prop: dict) -> str:
    """Adresse complète sur une ligne : voie, (complément), code postal + ville."""
    line1 = (prop.get("address_line1") or "").strip()
    line2 = (prop.get("address_line2") or "").strip()
    cp_city = " ".join(x for x in [(prop.get("postal_code") or "").strip(),
                                   (prop.get("city") or "").strip()] if x)
    return ", ".join(x for x in [line1, line2, cp_city] if x)


def _copy_row(label: str, value: str, lang: str) -> str:
    """Une ligne « libellé — valeur — bouton Copier » (data-copy pour le JS)."""
    v = _esc(value)
    return (f'<div class="copy-row">'
            f'<div class="cr-head"><span class="cr-label">{_esc(label)}</span>'
            f'<button class="copy-btn" type="button" data-copy="{v}" '
            f'data-copied="{_esc(_t(lang, "copied"))}">{_esc(_t(lang, "copy"))}</button></div>'
            f'<div class="cr-val" data-copy-value>{v}</div></div>')


def _local_copy_row(value: str, lang: str, *, speakable: bool = False) -> str:
    """Valeur LOCALE (nom/adresse en écriture d'origine) + bouton Copier, compacte, à
    la taille des métadonnées (V2-66). Réutilise le composant M-19 : `.copy-btn[data-copy]`
    (câblé par `initCopy`) et `.copy-row`/`[data-copy-value]` (repli « sélectionner »). Les
    styles de BOÎTE de `.copy-row` sont neutralisés en INLINE → rendu discret, aucun CSS
    nouveau. `speakable` (V2-67) marque la ligne du NOM (`data-speak`) : `initSpeak` y
    ajoute un bouton « écouter » côté client SI une voix de la langue existe (garde-fou)."""
    v = _esc(value)
    speak_attr = " data-speak" if speakable else ""
    return (
        f'<div class="copy-row poi-local"{speak_attr} '
        'style="background:none;border:0;border-radius:0;padding:0;margin:3px 0 0;'
        'display:flex;align-items:center;gap:8px;flex-wrap:wrap">'
        '<span class="cr-val" data-copy-value '
        'style="margin:0;font-size:14px;color:var(--muted);word-break:break-word">'
        f'{v}</span>'
        f'<button class="copy-btn" type="button" data-copy="{v}" '
        'style="padding:2px 9px;font-size:11.5px" '
        f'data-copied="{_esc(_t(lang, "copied"))}">{_esc(_t(lang, "copy"))}</button>'
        '</div>')


def _is_non_latin(s: str) -> bool:
    """Vrai si `s` porte au moins une lettre hors écriture LATINE (CJK, cyrillique,
    arabe, thaï…). Miroir de `overpass._is_non_latin` — sert au cas (b) de V2-66b."""
    for ch in s:
        if ch.isalpha():
            try:
                if "LATIN" not in unicodedata.name(ch):
                    return True
            except ValueError:
                return True
    return False


def _name_pair(p: dict) -> tuple[str, str | None]:
    """(tête, second) d'une fiche : posé par la passe d'affichage (`prepare_guide_pois`,
    pays et saisie humaine connus), sinon recalculé par la même règle."""
    pair = p.get("name_pair")
    return tuple(pair) if pair else _content_rules.poi_name_order(p)


def _render_poi_local(p: dict, lang: str, *, addr: bool = True, echo: bool = True,
                      disp: str | None = None) -> str:
    """Nom (et adresse) LOCAUX en écriture d'origine, sous le nom affiché — pour MONTRER
    au chauffeur (« 浅草寺 »), coller (V2-66) ou faire PRONONCER (V2-67). SSR seul.

    Deux cas produisent une ligne locale :
      · `name_local` DIFFÉRENT du nom affiché (V2-66 : nom latin en tête, original dessous) ;
      · V2-66b cas (b) — le nom AFFICHÉ est lui-même en écriture NON latine et il n'existe
        aucune variante latine : c'est CE nom qu'on montrera au chauffeur → on offre quand
        même copie + 🔊 dessus (sinon aucun bouton, alors que c'est le cas le plus utile).
    Pays latin (`name_local` absent, nom affiché latin) → rien (aucune régression).
    Bloc de trajet (V2-105) : `addr=False` (pas d'adresse locale), `echo=False` (pas de
    cas (b) : la ligne n'y montre qu'un nom DIFFÉRENT de la tête), `disp` = la tête."""
    if disp is None:
        disp = _poi_display_name(p, lang)
    rows: list[str] = []
    # V2-105 : le nom en second vient de LA règle (`content_rules.name_order`) ; V2-70
    # bonus : rien s'il est DÉJÀ contenu dans le nom affiché (« Janu Mercato (ジャヌ
    # メルカート) »), sauf cas (b) où c'est le nom affiché lui-même (copie / écoute).
    head, second = _name_pair(p)
    if second and ((echo and second == head) or (second != disp and second not in disp)):
        rows.append(_local_copy_row(second, lang, speakable=True))
    addr_local = (p.get("addr_local") or "").strip() if addr else ""
    if addr_local:
        rows.append(_local_copy_row(addr_local, lang))
    return "".join(rows)


def _guest_street_address(prop: dict) -> str:
    """Adresse de RUE d'un guide voyageur, ou "" (V2-96b). Le tunnel ne demande pas
    toujours une rue : `address_line1` vaut alors la commune (repli NOT NULL de
    `create_guest_property`) — ce n'est pas une adresse, on ne l'affiche pas."""
    line1 = (prop.get("address_line1") or "").strip()
    if not line1 or line1.casefold() == (prop.get("city") or "").strip().casefold():
        return ""
    return _address_string(prop)


def guest_anchor_is_area(prop: dict) -> bool:
    """Le point d'un guide VOYAGEUR désigne-t-il un SECTEUR plutôt qu'une adresse
    (V2-96b) ? Règle d'André (30/11) :
      · ancrage `address` (adresse trouvée) ou `placed` (point placé/déplacé par le
        client) → destination exacte → False ;
      · ancrage `neighborhood` (quartier choisi sans toucher au point) → True ;
      · ancrage inconnu (guides antérieurs) → règle du brief : précision `city` → True,
        `rooftop`/`street`/`manual` (ou absente) → False."""
    kind = prop.get("anchor_kind")
    if kind in ("address", "placed"):
        return False
    if kind == "neighborhood":
        return True
    return (prop.get("geocode_accuracy") or "") == "city"


def _render_arrival_meta(prop: dict, lang: str = "fr", *, guest: bool = False,
                         area: bool = False) -> str:
    """Adresse et GPS à copier. Guide voyageur (`guest`, V2-96b) : la rue seulement si
    elle a été saisie ET que le point est l'adresse ; un point de SECTEUR (`area`) ne
    montre aucune adresse de rue et dit que ses coordonnées sont celles du secteur."""
    rows: list[str] = []
    if guest:
        address = "" if area else _guest_street_address(prop)
    else:
        address = _address_string(prop)
    if address:
        rows.append(_copy_row(_t(lang, "address"), address, lang))
    if prop.get("lat") is not None and prop.get("lon") is not None:
        rows.append(_copy_row(_t7(lang, "gps_area") if area else _t(lang, "gps"),
                              _gps_string(prop["lat"], prop["lon"]), lang))
    if not rows:
        return ""
    return f'<div class="arrival-meta">{"".join(rows)}</div>'


def _render_situation_map(lat: Any, lon: Any) -> str:
    """Carte de SITUATION du logement (V2-53) : conteneur vide, initialisé
    PARESSEUSEMENT par `app.js` (`initSituationMap`) à la première visibilité de
    l'onglet Logement — aucune tuile si le voyageur n'y descend pas. Marqueur maison
    unique sur la position stockée (lue côté client dans `guide-data`, jamais dupliquée
    dans le DOM), zoom de quartier, non éditable ; un tap bascule vers « Autour de
    vous ». N'introduit AUCUNE chaîne visible (attribution posée par Leaflet)."""
    if lat is None or lon is None:
        return ""
    return '<div class="situ-map" id="situ-map" aria-hidden="true"></div>'


# ── « Venir depuis l'aéroport » (V2-96b) ────────────────────────────────────────
# Sous le trajet en voiture de chaque aéroport : (a) un itinéraire Google Maps en
# transports en commun aéroport → point du guide ; (b) la gare ferroviaire relevée À
# l'aéroport (fait OSM gardé avec la fiche, `completion_meta._airport.rail_station`) ;
# (c) le planificateur ferroviaire officiel du pays de l'aéroport, seulement si (b).
# On ne dit JAMAIS qu'une liaison mène au logement : nous ne le savons pas.

_RAIL_PLANNERS_PATH = (Path(__file__).resolve().parents[2]
                       / "ops" / "data" / "rail_planners.json")
_rail_planners_cache: dict[str, dict] | None = None


def rail_planners() -> dict[str, dict]:
    """Table versionnée {code pays ISO: {operator, url}} (`ops/data/rail_planners.json`),
    lue une fois par processus. Illisible → {} (aucun lien, jamais d'erreur au rendu)."""
    global _rail_planners_cache
    if _rail_planners_cache is None:
        try:
            raw = json.loads(_RAIL_PLANNERS_PATH.read_text(encoding="utf-8"))
            _rail_planners_cache = {k.upper(): v for k, v in (raw.get("planners") or {}).items()
                                    if isinstance(v, dict) and v.get("url")
                                    and re.match(r"^https://", v["url"])}
        except (OSError, ValueError):
            _rail_planners_cache = {}
    return _rail_planners_cache


def _airport_meta(p: dict) -> dict:
    meta = p.get("airport_meta")
    if meta is None:
        meta = (p.get("completion_meta") or {}).get("_airport")
    return meta if isinstance(meta, dict) else {}


def _station_label(st: dict) -> str:
    """Nom de la gare : le nom local, précédé de sa forme latine s'il est dans une autre
    écriture (« Narita Airport Terminal 2·3 (空港第2ビル) »)."""
    head, second = _content_rules.name_order(st.get("name"), latin=(st.get("name_en"),),
                                             original_ok=True)
    return f"{head} ({second})" if second else head


def _render_from_airport(p: dict, home: str, lang: str) -> str:
    """Bloc « Venir depuis l'aéroport » d'une fiche d'aéroport. Sans coordonnées de
    l'aéroport : rien (aucun itinéraire à proposer)."""
    if p.get("lat") is None or p.get("lon") is None:
        return ""
    # Virgule encodée %2C (documentation Google « Maps URLs »).
    enc = lambda s: s.replace(",", "%2C")  # noqa: E731
    transit = (f"https://www.google.com/maps/dir/?api=1"
               f"&origin={enc(_latlon(p['lat'], p['lon']))}&destination={enc(home)}"
               f"&travelmode=transit")
    links = [f'<a class="trip-btn transit" href="{_esc(transit)}" target="_blank" '
             f'rel="noopener">{_esc(_t7(lang, "transit_route"))}</a>']
    facts: list[str] = []
    meta = _airport_meta(p)
    st = meta.get("rail_station")
    if isinstance(st, dict) and (st.get("name") or "").strip():
        facts.append(f'<p class="trip-fact">'
                     f'{_esc(_t7(lang, "airport_rail_station").format(name=_station_label(st)))}'
                     f'</p>')
        planner = rail_planners().get((meta.get("country") or "").upper())
        if planner:
            label = _t7(lang, "rail_planner").format(operator=planner.get("operator") or "")
            links.append(f'<a class="trip-btn rail" href="{_esc(planner["url"])}" '
                         f'target="_blank" rel="noopener">{_esc(label)}</a>')
    # V2-96e : station de métro relevée à l'aéroport — le fait seul, AUCUN lien de
    # planificateur ferroviaire (ce n'est pas un train).
    mt = meta.get("metro_station")
    if isinstance(mt, dict) and (mt.get("name") or "").strip():
        facts.append(f'<p class="trip-fact">'
                     f'{_esc(_t7(lang, "airport_metro_station").format(name=_station_label(mt)))}'
                     f'</p>')
    return (f'<div class="trip-from-airport">{"".join(facts)}'
            f'<div class="trip-btns">{"".join(links)}</div></div>')


def _render_transport(pois: list[dict], home_lat: Any, home_lon: Any,
                      lang: str = "fr", *, area: bool = False) -> str:
    """Blocs de trajet (M-14). `area` (V2-96b) : le point est un SECTEUR → l'étiquette
    d'accessibilité ne dit pas « vers le logement »."""
    if not pois or home_lat is None or home_lon is None:
        return ""
    home = _latlon(home_lat, home_lon)
    trips: list[str] = []
    # V2-96b : ordre EXPLICITE des catégories (aéroports, gares, gares routières), puis
    # aéroports par motif (V2-96d : principal avant second…).
    for p in order_transport(pois):
        # V2-105 : LA règle des noms (Oía : « Διεθνής Αερολιμένας Σαντορίνης » était lu
        # tel quel ici) — latin en tête, l'original en second, copiable/écoutable.
        name = _esc(_name_pair(p)[0])
        local_html = _render_poi_local(p, lang, addr=False, echo=False,
                                       disp=_name_pair(p)[0])
        drive = p.get("drive_min")
        dur = (f'<span class="trip-dur">{_esc(str(drive))} {_esc(_drive_unit(p, lang))}</span>'
               if drive is not None else "")
        # Itinéraire de PLANIFICATION Google Maps : origine lieu → logement.
        if p.get("lat") is not None and p.get("lon") is not None:
            gmaps = (f"https://www.google.com/maps/dir/?api=1&origin={_latlon(p['lat'], p['lon'])}"
                     f"&destination={home}")
        else:  # sans coordonnées du POI, on laisse Google demander l'origine
            gmaps = f"https://www.google.com/maps/dir/?api=1&destination={home}"
        # Un seul bouton : Waze (pas d'origine) serait redondant avec le bandeau.
        btn = (f'<a class="trip-btn gmaps" href="{gmaps}" target="_blank" '
               f'rel="noopener">{_esc(_t(lang, "view_route"))}</a>')
        from_airport = (_render_from_airport(p, home, lang)
                        if p.get("category_code") == "airport" else "")
        trips.append(
            f'<div class="trip"><div class="trip-head"><b>{name}</b>{dur}</div>{local_html}'
            f'<div class="trip-btns">{btn}</div>{from_airport}</div>')
    aria = _t7(lang, "nav_take_me_area") if area else _t(lang, "nav_to_home")
    return (f'<div class="transport" aria-label="{_esc(aria)}">'
            f'{"".join(trips)}</div>')


# ── Secrets d'exemple pour le lien vitrine (V2-23c) ──────────────────────────
# Le lien vitrine (`/v/…`) montre le vrai produit à un prospect SANS jamais
# révéler un secret réel : on remplace wifi/boîte à clés par des valeurs d'EXEMPLE
# explicitement marquées. Le rendu ne touche JAMAIS `property_secrets` (invariant
# V2-23c) — ces valeurs sont des littéraux, aucune donnée sensible ne transite.

def _example_row(label: str, value: str, lang: str, *, mono: bool = False) -> str:
    tag = f'<span class="sc-eg">— {_esc(_t(lang, "example_tag"))}</span>'
    vcls = "v mono" if mono else "v"
    return (f'<div class="sc-row"><span class="k">{_esc(label)}</span>'
            f'<span class="{vcls}">{_esc(value)} {tag}</span></div>')


def _example_wifi_card(lang: str) -> str:
    return (f'<div class="secret-card sc-example">'
            f'<div class="sc-title">📶 {_esc(_t(lang, "wifi_title"))}</div>'
            f'{_example_row(_t(lang, "wifi_network"), "Villa-Wifi", lang)}'
            f'{_example_row(_t(lang, "wifi_password"), "MotDePasseWifi", lang, mono=True)}'
            f'</div>')


def _example_keybox_card(lang: str) -> str:
    return (f'<div class="secret-card sc-example">'
            f'<div class="sc-title">🔑 {_esc(_t(lang, "keybox_title"))}</div>'
            f'{_example_row(_t(lang, "keybox_code"), "1234", lang, mono=True)}'
            f'</div>')


# ── Section complète ─────────────────────────────────────────────────────────

def _render_section(sec: dict, contact: dict, tourism_license: str | None,
                    area_facts: dict | None = None, arrival: dict | None = None,
                    lang: str = "fr", *, requests_enabled: bool = True,
                    secrets_example: bool = False) -> str:
    schema = sec.get("field_schema") or {}
    content = sec.get("content") or {}
    _sc = sec.get("code", "")
    title = _esc(_section_title(sec, lang))
    parts: list[str] = [f"<h3>{title}</h3>"]

    # Section d'arrivée (déclare airport/train_station) : bandeau de navigation
    # universelle (M-20), puis adresse & GPS copiables (M-19), puis blocs de
    # planification par lieu (M-14) — rendus en tête, le texte libre du
    # propriétaire suit.
    if arrival and (set(schema.get("poi_categories") or []) & _TRANSPORT_CATEGORIES):
        banner_html = _render_nav_banner(arrival.get("lat"), arrival.get("lon"), lang)
        if banner_html:
            parts.append(banner_html)
        meta_html = _render_arrival_meta(arrival.get("prop") or {}, lang)
        if meta_html:
            parts.append(meta_html)
        # Carte de situation (V2-53) : sous l'adresse/GPS, au-dessus des itinéraires.
        situ_html = _render_situation_map(arrival.get("lat"), arrival.get("lon"))
        if situ_html:
            parts.append(situ_html)
        trans_html = _render_transport(arrival.get("pois") or [],
                                       arrival.get("lat"), arrival.get("lon"), lang)
        if trans_html:
            parts.append(trans_html)

    fields_html = _render_fields(schema, content, lang, _sc)
    if fields_html:
        parts.append(fields_html)

    body_html = _md_to_html(sec.get("body_md"))
    if body_html:
        parts.append(f'<div class="prose">{body_html}</div>')

    # Faits locaux déclarés par la section (M-17) : tri, bruit… rendus sous les
    # champs du propriétaire, dans un encart sobre. Les numéros utiles restent
    # dans le bloc de fin de guide (jamais ici).
    facts_html = _render_section_facts(schema.get("area_facts"),
                                       area_facts or {}, lang)
    if facts_html:
        parts.append(f'<div class="sec-facts">{facts_html}</div>')

    # Coordonnées de contact (section D_contact) et licence (section I_license)
    if schema.get("uses_property_contact"):
        parts.append(_render_contact(contact, lang))
    if schema.get("uses_property_license") and tourism_license:
        parts.append(f'<p class="license"><span class="lic-lbl">{_t(lang, "license")}</span>'
                     f'<span class="lic-val">{_esc(tourism_license)}</span></p>')

    # Emplacements réservés aux secrets. Lien maison/séjour : slots remplis côté
    # client depuis /secrets (déchiffrement à la demande). Lien VITRINE (V2-23c) :
    # valeurs d'EXEMPLE rendues côté serveur (jamais de secret réel, jamais de slot
    # → pas de fetch de secrets).
    _secrets = schema.get("secrets") or []
    if "wifi_pass" in _secrets:
        parts.append(_example_wifi_card(lang) if secrets_example
                     else '<div class="secret-slot" data-secret="wifi" hidden></div>')
    if "keybox_code" in _secrets:
        parts.append(_example_keybox_card(lang) if secrets_example
                     else '<div class="secret-slot" data-secret="keybox" hidden></div>')

    parts.append(_render_media(sec.get("media") or [], lang))

    # Demander ce service (V2-23b, §3.1) : les sections « sur demande » (ménage/
    # draps supplémentaires, services) portent `field_schema.request`. Le bouton est
    # rendu côté serveur (lisible sans JS) et enrichi en formulaire par app.js ; le
    # POST vers /g/{token}/requests est une ACTION du voyageur (invariant 4 intact).
    req = schema.get("request")
    if requests_enabled and req and isinstance(req, dict):
        code = _esc(sec.get("code") or "")
        # Libellés localisés portés en data-* (source unique côté serveur, comme
        # data-copy/data-more-tpl) → app.js enrichit sans dupliquer l'i18n.
        parts.append(
            f'<div class="svc-request" data-section="{code}"'
            f' data-intro="{_esc(_t(lang, "request_intro"))}"'
            f' data-note="{_esc(_t(lang, "request_note"))}"'
            f' data-send="{_esc(_t(lang, "request_send"))}"'
            f' data-cancel="{_esc(_t(lang, "request_cancel"))}"'
            f' data-sent="{_esc(_t(lang, "request_sent"))}"'
            f' data-error="{_esc(_t(lang, "request_error"))}">'
            f'<button type="button" class="svc-request-btn">'
            f'{_t(lang, "request_service")}</button></div>')

    # `id` = code de section (V2-09) : les ancres profondes `#<code>` mènent au
    # bon onglet (résolu côté client) et défilent jusqu'à la section.
    sec_id = _esc(sec.get("code") or "")
    return (f'<article class="sec-card" id="{sec_id}">'
            f'{"".join(p for p in parts if p)}</article>')


# ── POI d'un chapitre, groupés par catégorie, triés par distance ─────────────

def _itinerary_links(lat: Any, lon: Any, lang: str = "fr") -> str:
    """Boutons d'itinéraire vers un POI (V2-24) : Google Maps / Waze / Apple Maps.
    Simples liens profonds ouverts par le voyageur (`target=_blank`) → aucun
    chargement automatique, aucun SDK : l'invariant 4 (zéro appel externe côté
    voyageur) reste intact."""
    if lat is None or lon is None:
        return ""
    dest = _esc(_latlon(lat, lon))
    google = f"https://www.google.com/maps/dir/?api=1&destination={dest}"
    waze = f"https://waze.com/ul?ll={dest}&navigate=yes"
    apple = f"https://maps.apple.com/?daddr={dest}"
    links = (
        f'<a class="route-link" href="{google}" target="_blank" rel="noopener">Google Maps</a>'
        f'<a class="route-link" href="{waze}" target="_blank" rel="noopener">Waze</a>'
        f'<a class="route-link" href="{apple}" target="_blank" rel="noopener">'
        f'{_esc(_t(lang, "maps_apple"))}</a>'
    )
    return (f'<div class="poi-nav">'
            f'<span class="nav-lbl">{_esc(_t(lang, "go_there"))}</span>{links}</div>')


def _render_pois(pois: list[dict], lang: str = "fr", tab_hash: str = "",
                 home_city: str = "", country_code: str | None = None,
                 pending: dict | None = None) -> str:
    """Rend les POI d'un chapitre en blocs `.cat` (un par catégorie). `tab_hash`
    (V2-12 : « autour », « logement »…) préfixe l'`id` d'ancre de chaque bloc
    (`id="autour/{code}"`) → cible des tuiles de la grille de services et des
    liens profonds, fonctionnelle même sans JS.

    V2-102b — `pending` ({code: méta du catalogue}, aperçu seulement) : une catégorie
    encore en préparation reçoit son bloc À SA PLACE (même rang, même ancre) avec la
    mention « en préparation » ; si elle montre déjà des fiches, la mention s'ajoute
    sous son titre. `pending` vide/None : rendu inchangé à l'octet près."""
    pending = pending or {}
    if not pois and not pending:
        return ""
    by_cat: dict[str, list[dict]] = {}
    for p in pois:
        by_cat.setdefault(p["category_code"], []).append(p)
    blocks: list[str] = []
    # Ordre des catégories = celui du seed (V2-12) → cohérent avec la grille de
    # services (mêmes tuiles, même ordre) et avec l'intention du catalogue. Tri
    # STABLE : à rang égal, l'ordre d'arrivée des fiches (comme avant V2-102b).
    codes = sorted([*by_cat, *(c for c in pending if c not in by_cat)],
                   key=category_rank)
    for code in codes:
        if code not in by_cat:
            blocks.append(_pending_cat_block(pending[code], lang, tab_hash))
            continue
        lst = by_cat[code]
        is_market = code == "market"
        if is_market:
            # V2-33 — un voyageur se repère par JOUR, pas par distance : les marchés
            # sont triés lundi→dimanche (jour absent en dernier), puis par distance.
            lst.sort(key=lambda p: (
                p.get("weekday") if p.get("weekday") is not None else 8,
                _shown_minutes(p)))
        elif code == "tobacco_shop":
            # V2-89 — la boutique SPÉCIALISÉE : cigares d'abord, puis chicha, puis tabac de
            # référence, la cigarette électronique en dernier ; à rang égal, le plus proche.
            lst.sort(key=lambda p: (
                {"cigar": 0, "shisha": 1, "vape": 3}.get((p.get("subtype") or "").lower(), 2),
                _shown_minutes(p)))
        elif code == "tobacco":
            # V2-77b — ce qu'on cherche sous cette rubrique, c'est l'ESTANCO (timbres,
            # tickets de transport, recharges) : il passe devant, même un peu plus loin.
            # La cave à cigares reste servie, en COMPLÉMENT. Le reste (ni l'un ni l'autre,
            # « Radikas ») s'intercale entre les deux — retenu, mais jamais promu.
            lst.sort(key=lambda p: (
                {"estanco": 0, "cigar": 2}.get((p.get("subtype") or "").lower(), 1),
                _shown_minutes(p)))
        else:
            # Autres catégories : coup de cœur (owner_comment) en tête (M-16), puis le
            # TEMPS AFFICHÉ (V2-87) — le voyageur lit « 16, 21, 23, 30 », jamais un ordre
            # pris sur la marche quand c'est la voiture qui s'affiche (Nendaz, Sport :
            # « 16, 21, 30, 23, 30 » — trajets piéton et routier divergent en montagne).
            lst.sort(key=lambda p: (
                0 if (p.get("owner_comment") or "").strip() else 1,
                _shown_minutes(p)))
        if code == "airport":
            # V2-96d — cartes en repli (section d'arrivée masquée) : même ordre que les
            # trajets, par motif ; l'ordre ci-dessus départage à motif égal ou absent.
            lst = _airports.order_airports(lst)
        cat_name = _esc(_seed_label(lang, _i18n_mod.poi_category_key(code),
                                    lst[0].get("category_name"), code))
        is_resto = code == "restaurant"
        cards: list[str] = []
        for p in lst:
            n, u = _fmt_dist(p, lang)
            color = _esc(p.get("map_color") or "#0E5A73")
            desc = _md_to_html(p.get("description_md")) if p.get("description_md") else ""
            # Coup de cœur (owner_comment) en tête de la fiche. Un pick ÉDITORIAL
            # « réputé » (V2-56) porte un badge dédié au lieu du ❤ (la raison de la
            # réputation est dans owner_comment, traduite par le pipeline). Style
            # inline → SSR seul, aucun bump SW (précédent locality V2-38).
            if p.get("owner_comment") and p.get("editorial"):
                comment = ('<p class="fav"><span class="rep-badge" '
                           'style="display:inline-block;font-size:.72em;font-weight:700;'
                           'letter-spacing:.04em;text-transform:uppercase;'
                           'color:var(--sea,#0E5A73);border:1px solid currentColor;'
                           'border-radius:4px;padding:1px 6px;margin-right:6px">'
                           f'★ {_esc(_t7(lang, "reputed"))}</span>'
                           f'{_esc(p["owner_comment"])}</p>')
            elif p.get("owner_comment"):
                comment = f'<p class="fav">❤ {_esc(p["owner_comment"])}</p>'
            else:
                comment = ""
            hours = _render_opening_hours(p.get("opening_hours"), lang)
            # Type de cuisine (M-16) : étiquette localisée + attribut de filtrage.
            cuisine = (p.get("cuisine") or "").strip().lower()
            cuisine_attr = f' data-cuisine="{_esc(cuisine)}"' if is_resto else ""
            cuisine_tag = (f'<span class="cuisine-tag">{_esc(_cuisine_label(cuisine, lang))}</span>'
                           if is_resto and cuisine else "")
            # Sous-type sport/loisir (V2-71) : puce comme la cuisine (même classe, aucun
            # CSS neuf → aucun bump SW), pour dire la discipline/le type de lieu.
            subtype = (p.get("subtype") or "").strip().lower()
            is_equip = code in ("sport", "family_activity")
            # V2-77 : la chicha se dit sur un bar/café — une puce, comme la discipline
            # d'un équipement. Elle n'ouvre PAS le repli factuel de V2-71b (réservé aux
            # équipements : on n'invente pas une phrase de nature pour un bar).
            is_shisha_spot = subtype == "shisha" and code in ("bar", "cafe", "restaurant")
            # V2-77b : la puce du tabac DIT lequel des deux on a sous les yeux.
            is_tobacco_kind = ((code == "tobacco" and subtype in ("estanco", "cigar"))
                               or (code == "tobacco_shop"
                                   and subtype in ("cigar", "shisha", "vape")))
            # V2-71b : repli FACTUEL quand un équipement n'a AUCUNE description — une phrase
            # de nature (sous-type + accès), rendue à la place de la description. Elle
            # subsume la puce → on ne montre PAS la puce dans ce cas (jamais deux fois).
            fallback = _sport_fallback(p, lang) if (is_equip and not desc) else ""
            subtype_tag = (f'<span class="cuisine-tag">{_esc(_subtype_label(subtype, lang))}</span>'
                           if subtype and (is_shisha_spot or is_tobacco_kind
                                           or (is_equip and not fallback))
                           else "")
            # V2-89 — DÉPANNAGE TABAC dans un pays SANS rubrique tabac (CH, DE…) : la puce
            # « vend du tabac » sur le commerce, posée seulement quand c'est SÛR (OSM
            # `tobacco=yes`, ou enseigne de la table du pays — jamais Migros).
            if (code not in ("tobacco", "tobacco_shop")
                    and not _overpass.tobacco_country_has_rubric(country_code)
                    and _overpass.sells_tobacco(p, country_code)):
                subtype_tag += (f'<span class="cuisine-tag">'
                                f'{_esc(_t7(lang, "sells_tobacco"))}</span>')
            # Commune / localité (V2-38) : discrète, à côté du nom (« · Vétroz »), même
            # séparateur/ton muet que la mention d'horaires. Anti-bruit ASSUMÉ : affichée
            # UNIQUEMENT si elle DIFFÈRE de la commune du logement (comparaison normalisée
            # casse/accents). « Vétroz » sur une carte d'Ardon informe ; « Ardon » partout
            # serait du bruit. Le nom propre est montré tel quel (l'i18n des noms de
            # communes est hors périmètre). Style INLINE → aucune touche à guide.css, donc
            # aucun bump de service worker (SSR seul).
            loc = (p.get("locality") or "").strip()
            loc_html = ""
            if loc and _norm_locality(loc) != _norm_locality(home_city):
                loc_html = ('<span class="poi-loc" '
                            'style="color:var(--muted);font-weight:400">'
                            f' · {_esc(loc)}</span>')
            # Jour du marché (V2-33) : badge TRADUIT (Babel/CLDR) dans la langue du
            # guide + précision libre à côté. `data-weekday` porte le rang (1..7) →
            # le client (popups carte, app.js) rend le MÊME mot via Intl (aligné).
            day_html = ""
            if is_market and p.get("weekday"):
                day_txt = _weekday_label(p.get("weekday"), lang)
                note = (p.get("weekday_note") or "").strip()
                note_html = (f'<span class="market-note">{_esc(note)}</span>'
                             if note else "")
                day_html = (f'<div class="market-day" data-weekday="{int(p["weekday"])}">'
                            f'<span class="market-badge">{_esc(day_txt)}</span>'
                            f'{note_html}</div>')
            meta: list[str] = []
            if p.get("phone"):
                meta.append(f'<a href="tel:{_tel(p["phone"])}">{_t(lang, "call")}</a>')
            if p.get("website"):
                meta.append(f'<a href="{_esc(p["website"])}" target="_blank" rel="noopener nofollow">{_t(lang, "website")}</a>')
            meta_html = f'<div class="meta">{"".join(meta)}</div>' if meta else ""
            # Itinéraire (V2-24) : Google Maps / Waze / Apple Maps sur TOUS les POI
            # géolocalisés (remplace l'ancien lien Google unique).
            nav_html = _itinerary_links(p.get("lat"), p.get("lon"), lang)
            # Nom/adresse LOCAUX en écriture d'origine (V2-66) : sous le nom, copiables —
            # à montrer au chauffeur. Rien dans les pays latins (nom local == affiché).
            local_html = _render_poi_local(p, lang)
            # Description : celle du modèle (HTML), sinon le repli factuel équipement
            # (texte à échapper, V2-71b). Rien si ni l'un ni l'autre.
            if desc:
                prose_html = f'<div class="prose">{desc}</div>'
            elif fallback:
                prose_html = f'<div class="prose">{_esc(fallback)}</div>'
            else:
                prose_html = ""
            # V2-96f : fiche SANS emplacement (service en ligne/téléphonique) — ni distance
            # ni « – » (la colonne reste, vide, pour l'alignement), ni itinéraire (lat/lon
            # absents, `repo.guide_pois`). Nom, site et téléphone restent.
            dist_html = ('<div class="dist"></div>' if p.get("no_location")
                         else f'<div class="dist"><b>{_esc(n)}</b><span>{_esc(u)}</span></div>')
            if p.get("no_location"):
                nav_html = ""
            cards.append(
                f'<div class="poi-card"{cuisine_attr} style="border-left-color:{color}">'
                f'{dist_html}'
                f'<div class="poi-body"><h4>{_esc(_poi_display_name(p, lang))}{loc_html}{cuisine_tag}{subtype_tag}</h4>{local_html}{day_html}{comment}'
                f'{prose_html}{hours}{meta_html}{nav_html}</div></div>')
        n = len(lst)
        head = f'<h4 class="cat-title">{cat_name} · {n}</h4>'
        if code in pending:                       # V2-102b : la rubrique se complète
            head += _pending_note(lang)
        group = f'<div class="poi-group" data-cat="{_esc(code)}">{"".join(cards)}</div>'
        # Liste repliée (V2-09) : 4 cartes visibles, le reste sous « Voir les N
        # autres ». Rendu SSR (bouton masqué par défaut : sans JS toutes les cartes
        # restent visibles, dégradation acceptable). Le gabarit `{n}` est réinjecté
        # côté client (le compte change avec le filtre par cuisine des restaurants).
        more = ""
        if n > _POI_VISIBLE:
            tpl = _t(lang, "show_more")
            more = (f'<button class="more-btn" type="button" '
                    f'data-more-tpl="{_esc(tpl)}" data-less="{_esc(_t(lang, "show_less"))}">'
                    f'{_esc(tpl.format(n=n - _POI_VISIBLE))}</button>')
        chips = _render_cuisine_chips(lst, lang) if is_resto else ""
        # Ancre profonde (V2-12) : id = « {onglet}/{code} » → cible des tuiles de
        # la grille (`#autour/{code}`) et lien natif fonctionnel sans JS.
        anchor = f' id="{_esc(tab_hash)}/{_esc(code)}"' if tab_hash else ""
        # Retour aux services (V2-27) : en fin de CHAQUE catégorie de « Autour de
        # vous », un lien d'ancre vers la grille (`#autour`) — chemin de retour
        # visible, fonctionnel même sans JS (l'`id` de la grille est « autour »).
        back = (f'<a class="back-services" href="#{_TAB_HASH["around"]}">'
                f'{_esc(_t(lang, "back_services"))}</a>'
                if tab_hash == _TAB_HASH["around"] else "")
        blocks.append(f'<div class="cat" data-cat="{_esc(code)}"{anchor}>'
                      f'{head}{chips}{group}{more}{back}</div>')
    return "".join(blocks)


# Faits de zone qui méritent une TUILE de service (V2-07 volet 1bis) : un fait de
# zone n'a pas de POI, donc pas de porte d'entrée dans la grille — sans tuile, la
# livraison de repas n'est atteignable qu'en défilant ou en cherchant. La liste
# reste minimale et data-driven (le rendu de l'encart, `_FACT_INLINE`, fait foi de
# la vacuité → aucune tuile sans plateforme, miroir exact de « pas d'encart »).
_SERVICE_FACT_TYPES = ("food_delivery",)


def _service_fact_tiles(sections: list[dict], area_facts: dict,
                        lang: str = "fr") -> list[tuple[str, int, str]]:
    """Tuiles de service adossées à un **fait de zone** (V2-07 volet 1bis).

    Pour chaque section qui déclare un fait de `_SERVICE_FACT_TYPES` **non vide**
    pour la zone, une tuile de MÊME grammaire que les tuiles de catégorie : icône
    du seed (section, ici `bike`), libellé `name_i18n` du template (les 7 langues
    existent déjà via l'overlay — zéro nouvelle clé i18n), compte = nb de
    plateformes. On n'émet la tuile que si l'encart se rendrait (correspondance
    tuiles ↔ blocs 1:1, V2-12) : section virtuelle à fait vide déjà élaguée,
    section masquée absente de `sections`.

    Comportement de la tuile (V2-07 volet 1quater/1quinquies) : `href="#{code}"`
    reste l'**ancre native** (repli sans JS — `scroll-margin-top` décolle la section
    de la barre collante) ; `data-fact="{code}"` demande à `app.js` d'ouvrir le
    MÊME mode filtré que les tuiles de catégorie (`initServiceFacts`), section ciblée
    seule à l'écran + « Retour aux services ». Généricité : tout futur fait de zone
    doté d'une tuile hérite du comportement sans nouveau code.

    Retourne des triplets `(chapitre, rang, html)` : le chapitre regroupe la tuile
    dans le bloc de famille (V2-60, sommaire par familles), le rang l'ordonne dans
    la famille (ordre d'utilité du seed)."""
    tiles: list[tuple[str, int, str]] = []
    for s in sections:
        declared = (s.get("field_schema") or {}).get("area_facts") or []
        for ft in declared:
            if ft not in _SERVICE_FACT_TYPES:
                continue
            render = _FACT_INLINE.get(ft)
            if not render or not render(area_facts.get(ft) or {}, lang):
                continue  # fait absent/vide → pas de tuile (miroir de l'encart)
            code = s.get("code") or ""
            chapter = s.get("chapter", "") or ""
            name = _esc(_section_title(s, lang))   # V2-42 : la tuile suit le titre affiché
            icon = category_icon_svg(ft, s.get("icon"))
            count = len((area_facts.get(ft) or {}).get("platforms") or [])
            color = _esc(_CHAPTER_COLORS.get(chapter, "#0E5A73"))
            tiles.append((chapter, category_rank(ft),
                f'<a class="svc-tile" href="#{_esc(code)}" data-fact="{_esc(code)}" '
                f'style="--svc-accent:{color}" '
                f'aria-label="{name} : {count}">'
                f'<span class="svc-ic">{icon}</span>'
                f'<span class="svc-name">{name}</span>'
                f'<span class="svc-count">{count}</span></a>'))
    return tiles


def _render_service_grid(pois: list[dict], lang: str = "fr",
                         fact_tiles: list[tuple[str, int, str]] | None = None) -> str:
    """Sommaire par familles en tête de « Autour de vous » (V2-12, refondu V2-60).

    La grille plate de V2-12 devient une **table des matières groupée par famille**
    (chapitre) : chaque famille est un bloc titré (libellé de chapitre localisé,
    même intitulé que les puces de filtre) coiffé d'un accent à la **couleur de la
    famille** — la MÊME que les pastilles de la carte (`_CHAPTER_COLORS`, alignée
    sur `poi_categories.map_color`) → cohérence carte ↔ sommaire ↔ sections.

    Les **blocs** paraissent dans l'ordre des familles (`_FAMILY_ORDER` : activités en
    tête — V2-73 —, puis le seed `_CHAPTER_ORDER`) ; à l'intérieur d'une famille, les
    tuiles suivent l'**ordre d'utilité fixe du seed**
    (`poi_icons.category_rank`, identique dans les 7 langues, jamais alphabétique).

    Chaque tuile reste ce qu'elle était (V2-12/V2-07) : une grande icône du seed,
    le nom localisé, le compte, et surtout **la même ancre/comportement** — lien
    `#autour/{code}` (`data-cat`) pour une catégorie, `#{code}` (`data-fact`) pour
    une section de fait de zone. app.js filtre PUIS positionne exactement comme
    avant ; sans JS, l'ancre native défile au bloc. `fact_tiles` = triplets
    `(chapitre, rang, html)` déjà rendus (V2-07 volet 1bis).

    Aucune tuile si aucun POI ni fait (repli : rien, la carte/les listes suffisent)."""
    if not pois and not fact_tiles:
        return ""
    groups: dict[str, list[dict]] = {}
    for p in pois:
        groups.setdefault(p["category_code"], []).append(p)
    # (chapitre, rang, html) pour TOUTES les tuiles — catégories ET faits de zone.
    entries: list[tuple[str, int, str]] = list(fact_tiles or [])
    for code, lst in groups.items():
        chapter = lst[0].get("chapter", "") or ""
        name = _esc(_seed_label(lang, _i18n_mod.poi_category_key(code),
                                lst[0].get("category_name"), code))
        icon = category_icon_svg(code, lst[0].get("category_icon"))
        count = len(lst)
        color = _esc(lst[0].get("map_color") or "#0E5A73")
        entries.append((chapter, category_rank(code),
            f'<a class="svc-tile" href="#{_TAB_HASH["around"]}/{_esc(code)}" '
            f'data-cat="{_esc(code)}" style="--svc-accent:{color}" '
            f'aria-label="{name} : {count}">'
            f'<span class="svc-ic">{icon}</span>'
            f'<span class="svc-name">{name}</span>'
            f'<span class="svc-count">{count}</span></a>'))
    # Regroupement par famille, dans l'ordre des sections (_CHAPTER_ORDER en tête,
    # tout chapitre hors registre — improbable — en fin, jamais perdu).
    by_ch: dict[str, list[tuple[int, str]]] = {}
    for chapter, rank, html in entries:
        by_ch.setdefault(chapter, []).append((rank, html))
    order = [c for c in _FAMILY_ORDER if c in by_ch]
    order += [c for c in by_ch if c not in _FAMILY_ORDER]
    blocks: list[str] = []
    for chapter in order:
        tiles = [html for _, html in sorted(by_ch[chapter], key=lambda rh: rh[0])]
        if chapter == _ACT_CHAPTER:            # famille activités (V2-73), hors seed
            title = _esc(_t7(lang, "activities_title"))
        else:
            title = _esc(_seed_label(lang, _i18n_mod.chapter_tab_key(chapter, "around"),
                                     _CHAPTER_TAB_NAMES.get((chapter, "around")),
                                     _chapter_name(chapter, lang)))
        color = _esc(_CHAPTER_COLORS.get(chapter, "#0E5A73"))
        blocks.append(
            f'<section class="svc-group" style="--fam:{color}">'
            f'<h3 class="svc-group-title">{title}</h3>'
            f'<div class="svc-grid">{"".join(tiles)}</div></section>')
    # id = « autour » (V2-27) porté par le CONTENEUR : cible du retour aux services
    # (les liens `#autour` défilent nativement jusqu'au sommaire) ; le hash reste
    # propre (`#autour`, l'onglet), historique cohérent.
    return (f'<nav class="svc-toc" id="{_TAB_HASH["around"]}" '
            f'aria-label="{_esc(_t(lang, "services_grid"))}">'
            f'{"".join(blocks)}</nav>')


def _render_cuisine_chips(restaurants: list[dict], lang: str) -> str:
    """Puces de filtre par cuisine (M-16), dérivées des valeurs réellement
    présentes. Libellés localisés (dictionnaire) avec repli sur la valeur brute.
    Aucune puce si moins de deux cuisines distinctes (le filtre n'aurait pas de
    sens)."""
    values = sorted({(p.get("cuisine") or "").strip().lower()
                     for p in restaurants if (p.get("cuisine") or "").strip()},
                    key=lambda v: _cuisine_label(v, lang).lower())
    if len(values) < 2:
        return ""
    chips = [f'<button class="cchip on" data-cuisine="">{_esc(_t(lang, "all"))}</button>']
    for v in values:
        chips.append(f'<button class="cchip" data-cuisine="{_esc(v)}">'
                     f'{_esc(_cuisine_label(v, lang))}</button>')
    return (f'<div class="cuisines" data-cat="restaurant" '
            f'aria-label="{_esc(_t(lang, "cuisine_filter"))}">{"".join(chips)}</div>')


# ── Numéros d'urgence : libellés STRUCTURELS i18n (V2-51) ─────────────────────
#
# Défaut (guide TEST-V47, bascule FR→ES) : les libellés de la carte urgences restaient
# en français quelle que soit la langue — ils étaient stockés en TEXTE dans area_facts
# (langue source), hors circuit de traduction. Correctif : chaque numéro porte un RÔLE
# dans un ensemble FERMÉ (généré par le pipeline, V2-51) ; les libellés d'AFFICHAGE
# sortent du stockage et vivent ici, dans les 7 langues. Un fait ANCIEN ne porte qu'un
# `label` texte → mappé au rôle par `_LABEL_TO_ROLE` À L'AFFICHAGE (reprise, aucune
# migration) ; un rôle/label non reconnu s'affiche tel quel (dégradation douce, jamais
# de carte vide). Les VALEURS (numéros) ne dépendent JAMAIS de la langue.
_EMERGENCY_LABELS: dict[str, dict[str, str]] = {
    "eu_emergency": {"fr": "Urgences européennes", "en": "European emergency",
                     "es": "Emergencias (UE)", "it": "Emergenze (UE)",
                     "de": "Euro-Notruf", "nl": "Europees noodnummer",
                     "sq": "Urgjenca (BE)"},
    "national_police": {"fr": "Police nationale", "en": "National police",
                        "es": "Policía Nacional", "it": "Polizia nazionale",
                        "de": "Nationale Polizei", "nl": "Nationale politie",
                        "sq": "Policia kombëtare"},
    "municipal_police": {"fr": "Police municipale", "en": "Local police",
                         "es": "Policía Local", "it": "Polizia municipale",
                         "de": "Stadtpolizei", "nl": "Gemeentepolitie",
                         "sq": "Policia bashkiake"},
    "fire": {"fr": "Pompiers", "en": "Fire brigade", "es": "Bomberos",
             "it": "Vigili del fuoco", "de": "Feuerwehr", "nl": "Brandweer",
             "sq": "Zjarrfikësit"},
    "medical": {"fr": "Urgences médicales", "en": "Medical emergency",
                "es": "Urgencias médicas", "it": "Emergenza medica",
                "de": "Rettungsdienst", "nl": "Medische hulp",
                "sq": "Ndihma mjekësore"},
    # V2-51c : rôles complétés d'après l'inventaire réel du parc (CH/ES/NL).
    "gendarmerie": {"fr": "Garde civile", "en": "Civil Guard", "es": "Guardia Civil",
                    "it": "Guardia Civil", "de": "Guardia Civil", "nl": "Guardia Civil",
                    "sq": "Garda Civile"},
    "police": {"fr": "Police", "en": "Police", "es": "Policía", "it": "Polizia",
               "de": "Polizei", "nl": "Politie", "sq": "Policia"},
    "police_nonemergency": {"fr": "Police (non-urgence)", "en": "Police (non-emergency)",
                            "es": "Policía (no urgente)", "it": "Polizia (non urgente)",
                            "de": "Polizei (kein Notfall)", "nl": "Politie (geen spoed)",
                            "sq": "Policia (jo urgjente)"},
    "doctor_on_call": {"fr": "Médecin de garde", "en": "On-call doctor",
                       "es": "Médico de guardia", "it": "Medico di guardia",
                       "de": "Ärztlicher Notdienst", "nl": "Huisartsenpost",
                       "sq": "Mjeku i gatshëm"},
    "poison_control": {"fr": "Centre antipoison", "en": "Poison control",
                       "es": "Toxicología", "it": "Centro antiveleni",
                       "de": "Vergiftungsnotruf", "nl": "Vergiftigingencentrum",
                       "sq": "Qendra e helmimeve"},
    "air_rescue": {"fr": "Secours aérien", "en": "Air rescue", "es": "Rescate aéreo",
                   "it": "Soccorso aereo", "de": "Luftrettung",
                   "nl": "Luchtreddingsdienst", "sq": "Shpëtimi ajror"},
}

# Reprise des faits ANCIENS (label texte → rôle) par FAMILLES de mots-clés multilingues
# (V2-51b : « SAMU / Urgences médicales » composé ; V2-51c : inventaire réel du parc,
# 6 rôles de plus). Ordre = PLUS SPÉCIFIQUE D'ABORD, la première phrase trouvée dans le
# libellé normalisé gagne → il FAUT que « rega » (air_rescue) précède un « sauvetage »
# générique, que « non urgence » (police_nonemergency) précède « police », que la police
# NOMMÉE (municipale/nationale/garde civile) précède la police GÉNÉRIQUE. Aucune
# correspondance → pas de rôle → label stocké tel quel (dégradation douce).
_ROLE_PHRASES: list[tuple[str, str]] = [
    # Secours aérien (Rega) — avant tout « sauvetage » générique.
    ("rega", "air_rescue"), ("sauvetage aerien", "air_rescue"),
    ("secours aerien", "air_rescue"), ("air rescue", "air_rescue"),
    ("rescate aereo", "air_rescue"), ("soccorso aereo", "air_rescue"),
    ("luftrettung", "air_rescue"), ("luchtredding", "air_rescue"),
    # Toxicologie / antipoison.
    ("toxicolog", "poison_control"), ("antipoison", "poison_control"),
    ("anti poison", "poison_control"), ("poison control", "poison_control"),
    ("antiveleni", "poison_control"), ("vergiftung", "poison_control"),
    ("vergiftigingen", "poison_control"), ("helmim", "poison_control"),
    # Urgence européenne combinée (« Urgences (police, pompiers, SAMU) ») — avant samu.
    ("urgences police pompiers", "eu_emergency"),
    ("urgences europ", "eu_emergency"), ("urgence europ", "eu_emergency"),
    ("emergencias ue", "eu_emergency"), ("european emergency", "eu_emergency"),
    ("euro notruf", "eu_emergency"), ("numero d urgence europ", "eu_emergency"),
    # Police NON-URGENTE — avant tout « police ».
    ("non urgence", "police_nonemergency"), ("non emergency", "police_nonemergency"),
    ("no urgente", "police_nonemergency"), ("non urgente", "police_nonemergency"),
    ("geen spoed", "police_nonemergency"), ("kein notfall", "police_nonemergency"),
    ("jo urgjente", "police_nonemergency"),
    # Médecin / garde médicale — avant le medical générique.
    ("medecin de garde", "doctor_on_call"), ("garde medicale", "doctor_on_call"),
    ("medisite", "doctor_on_call"), ("medico de guardia", "doctor_on_call"),
    ("medico di guardia", "doctor_on_call"), ("on call doctor", "doctor_on_call"),
    ("arztlicher", "doctor_on_call"), ("bereitschaftsdienst", "doctor_on_call"),
    ("notdienst", "doctor_on_call"), ("huisartsenpost", "doctor_on_call"),
    ("mjeku i gatshem", "doctor_on_call"),
    # Urgences médicales (SAMU, ambulance…) — le rôle medical absorbe ces variantes.
    ("samu", "medical"), ("urgences medicales", "medical"),
    ("urgencias medicas", "medical"), ("emergencias medicas", "medical"),
    ("emergenza medica", "medical"), ("ambulanc", "medical"), ("ambulanz", "medical"),
    ("medical emergency", "medical"), ("rettungsdienst", "medical"),
    ("medische hulp", "medical"), ("ndihma mjekesore", "medical"),
    # Police NOMMÉE (municipale / locale, puis nationale) — avant la police générique.
    ("police municipale", "municipal_police"), ("police locale", "municipal_police"),
    ("policia local", "municipal_police"), ("policia municipal", "municipal_police"),
    ("local police", "municipal_police"), ("stadtpolizei", "municipal_police"),
    ("gemeentepolitie", "municipal_police"), ("polizia municipale", "municipal_police"),
    ("policia bashkiake", "municipal_police"),
    ("police nationale", "national_police"), ("policia nacional", "national_police"),
    ("national police", "national_police"), ("nationale polizei", "national_police"),
    ("nationale politie", "national_police"), ("polizia nazionale", "national_police"),
    ("policia kombetare", "national_police"),
    # Gendarmerie (Garde civile / Guardia Civil).
    ("garde civile", "gendarmerie"), ("guardia civil", "gendarmerie"),
    ("civil guard", "gendarmerie"), ("garda civile", "gendarmerie"),
    # Pompiers.
    ("pompiers", "fire"), ("bomberos", "fire"), ("vigili del fuoco", "fire"),
    ("fire brigade", "fire"), ("feuerwehr", "fire"), ("brandweer", "fire"),
    ("zjarrfikes", "fire"),
    # Police GÉNÉRIQUE (117 suisse) — EN DERNIER : ne joue que si aucune police nommée
    # n'a matché (ne JAMAIS forcer un « Police » nu en « nationale »).
    ("police", "police"), ("policia", "police"), ("polizia", "police"),
    ("polizei", "police"), ("politie", "police"),
]


def _role_from_label(stored: str) -> str:
    """Rôle déduit d'un libellé ANCIEN par sous-chaîne (V2-51b). "" si rien."""
    norm = _norm_label(stored)
    for phrase, role in _ROLE_PHRASES:
        if phrase in norm:
            return role
    return ""


def _emergency_label(item: dict, lang: str) -> str:
    """Libellé d'affichage d'un numéro d'urgence dans `lang` (V2-51). Priorité : rôle
    STRUCTUREL (`role`) → dictionnaire 7 langues (repli fr) ; sinon reprise du `label`
    texte ancien par sous-chaîne (`_role_from_label`) ; sinon le `label` stocké tel quel
    (dégradation douce). Renvoie "" si vraiment rien (l'appelant gère)."""
    role = (item.get("role") or "").strip().lower()
    stored = (item.get("label") or "").strip()
    if role not in _EMERGENCY_LABELS:
        role = _role_from_label(stored)
    if role in _EMERGENCY_LABELS:
        loc = _EMERGENCY_LABELS[role]
        return loc.get(lang) or loc["fr"]
    return stored


def _norm_label(s: str) -> str:
    """Normalisation casse/accents/ponctuation pour la reprise des libellés anciens."""
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^a-z0-9\s]", " ", s.lower()).split())


# Suffixe de dédup opérateur FIGÉ EN BASE (V2-47, français) — on le retire au rendu et on
# rend l'équivalent LOCALISÉ (V2-51b). Couvre les POI existants ; les nouveaux stockent le
# nom nu + le marqueur `nearest_of_network`.
_NEAREST_SUFFIX_RE = re.compile(r"\s*\(\s*station la plus proche\s*\)\s*$", re.IGNORECASE)


def _category_label(p: dict, lang: str) -> str:
    """Libellé de la catégorie d'une fiche dans la langue du guide (overlay compris)."""
    code = p.get("category_code") or ""
    return _seed_label(lang, _i18n_mod.poi_category_key(code), p.get("category_name"), code)


def prepare_display_pois(pois: list[dict], prop: dict, lang: str) -> list[dict]:
    """V2-98 — passe UNIQUE de qualité du contenu avant tout affichage du guide (SSR,
    `/data`, carte, recherche) : `content_rules.prepare_guide_pois` avec le pays, la
    nature (guide voyageur) et le libellé de catégorie du guide. Rien n'est écrit."""
    return _content_rules.prepare_guide_pois(
        pois, country_code=prop.get("country_code"),
        guest_guide=bool(prop.get("guest_guide")),
        label_for=lambda p: _category_label(p, lang), prop=prop)


def _poi_display_name(p: dict, lang: str) -> str:
    """Nom d'affichage d'un POI (V2-51b) : si c'est le survivant d'un réseau (marqueur
    `nearest_of_network` OU ancien nom portant le suffixe français figé), on affiche le
    nom NU + le suffixe « station la plus proche » LOCALISÉ. Sinon le nom tel quel.

    V2-68 pièce 5 : quand le nom principal est en écriture NON latine et qu'un nom LATIN
    lisible existe (`name_latin`), on l'affiche EN PREMIER (le voyageur ne peut ni lire ni
    prononcer みんなのぱんや) ; l'original passe en 2e ligne (`_render_poi_local`)."""
    name = _name_pair(p)[0]
    # V2-98 : nom peu parlant (« Pharmacy », « Dehesa de Campoamor » pour un tabac) →
    # libellé de catégorie dans la langue du guide (`content_rules.clear_kind`, posé par
    # `prepare_display_pois`). Le champ `name` n'est jamais modifié.
    if p.get("clear_kind"):
        name = _content_rules.apply_clear_kind(name, p["clear_kind"],
                                               _category_label(p, lang))
    nu = _NEAREST_SUFFIX_RE.sub("", name).strip()
    is_network = bool(p.get("nearest_of_network")) or nu != name
    if is_network and nu:
        return f"{nu} ({_t7(lang, 'nearest_of_network')})"
    return name


# ── Barre d'urgences (numéros prioritaires, tel:) ────────────────────────────

def _render_sos(area_facts: dict, big: bool = False, lang: str = "fr") -> str:
    """Barre d'urgences tactile (numéros prioritaires, `tel:`). En version
    compacte, elle reste en tête des TROIS onglets (§V2-09 : vital, ne se range
    pas) ; en version `big`, elle ouvre l'onglet « Urgences ». Libellés localisés
    par rôle (V2-51) ; les numéros ne dépendent jamais de la langue."""
    items = ((area_facts.get("emergency_numbers") or {}).get("items") or [])[:4]
    if not items:
        return ""
    cells: list[str] = []
    for it in items:
        num = str(it.get("number", ""))
        cells.append(f'<a class="sos-item" href="tel:{_tel(num)}">'
                     f'<span class="num">{_esc(num)}</span>'
                     f'<span class="lbl">{_esc(_emergency_label(it, lang))}</span></a>')
    cls = "sos sos-lg" if big else "sos"
    return f'<div class="{cls}">{"".join(cells)}</div>'


# ── Faits locaux (area_facts) rendus à leur place (M-17) ─────────────────────
# Chaque area_fact est rendu DANS la section qui le déclare (field_schema.
# area_facts) — waste_rules → C_trash, noise_rules → B_house_rules — sous les
# champs du propriétaire, dans un encart sobre. Seuls les numéros utiles restent
# regroupés dans un bloc de fin de guide (ils ne relèvent d'aucune section
# éditée par le propriétaire). Le contenu est généré en français par le pipeline ;
# seuls les intitulés de rubrique sont localisés (traduction du contenu : V2).

def _fact_waste(waste: dict, lang: str) -> str:
    """Encart « tri des déchets » (couleurs de conteneurs) rendu dans C_trash."""
    if not waste:
        return ""
    containers = "".join(
        f'<li><b>{_esc(c.get("color_or_type", ""))}</b> — {_esc(c.get("accepts", ""))}</li>'
        for c in (waste.get("containers") or []))
    return (f'<div class="facts"><b class="tt">{_t(lang, "waste")}</b>'
            f'<p>{_esc(waste.get("summary", ""))}</p>'
            f'{f"<ul>{containers}</ul>" if containers else ""}</div>')


def _fact_noise(noise: dict, lang: str) -> str:
    """Encart « tranquillité du voisinage » (heures de silence) → B_house_rules."""
    if not noise:
        return ""
    quiet = noise.get("quiet_hours")
    return (f'<div class="facts"><b class="tt">{_t(lang, "noise")}</b>'
            f'<p>{_esc(noise.get("summary", ""))}</p>'
            f'{f"<span class=quiet>🌙 {_esc(quiet)}</span>" if quiet else ""}</div>')


# Icône « lien externe » (V2-07 volet 1ter) : dit au voyageur que la pilule ouvre
# le site de la plateforme. Décorative (aria-hidden ; le nom de marque porte le
# sens) → aucune clé i18n. `currentColor` + taille en attributs → zéro CSS neuf.
_EXT_LINK_ICON = (
    '<svg viewBox="0 0 24 24" width="11" height="11" fill="none" '
    'stroke="currentColor" stroke-width="2.2" stroke-linecap="round" '
    'stroke-linejoin="round" aria-hidden="true" '
    'style="margin-left:5px;vertical-align:-1px">'
    '<path d="M14 5h5v5"/><path d="M19 5l-8 8"/>'
    '<path d="M18 14v4a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4"/></svg>')


def _fact_food_delivery(fd: dict, lang: str) -> str:
    """Encart « livraison de repas » → section E_food_delivery (V2-07 volet 1).
    Les plateformes actives dans la zone sous leur marque locale — NOMS NEUTRES
    (jamais traduits). Chacune est un **bouton-pilule** dans la grammaire des
    cartes de lieux (classe `.route-link`, comme Google Maps/Waze/Plans, V2-24) :
    une pilule qui OUVRE le site de la plateforme, l'icône de lien externe portant
    l'affordance (V2-07 volet 1ter — zéro clé i18n). Une plateforme sans URL valide
    reste une pilule INERTE (pas d'icône, rien à ouvrir). Prose minimale (`note`).
    Rien à afficher si aucune plateforme (liste vide = résultat valide)."""
    if not fd:
        return ""
    items: list[str] = []
    for p in (fd.get("platforms") or []):
        name = _esc((p.get("name") or "").strip())
        if not name:
            continue
        url = (p.get("url") or "").strip()
        if url.lower().startswith(("http://", "https://")):
            items.append(f'<a class="route-link" href="{_esc(url)}" target="_blank" '
                         f'rel="noopener nofollow">{name}{_EXT_LINK_ICON}</a>')
        else:
            items.append(f'<span class="route-link">{name}</span>')
    if not items:
        return ""
    note = (fd.get("note") or "").strip()
    note_html = f'<p class="fnote">{_esc(note)}</p>' if note else ""
    return (f'<div class="facts food-delivery">'
            f'<div class="poi-nav">{"".join(items)}</div>{note_html}</div>')


def _link_domain(url: str) -> str | None:
    """Domaine LISIBLE d'une URL (« medoc-tourisme.com »), sans schéma ni « www. » —
    libellé sobre et informatif du lien de preuve (V2-71c). None si l'URL n'est pas http(s)."""
    m = re.match(r"https?://([^/]+)", (url or "").strip(), re.I)
    if not m:
        return None
    host = m.group(1).lower().split(":")[0]
    return host[4:] if host.startswith("www.") else (host or None)


def _activities_items(act: dict) -> list[dict]:
    """Activités valides d'un fait de zone (nom non vide) — source unique des trois
    consommateurs (chapitre, tuile, carte) → compteurs et présence toujours alignés."""
    return [a for a in (act.get("activities") or [])
            if isinstance(a, dict) and (a.get("activity") or "").strip()]


def _activity_card(a: dict, lang: str, color: str) -> str:
    """Carte d'une activité (V2-73) : intitulé, lieu · saison, lien de preuve VISIBLE
    (libellé = domaine, ex. « medoc-tourisme.com », sinon « En savoir plus » 7 langues,
    V2-71c). Barre latérale à la couleur de la famille activités."""
    name = _esc((a.get("activity") or "").strip())
    where = (a.get("where") or "").strip()
    season = (a.get("season") or "").strip()
    detail = " · ".join(x for x in [where, season] if x)
    parts = [f"<h4>{name}</h4>"]
    if detail:
        parts.append(f'<p class="act-where">{_esc(detail)}</p>')
    url = (a.get("source_url") or "").strip()
    if url.lower().startswith(("http://", "https://")):
        label = _link_domain(url) or _t7(lang, "learn_more")   # domaine ou repli 7 langues
        parts.append(f'<a class="route-link" href="{_esc(url)}" target="_blank" '
                     f'rel="noopener nofollow">{_esc(label)}{_EXT_LINK_ICON}</a>')
    return f'<div class="act-card" style="border-left-color:{color}">{"".join(parts)}</div>'


def _render_activities_chapter(act: dict, lang: str) -> str:
    """« Activités du secteur » PROMUE en vrai chapitre de l'onglet « Autour » (V2-73) :
    titre au même niveau que « Commerces & services », cartes par activité (plus une liste
    à puces), sa couleur de famille propre. Structure `.chapter[data-chapter=ACT] > .cat
    [data-cat=activities]` → le mode filtré (tuile du sommaire) et le retour aux services
    réutilisent la MÊME mécanique que les catégories de POI, sans code neuf. Rien si vide."""
    items = _activities_items(act)
    if not items:
        return ""
    color = _CHAPTER_COLORS[_ACT_CHAPTER]
    title = _esc(_t7(lang, "activities_title"))
    cards = "".join(_activity_card(a, lang, _esc(color)) for a in items)
    group = (f'<div class="cat" data-cat="{_ACT_CATEGORY}" '
             f'id="{_TAB_HASH["around"]}/{_ACT_CATEGORY}">'
             f'<div class="poi-group" data-cat="{_ACT_CATEGORY}">{cards}</div>'
             f'<a class="back-services" href="#{_TAB_HASH["around"]}">'
             f'{_esc(_t(lang, "back_services"))}</a></div>')
    return (f'<section class="chapter" data-chapter="{_ACT_CHAPTER}">'
            f'<h2>{title}</h2>'
            f'<div class="chapline" style="background:{color}"></div>'
            f'{group}</section>')


def _activities_tile(act: dict, lang: str) -> tuple[str, int, str] | None:
    """Tuile « Activités » du sommaire (V2-73) : famille propre (`_ACT_CHAPTER`, rang 0 →
    placée en TÊTE de l'ordre des familles), couleur propre, compteur. Ouvre le même mode
    filtré que les tuiles de catégorie (`data-cat=activities`). None si aucune activité."""
    items = _activities_items(act)
    if not items:
        return None
    color = _esc(_CHAPTER_COLORS[_ACT_CHAPTER])
    name = _esc(_t7(lang, "activities_title"))
    count = len(items)
    icon = category_icon_svg(_ACT_CATEGORY, None)
    return (_ACT_CHAPTER, 0,
            f'<a class="svc-tile" href="#{_TAB_HASH["around"]}/{_ACT_CATEGORY}" '
            f'data-cat="{_ACT_CATEGORY}" style="--svc-accent:{color}" '
            f'aria-label="{name} : {count}">'
            f'<span class="svc-ic">{icon}</span>'
            f'<span class="svc-name">{name}</span>'
            f'<span class="svc-count">{count}</span></a>')


def _geocode_credit(pois: list[dict], area_facts: dict) -> str:
    """Mention de la source d'un géocodage de second recours (V2-116) — « CC-BY 4.0
    scne.es » pour CartoCiudad —, ajoutée au pied du guide là où il crédite déjà ses
    données (« données OpenStreetMap »), SEULEMENT si une position affichée en vient.
    Chaîne d'attribution, jamais traduite (comme « © OpenStreetMap ») ; guide sans telle
    position : rien n'est ajouté, rendu identique à l'octet."""
    marks = {p.get("geocode_attribution") for p in pois or [] if p.get("geocode_attribution")}
    for a in _activities_items((area_facts or {}).get("activities") or {}):
        g = a.get("geocode") if a.get("lat") is not None else None
        if isinstance(g, dict) and g.get("attribution"):
            marks.add(g["attribution"])
    return "".join(f" · {_esc(m)}" for m in sorted(marks))


def _activities_map_points(act: dict) -> list[dict]:
    """Activités PLAÇABLES (lat/lon posés par le pipeline, cascade stricte V2-73) pour la
    carte « Autour » : marqueur distinct + popup (intitulé, saison, lien de source). Une
    activité non plaçable n'apparaît pas ici (elle reste dans la liste sans marqueur).
    `exact` (V2-73g) = position d'un POI apparié (exacte → pas de cercle d'approximation) ;
    `poi_cat` = catégorie de ce POI (lien « voir dans le guide »)."""
    pts: list[dict] = []
    for a in _activities_items(act):
        lat, lon = a.get("lat"), a.get("lon")
        if lat is None or lon is None:
            continue
        pts.append({"name": (a.get("activity") or "").strip(), "lat": lat, "lon": lon,
                    "season": (a.get("season") or "").strip(),
                    "where": (a.get("where") or "").strip(),
                    "source_url": (a.get("source_url") or "").strip(),
                    "exact": bool(a.get("exact")),
                    "poi_cat": (a.get("poi_cat") or "").strip() or None})
    return pts


# Renderers d'encart par type de fait, adossés à une section (M-17). Les
# `emergency_numbers` n'y figurent PAS : ils restent dans le bloc de fin de guide.
_FACT_INLINE = {"waste_rules": _fact_waste, "noise_rules": _fact_noise,
                "food_delivery": _fact_food_delivery}


def _render_section_facts(area_facts_declared: list, area_facts: dict,
                          lang: str) -> str:
    """Encarts des area_facts déclarés par une section (M-17), dans l'ordre du
    field_schema. `emergency_numbers` est ignoré ici (bloc de fin de guide)."""
    out: list[str] = []
    for key in area_facts_declared or []:
        render = _FACT_INLINE.get(key)
        if render:
            html_ = render(area_facts.get(key) or {}, lang)
            if html_:
                out.append(html_)
    return "".join(out)


def _prune_virtual_sections(sections: list[dict], area_facts: dict,
                            lang: str = "fr") -> list[dict]:
    """Retire les sections **virtuelles** (sans ligne `property_sections`,
    `virtual=TRUE`) qui ne produiraient qu'une coquille vide (V2-07 volet 1bis).

    Une section virtuelle n'a ni contenu, ni body, ni média : son seul contenu
    possible est l'encart d'un fait de zone déclaré. On la garde donc **seulement
    si** au moins un de ses faits déclarés se résout **non vide** pour la zone
    (`_render_section_facts` ≠ "") — sinon le guide gagnerait une coquille (titre
    nu). Les sections **réelles** (le propriétaire les a enregistrées, `virtual`
    absent/faux) ne sont JAMAIS retirées : leur visibilité est son choix.

    La vacuité d'un fait est jugée **par type** (liste de plateformes vide, etc.)
    via `_FACT_INLINE` — une seule source de vérité, jamais dupliquée en SQL."""
    return [s for s in sections
            if not s.get("virtual")
            or _render_section_facts((s.get("field_schema") or {}).get("area_facts"),
                                     area_facts, lang)]


def _render_numbers(area_facts: dict, chapter_color: str, lang: str = "fr") -> str:
    """Bloc de fin de guide (M-17) : UNIQUEMENT la liste complète des numéros
    utiles. Les autres faits (tri, bruit) sont désormais dans leur section."""
    emerg = area_facts.get("emergency_numbers")
    if not emerg or not emerg.get("items"):
        return ""
    nums = "".join(f'<li><b>{_esc(str(i.get("number", "")))}</b> — '
                   f'{_esc(_emergency_label(i, lang))}</li>'
                   for i in emerg["items"])
    notes = emerg.get("notes")
    card = (f'<div class="facts"><b class="tt">{_t(lang, "numbers")}</b>'
            f'<ul>{nums}</ul>{f"<p class=fnote>{_esc(notes)}</p>" if notes else ""}</div>')
    return (f'<section class="chapter"><h2>{_t(lang, "good_to_know")}</h2>'
            f'<div class="chapline" style="background:{chapter_color}"></div>'
            f'{card}</section>')


# ── Sélecteur de langue (M-09) : liens ?lang=xx, rendu côté serveur ──────────

def _render_langs(default_lang: str, published_langs: list[str],
                  current_lang: str, lang_names: dict | None = None) -> str:
    """Sélecteur de langue : la langue source + les langues publiées, MAIS bornées
    au registre des langues (V2-21a) — `lang_names` (code→nom natif) est la carte
    des langues publiées du produit. Une langue absente du registre n'apparaît
    jamais, même si elle reste dans `published_langs` du logement. Chaque entrée
    est un lien `?lang=xx` (rendu serveur) ; l'app mémorise le choix (localStorage)
    et détecte `navigator.language` au premier chargement à partir de ces liens."""
    names = lang_names or {}
    # La langue source est toujours offerte ; les autres seulement si publiées ET
    # dans le registre (clés de `names`).
    langs = [default_lang] + [l for l in (published_langs or [])
                              if l != default_lang and l in names]
    if len(langs) <= 1:
        return ""  # une seule langue → pas de sélecteur
    btns = []
    for l in langs:
        active = " on" if l == current_lang else ""
        aria = ' aria-current="true"' if l == current_lang else ""
        href = "?lang=" + _esc(l) if l != default_lang else "?lang=" + _esc(default_lang)
        label = names.get(l) or _LANG_LABELS.get(l, l.upper())
        btns.append(f'<a class="lang{active}" href="{href}" data-lang="{_esc(l)}"{aria} '
                    f'title="{_esc(label)}">{_esc(l.upper())}</a>')
    return f'<div class="langs" aria-label="{_t(current_lang, "lang")}">{"".join(btns)}</div>'


# ── Page complète ────────────────────────────────────────────────────────────

def _chapter_name(ch: str, lang: str) -> str:
    """Nom localisé d'un chapitre. Overlay des langues supplémentaires (V2-21a)
    d'abord, puis le code (FR/EN/ES), puis le repli français."""
    return (_i18n_mod.overlaid(_i18n_mod.chapter_key(ch))
            or _CHAPTER_NAMES.get(lang, {}).get(ch)
            or _CHAPTER_NAMES["fr"].get(ch, ch))


def slugify(name: str | None, maxlen: int = 60) -> str:
    """Fragment lisible et sûr pour l'URL de partage (M-25) : « Villa Mar Azul »
    → « villa-mar-azul ». **Décoratif** : seul le token final fait foi côté
    serveur (le slug est ignoré à la lecture)."""
    ascii_name = (unicodedata.normalize("NFKD", name or "")
                  .encode("ascii", "ignore").decode())
    s = re.sub(r"[^A-Za-z0-9]+", "-", ascii_name).strip("-").lower()
    return (s[:maxlen].strip("-")) or "guide"


def share_path(name: str | None, token: str) -> str:
    """Chemin de partage élégant `/g/{slug}-{token}` (M-25). L'ancien lien nu
    `/g/{token}` reste valide à jamais (le slug est décoratif)."""
    slug = slugify(name)
    return f"/g/{slug}-{token}"


def _og_tags(*, title: str, desc: str, url: str, image: str | None,
             locale: str) -> str:
    """Balises Open Graph + Twitter Card (M-25) : vignette de partage dans
    WhatsApp/iMessage/e-mail. `noindex` est conservé par ailleurs (§8)."""
    tags = [
        '<meta property="og:type" content="website">',
        '<meta property="og:site_name" content="Holaguia">',
        f'<meta property="og:title" content="{_esc(title)}">',
        f'<meta property="og:description" content="{_esc(desc)}">',
        f'<meta property="og:locale" content="{_esc(locale)}">',
        f'<meta name="twitter:title" content="{_esc(title)}">',
        f'<meta name="twitter:description" content="{_esc(desc)}">',
    ]
    if url:
        tags.append(f'<meta property="og:url" content="{_esc(url)}">')
    if image:
        tags.append(f'<meta property="og:image" content="{_esc(image)}">')
        tags.append(f'<meta property="og:image:alt" content="{_esc(title)}">')
        tags.append(f'<meta name="twitter:image" content="{_esc(image)}">')
        tags.append('<meta name="twitter:card" content="summary_large_image">')
    else:
        tags.append('<meta name="twitter:card" content="summary">')
    return "\n".join(tags)


def _watermark_html(lang: str) -> str:
    """Pied de page discret « Créé avec Holaguia » du plan gratuit (V2-05a).
    Simple lien vers holaguia.com — aucun appel externe (invariant 4)."""
    return (f'<div class="watermark">'
            f'<a href="https://holaguia.com" target="_blank" rel="noopener">'
            f'{_esc(_t(lang, "watermark"))}</a></div>')


def _country_name(cc: str, lang: str) -> str:
    """Nom du pays dans `lang` (Babel/CLDR — l'équivalent des jours V2-33 pour les
    territoires). Repli sur le code si Babel/la locale/le territoire manque."""
    if not cc:
        return ""
    if _BabelLocale is not None:
        try:
            name = _BabelLocale.parse(lang).territories.get(cc)
            if name:
                return name
        except Exception:  # noqa: BLE001 — locale inconnue → repli
            pass
    return cc


def _flag_emoji(cc: str) -> str:
    """Drapeau (indicateurs régionaux Unicode) depuis un code pays ISO 3166-1 alpha-2."""
    cc = (cc or "").upper()
    if len(cc) != 2 or not cc.isalpha():
        return ""
    return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in cc)


def _situation_line(prop: dict, lang: str) -> str:
    """Ligne de SITUATION d'un guide voyageur (V2-59) : « <région>, <pays> <drapeau> »
    — le titre porte déjà la commune. Région absente → « <pays> <drapeau> » (dégradation
    propre). Source : région/pays DÉJÀ en base (aucun appel nouveau). 7 langues (le pays
    par Babel ; séparateurs neutres)."""
    cc = (prop.get("country_code") or "").upper()
    country = _country_name(cc, lang)
    region = (prop.get("region") or "").strip()
    line = ", ".join(x for x in (region, country) if x)
    flag = _flag_emoji(cc)
    return (line + " " + flag).strip() if flag else line



def _holaquetal_link(base: str, city: str | None) -> str:
    """Lien du pont Holaquetal Immo (V2-54 C) avec suivi utm + commune."""
    sep = "&" if "?" in base else "?"
    q = _url.urlencode({"utm_source": "holaguia", "commune": city or ""})
    return f"{base}{sep}{q}"


def _guest_footer_blocks(lang: str, city: str | None, base_url: str,
                         holaquetal_url: str) -> str:
    """Deux pieds RÉSERVÉS au guide voyageur (V2-54 Mission C) : acquisition B2B (l'hôte
    peut offrir mieux) + pont Holaquetal (chercher un logement dans le secteur). 7 langues
    (_t7). Styles INLINE → SSR seul, aucun bump SW. Le pont n'apparaît que si l'URL est
    configurée (jamais de lien mort)."""
    box = ('margin:16px 0 0;padding:14px 16px;border:1px solid rgba(14,90,115,.18);'
           'border-radius:10px;background:rgba(14,90,115,.04)')
    link = 'color:var(--sea,#0E5A73);font-weight:600;text-decoration:none'
    owner_url = (base_url or "https://holaguia.com").rstrip("/") + "/"
    blocks = [
        f'<section class="guest-cta" style="{box}">'
        f'<p style="margin:0 0 8px">{_esc(_t7(lang, "b2b_lead"))}</p>'
        f'<a href="{_esc(owner_url)}" style="{link}">{_esc(_t7(lang, "b2b_link"))} →</a>'
        f'</section>'
    ]
    if holaquetal_url:
        u = _holaquetal_link(holaquetal_url, city)
        blocks.append(
            f'<section class="guest-cta" style="{box}">'
            f'<p style="margin:0 0 8px">{_esc(_t7(lang, "bridge_lead"))}</p>'
            f'<a href="{_esc(u)}" target="_blank" rel="noopener" style="{link}">'
            f'{_esc(_t7(lang, "bridge_link"))} →</a></section>')
    # Portes de sortie (V2-64, complétées V2-67 p5) : DEUX portes parallèles — refaire un
    # guide (tunnel public) ET « Je suis hôte » (espace propriétaire). La 2e manquait.
    base = (base_url or "https://holaguia.com").rstrip("/")
    again_url = base + "/#/voyageur"
    blocks.append(
        f'<section class="guest-cta" style="{box}">'
        f'<p style="margin:0 0 8px">{_esc(_t7(lang, "another_lead"))}</p>'
        f'<a href="{_esc(again_url)}" style="{link};display:block">'
        f'{_esc(_t7(lang, "another_link"))} →</a>'
        f'<a href="{_esc(owner_url)}" style="{link};display:block;margin-top:8px">'
        f'{_esc(_t7(lang, "host_link"))} →</a></section>')
    return "".join(blocks)


def _poi_dist_m(p: dict) -> int | None:
    """Distance utile d'un POI en mètres (V2-63) : trajet routier de préférence,
    sinon à pied. Sert au plafonnement et au cadrage de la carte des urgences."""
    d = p.get("dist_drive_m")
    return p.get("dist_walk_m") if d is None else d


def _cap_emergency_map_pois(pois: list[dict]) -> list[dict]:
    """Garde les N plus proches par catégorie de santé/sécurité pour les pastilles
    de la carte des urgences (V2-63) — lisibilité : dans l'urgence on veut le proche,
    pas 33 pastilles jusqu'à la province. Tri par distance (distance inconnue en
    dernier). Les listes SSR gardent TOUT (repli V2-09) ; seul le rendu carte plafonne."""
    by_cat: dict[str, list[dict]] = {}
    for p in pois:
        by_cat.setdefault(p["category_code"], []).append(p)
    kept: list[dict] = []
    for code, group in by_cat.items():
        cap = _EMERGENCY_MAP_CAPS.get(code, _EMERGENCY_MAP_CAP_DEFAULT)
        group.sort(key=lambda q: (_poi_dist_m(q) is None, _poi_dist_m(q) or 0))
        kept.extend(group[:cap])
    return kept


def _vital_gap_note(pois: list[dict], lang: str) -> str:
    """Encart de l'onglet Urgences (V2-80) quand un guide voyageur ne publie AUCUNE
    pharmacie et/ou AUCUN hôpital : le manque est DIT, sobrement, et renvoie aux numéros
    d'urgence (toujours rendus en dessous). Mêmes classes que les faits de zone
    (`.sec-facts`) → aucune CSS neuve, aucun bump SW. Vide si rien ne manque."""
    cats = {p.get("category_code") for p in pois}
    no_ph, no_ho = "pharmacy" not in cats, "hospital" not in cats
    if not (no_ph or no_ho):
        return ""
    key = ("vital_none_both" if no_ph and no_ho
           else "vital_none_pharmacy" if no_ph else "vital_none_hospital")
    return (f'<div class="sec-facts vital-gap" role="note">'
            f'{_esc(_t7(lang, key))}</div>')


# ── V2-102b : écran de l'APERÇU (guide voyageur à l'étape `preview`) ─────────
# Principe : à tout moment, l'écran dit ce qu'il montre. Le routeur passe à
# `render_guide(preview=…)` un contexte construit depuis `/data.preview` :
#   {"pending": {code: méta du catalogue (+ "fact": type de fait d'origine ou None)},
#    "facts": [faits de secteur en attente sans catégorie : activities, emergency_numbers],
#    "poll_s": int, "poll_max_s": int}
# `preview=None` (guide complet, guide de logement, séjour, vitrine, démo) : AUCUN de
# ces éléments n'est émis — rendu identique à l'octet près (test de non-régression).

# Un fait de secteur qui s'affiche dans le guide comme une CATÉGORIE (sa rubrique, sa
# tuile) : les marchés découverts deviennent des fiches `market`, la livraison de repas
# a sa rubrique `food_delivery` (catégorie du seed, chapitre E). Les activités et les
# numéros d'urgence ont leur bloc propre (`_PREVIEW_FACT_BLOCKS`). Les règles de tri et
# de bruit ne s'affichent pas dans un guide voyageur (onglet « logement » absent) : pas
# d'emplacement, donc rien à annoncer — comme le guide complet.
PREVIEW_FACT_CATEGORY = {"markets": "market", "food_delivery": "food_delivery"}
PREVIEW_FACT_BLOCKS = ("activities", "emergency_numbers")


def _pending_note(lang: str) -> str:
    return f'<p class="pending-note">{_esc(_t7(lang, "preview_pending"))}</p>'


def _pending_label(meta: dict, lang: str) -> str:
    """Nom affiché d'une catégorie en attente — le MÊME que sa rubrique une fois remplie."""
    code = meta["code"]
    return _seed_label(lang, _i18n_mod.poi_category_key(code), meta.get("name_i18n"), code)


def _pending_cat_block(meta: dict, lang: str, tab_hash: str) -> str:
    """Rubrique « en préparation » d'une catégorie sans fiche : même classe, même
    `data-cat` et même ancre que la rubrique remplie → la tuile du sommaire, le mode
    filtré et le retour aux services fonctionnent déjà sur elle."""
    code = _esc(meta["code"])
    anchor = f' id="{_esc(tab_hash)}/{code}"' if tab_hash else ""
    back = (f'<a class="back-services" href="#{_TAB_HASH["around"]}">'
            f'{_esc(_t(lang, "back_services"))}</a>'
            if tab_hash == _TAB_HASH["around"] else "")
    return (f'<div class="cat cat-pending" data-cat="{code}" data-pending="1"{anchor}>'
            f'<h4 class="cat-title">{_esc(_pending_label(meta, lang))}</h4>'
            f'{_pending_note(lang)}{back}</div>')


def _pending_tile(meta: dict, lang: str) -> tuple[str, int, str]:
    """Tuile du sommaire d'une catégorie en attente : même place que la tuile remplie
    (famille, rang), compteur remplacé par « … »."""
    code = meta["code"]
    name = _esc(_pending_label(meta, lang))
    note = _esc(_t7(lang, "preview_pending"))
    color = _esc(meta.get("map_color") or "#0E5A73")
    return (meta.get("chapter") or "", category_rank(code),
            f'<a class="svc-tile svc-pending" href="#{_TAB_HASH["around"]}/{_esc(code)}" '
            f'data-cat="{_esc(code)}" style="--svc-accent:{color}" '
            f'aria-label="{name} : {note}">'
            f'<span class="svc-ic">{category_icon_svg(code, meta.get("icon"))}</span>'
            f'<span class="svc-name">{name}</span>'
            f'<span class="svc-count" aria-hidden="true">…</span></a>')


def _pending_activities(lang: str) -> tuple[str, tuple[str, int, str]]:
    """Chapitre « Activités du secteur » en préparation (même structure que V2-73) et sa
    tuile de tête."""
    color = _CHAPTER_COLORS[_ACT_CHAPTER]
    title = _esc(_t7(lang, "activities_title"))
    chapter = (f'<section class="chapter" data-chapter="{_ACT_CHAPTER}">'
               f'<h2>{title}</h2>'
               f'<div class="chapline" style="background:{color}"></div>'
               f'<div class="cat cat-pending" data-cat="{_ACT_CATEGORY}" data-pending="1" '
               f'id="{_TAB_HASH["around"]}/{_ACT_CATEGORY}">{_pending_note(lang)}'
               f'<a class="back-services" href="#{_TAB_HASH["around"]}">'
               f'{_esc(_t(lang, "back_services"))}</a></div></section>')
    note = _esc(_t7(lang, "preview_pending"))
    tile = (_ACT_CHAPTER, 0,
            f'<a class="svc-tile svc-pending" href="#{_TAB_HASH["around"]}/{_ACT_CATEGORY}" '
            f'data-cat="{_ACT_CATEGORY}" style="--svc-accent:{_esc(color)}" '
            f'aria-label="{title} : {note}">'
            f'<span class="svc-ic">{category_icon_svg(_ACT_CATEGORY, None)}</span>'
            f'<span class="svc-name">{title}</span>'
            f'<span class="svc-count" aria-hidden="true">…</span></a>')
    return chapter, tile


def _pending_numbers(lang: str) -> str:
    """Bloc « Bon à savoir sur place » en préparation (numéros utiles, onglet Urgences)."""
    return (f'<section class="chapter"><h2>{_t(lang, "good_to_know")}</h2>'
            f'<div class="chapline" style="background:{_CHAPTER_COLORS["I"]}"></div>'
            f'<div class="facts cat-pending" data-pending="1"><b class="tt">'
            f'{_t(lang, "numbers")}</b>{_pending_note(lang)}</div></section>')


def _preview_banner(labels: list[str], preview: dict, lang: str) -> str:
    """Bandeau d'aperçu (non refermable, hors des onglets → visible sur chacun). Ses
    `data-*` portent les textes des états suivants (complet, délai dépassé, dépublié)
    et le rythme d'interrogation : `app.js initPreview` les LIT, aucune chaîne en dur."""
    if preview.get("held"):                       # V2-107 : guide retenu
        text = _t7(lang, "preview_banner_held")
    elif labels:
        text = _t7(lang, "preview_banner").replace("{list}", ", ".join(labels))
    else:
        text = _t7(lang, "preview_banner_nolist")
    attrs = {
        "data-poll-s": str(int(preview.get("poll_s") or 5)),
        "data-poll-max-s": str(int(preview.get("poll_max_s") or 0)),
        "data-done": _t7(lang, "preview_done"),
        "data-reload": _t7(lang, "preview_reload"),
        "data-gone": _t7(lang, "preview_gone"),
        "data-gone-link": _t7(lang, "preview_gone_link"),
    }
    attr_html = "".join(f' {k}="{_esc(v)}"' for k, v in attrs.items())
    held_cls = " preview-held" if preview.get("held") else ""
    return (f'<div class="preview-banner{held_cls}" id="preview-banner" role="status" '
            f'aria-live="polite"{attr_html}><span class="pb-text">{_esc(text)}</span></div>')


def render_guide(prop: dict, sections: list[dict], pois: list[dict],
                 area_facts: dict, token: str, lang: str = "fr", *,
                 base_url: str = "", og_image_url: str | None = None,
                 watermark: bool = False, lang_names: dict | None = None,
                 ui_overlay: dict | None = None, variant: str = "house",
                 stay: dict | None = None, canonical_path: str | None = None,
                 manifest: bool = True, api_base: str | None = None,
                 guest_guide: bool = False, holaquetal_url: str = "",
                 preview: dict | None = None) -> str:
    """Rend la page du guide dans `lang`. `ui_overlay` (V2-21a) = carte
    {clé: texte} des libellés statiques traduits pour une langue publiée
    supplémentaire (nl/de/it/sq…) ; vide pour FR/EN/ES (rendu depuis le code).
    Posé dans un ContextVar le temps du rendu, restauré ensuite.

    Trois liens (V2-23c) via `variant` :
      - `house`    : lien maison (QR imprimé), comportement historique ;
      - `stay`     : lien de séjour — accueil personnalisé (`stay`={guest_name,
        starts_on, ends_on}), demandes rattachées au séjour ;
      - `showcase` : lien vitrine — secrets d'EXEMPLE (jamais réels), demandes
        désactivées, bandeau « Aperçu du guide ».
    `canonical_path` surcharge l'URL canonique (og:url) — utile pour la vitrine
    (`/v/{token}`) et le séjour (`/b/{token}`). `manifest=False` retire le lien
    de manifeste (vitrine + séjour).

    `api_base` (V2-23c volet 1bis) = préfixe de TOUS les appels du client (secrets,
    demandes, médias, og) — `/g/{guide_token}` (maison), `/b/{stay_token}` (séjour),
    `/v/{showcase_token}` (vitrine). C'est l'UNIQUE source de vérité du DOM : posé
    en `data-api-base`, il garantit que le `guide_token` éternel ne transite jamais
    par la page d'un lien de séjour (le token de l'URL désigne à lui seul l'API).
    Défaut : `/g/{token}` (rétrocompat)."""
    _ov_tok = _i18n_mod.set_overlay(ui_overlay)
    try:
        return _render_guide_impl(prop, sections, pois, area_facts, token, lang,
                                  base_url=base_url, og_image_url=og_image_url,
                                  watermark=watermark, lang_names=lang_names,
                                  variant=variant, stay=stay,
                                  canonical_path=canonical_path,
                                  manifest=manifest,
                                  api_base=api_base or f"/g/{token}",
                                  guest_guide=guest_guide,
                                  holaquetal_url=holaquetal_url,
                                  preview=preview)
    finally:
        _i18n_mod.reset_overlay(_ov_tok)


def _fmt_date_num(d: Any) -> str:
    """Date en JJ/MM/AAAA (numérique, neutre en langue). Repli sûr si absente."""
    try:
        return d.strftime("%d/%m/%Y")
    except Exception:  # noqa: BLE001 — jamais bloquant sur un accueil
        return str(d or "")


def _stay_welcome_html(stay: dict, lang: str) -> str:
    """Accueil personnalisé du lien de séjour (V2-23c, §1.3) : « Bonjour {prénom},
    votre séjour du {arrivée} au {départ} ». Accueil générique si le nom manque."""
    name = (stay.get("guest_name") or "").strip()
    first = name.split()[0] if name else ""
    hello = (_t(lang, "stay_hello").format(name=_esc(first)) if first
             else _esc(_t(lang, "stay_hello_generic")))
    dates = _esc(_t(lang, "stay_dates")).format(
        start=_esc(_fmt_date_num(stay.get("starts_on"))),
        end=_esc(_fmt_date_num(stay.get("ends_on"))))
    return (f'<div class="stay-welcome"><span class="sw-hi">{hello}</span> '
            f'<span class="sw-dates">{dates}</span></div>')


def _render_guide_impl(prop: dict, sections: list[dict], pois: list[dict],
                       area_facts: dict, token: str, lang: str = "fr", *,
                       base_url: str = "", og_image_url: str | None = None,
                       watermark: bool = False, lang_names: dict | None = None,
                       variant: str = "house", stay: dict | None = None,
                       canonical_path: str | None = None,
                       manifest: bool = True, api_base: str = "",
                       guest_guide: bool = False, holaquetal_url: str = "",
                       preview: dict | None = None) -> str:
    secrets_example = variant == "showcase"
    requests_enabled = variant != "showcase"
    # Invariant « sections vierges » (V2-07 volet 1bis) : une section virtuelle
    # (jamais enregistrée) ne survit que si un fait de zone déclaré est non vide.
    # Idempotent — le routeur a déjà élagué pour /data ; garde-fou pour un appel direct.
    sections = _prune_virtual_sections(sections, area_facts, lang)
    contact = prop.get("contact") or {}
    # V2-59 : un guide voyageur se SITUE avant de lister. Le titre porte la commune
    # (« La Zenia », plus jamais « Guide — … » orphelin) ; la ligne dessous dit la
    # région/le pays (+ drapeau). Un guide propriétaire garde nom + « ville, région ».
    if guest_guide:
        # V2-97 : le LIBELLÉ du point (« La Zenia, Orihuela »), correctement capitalisé —
        # fin de la dette « orihuela ». Fiche antérieure : la ville saisie (inchangé).
        name = _esc(_guest_place(prop) or prop.get("name") or _t(lang, "home"))
        place = _situation_line(prop, lang)
    else:
        name = _esc(prop.get("name") or _t(lang, "home"))
        place = ", ".join(x for x in [prop.get("city"), prop.get("region")] if x)

    # Trajets d'arrivée (M-14) : POI transport rendus en blocs dans A_arrival (et
    # retirés des listes ordinaires, anti-doublon). Repli en cartes si A_arrival
    # masquée — inchangé.
    transport_pois = [p for p in pois if p["category_code"] in _TRANSPORT_CATEGORIES]
    host_visible = any(set((s.get("field_schema") or {}).get("poi_categories") or [])
                       & _TRANSPORT_CATEGORIES for s in sections)
    # V2-96b : le guide VOYAGEUR rend ses trajets dans l'onglet « Arriver » (toujours
    # présent quand le point est connu) → même anti-doublon que la section d'arrivée.
    arrive_tab = guest_guide and prop.get("lat") is not None and prop.get("lon") is not None
    arrival_ctx = ({"prop": prop, "pois": transport_pois, "lat": prop.get("lat"),
                    "lon": prop.get("lon")} if (host_visible or arrive_tab) else None)

    def _chapter_card_pois(ch: str) -> list[dict]:
        cps = [p for p in pois if p["chapter"] == ch]
        if arrival_ctx and transport_pois:  # trajets rendus dans A_arrival
            cps = [p for p in cps
                   if p["category_code"] not in _TRANSPORT_CATEGORIES]
        return cps

    def _chapter_block(ch: str, inner: list[str], tab: str = "") -> str:
        parts = [x for x in inner if x]
        if not parts:
            return ""
        title = (_seed_label(lang, _i18n_mod.chapter_tab_key(ch, tab),
                             _CHAPTER_TAB_NAMES.get((ch, tab)), _chapter_name(ch, lang))
                 if tab else _chapter_name(ch, lang))
        return (f'<section class="chapter" data-chapter="{ch}">'
                f'<h2>{_esc(title)}</h2>'
                f'<div class="chapline" style="background:{_CHAPTER_COLORS[ch]}"></div>'
                f'{"".join(parts)}</section>')

    # Répartition chapitre par chapitre dans les trois espaces (V2-09). Un chapitre
    # dont sections et POI vont au même espace produit UN bloc ; le chapitre C
    # (sections → « logement », commerces → « autour ») produit deux blocs.
    panels: dict[str, list[str]] = {"home": [], "emergency": [], "around": [],
                                    "arrive": []}
    # Guide voyageur (V2-54) : guide AMPUTÉ — aucun onglet Logement (ni check-in/wifi/
    # règles maison : données propriétaires absentes de toute façon). Les sections/POI
    # destinés à « home » ne sont tout simplement jamais émis.
    # V2-96b : un voyageur veut d'abord savoir comment rejoindre l'adresse choisie → le
    # PREMIER onglet, ouvert par défaut, est « Arriver » (bandeau, adresse/GPS, carte de
    # situation, trajets) ; puis « Autour » (le produit) et « Urgences ».
    if guest_guide:
        tab_order = (["arrive", "around", "emergency"] if arrive_tab
                     else ["around", "emergency"])
    else:
        tab_order = list(_TAB_ORDER)
    # V2-102b — aperçu : chaque catégorie en attente va là où le guide complet la
    # montrerait (rubrique de son chapitre dans l'onglet de ses fiches ; trajets dans
    # « Arriver »). Un onglet absent de la page (guide voyageur : pas de « logement »)
    # n'a pas d'emplacement — le guide complet ne la montre pas non plus.
    pv_by_chapter: dict[str, dict[str, dict]] = {}
    pv_arrive: list[dict] = []
    pv_labels: dict[str, list[str]] = {}
    if preview:
        for code, meta in (preview.get("pending") or {}).items():
            fact = meta.get("fact")
            if fact and _FACT_INLINE.get(fact) and \
                    _FACT_INLINE[fact](area_facts.get(fact) or {}, lang):
                continue                       # le fait est déjà là : sa rubrique aussi
            ch = meta.get("chapter") or ""
            if arrival_ctx and code in _TRANSPORT_CATEGORIES:
                if "arrive" in tab_order:
                    pv_arrive.append(meta)
                    pv_labels.setdefault("arrive", []).append(_pending_label(meta, lang))
                continue
            if _POI_TAB.get(ch, "home") not in tab_order:
                continue
            pv_by_chapter.setdefault(ch, {})[code] = meta
    # POI réellement rendus en cartes dans « Autour de vous » (V2-12) : sert de
    # source à la grille de services (mêmes POI, même ordre → tuiles ↔ blocs 1:1).
    around_card_pois: list[dict] = []
    for ch in _CHAPTER_ORDER:
        poi_tab = _POI_TAB.get(ch, "home")
        default_tab = _SECTION_TAB.get(ch, "home")
        sec_by_tab: dict[str, list[str]] = {}
        for s in sections:
            if s["chapter"] != ch:
                continue
            tab = _SECTION_TAB_OVERRIDES.get(s.get("code"), default_tab)
            sec_by_tab.setdefault(tab, []).append(
                _render_section(s, contact, prop.get("tourism_license"),
                                area_facts, arrival_ctx, lang,
                                requests_enabled=requests_enabled,
                                secrets_example=secrets_example))
        chapter_card_pois = _chapter_card_pois(ch)
        if poi_tab == "around":
            around_card_pois.extend(chapter_card_pois)
        pois_html = _render_pois(chapter_card_pois, lang, tab_hash=_TAB_HASH[poi_tab],
                                 home_city=prop.get("city") or "",
                                 country_code=prop.get("country_code"),
                                 pending=pv_by_chapter.get(ch))
        for tab in tab_order:
            inner = list(sec_by_tab.get(tab, []))
            if tab == poi_tab and pois_html:
                inner.append(pois_html)
            blk = _chapter_block(ch, inner, tab=tab)
            if blk:
                panels[tab].append(blk)

    # Forme de carte d'un POI (partagée par « Autour » et « Urgences », V2-61) :
    # nom localisé, coordonnées, couleur de pastille (map_color), catégorie localisée,
    # distances/mode/téléphone et le jour de marché (badge localisé côté client).
    def _map_poi(p: dict) -> dict:
        return {"name": _poi_display_name(p, lang), "lat": p["lat"], "lon": p["lon"],
                "chapter": p["chapter"], "category_code": p["category_code"],
                "color": p.get("map_color"),
                "category": _seed_label(lang, _i18n_mod.poi_category_key(p["category_code"]),
                                        p.get("category_name"), p["category_code"]),
                "walk_min": p.get("walk_min"), "drive_min": p.get("drive_min"),
                # V2-85 : distances, pour estimer la voiture si `drive_min` manque.
                "dist_drive_m": p.get("dist_drive_m"), "dist_walk_m": p.get("dist_walk_m"),
                # Distance utile en mètres (V2-63) : cadrage « le proche d'abord »
                # de la carte des urgences côté client (`fitEmergency`).
                "dist_m": _poi_dist_m(p),
                "travel_mode": p.get("travel_mode"), "phone": p.get("phone"),
                # V2-112 : clé présente SEULEMENT pour un aéroport atteint par ferry.
                **({"ferry": True} if _by_ferry(p) else {}),
                # V2-86 : le site, comme dans la fiche — seulement une URL http(s) (jamais
                # un `javascript:` dans un lien de popup).
                "website": (p.get("website") if re.match(r"(?i)^https?://", p.get("website") or "")
                            else None),
                # Jour du marché (V2-33) : le client rend le badge localisé (Intl)
                # dans les popups de la carte, aligné sur le SSR (Babel/CLDR).
                "weekday": p.get("weekday"), "weekday_note": p.get("weekday_note"),
                # V2-74b : position APPROXIMATIVE (commerce de village replié au centre de la
                # commune, adresse non résoluble) → cercle d'approximation (réutilise V2-73f).
                "approx": p.get("local_approx") == "true"}

    home_has_coords = prop.get("lat") is not None and prop.get("lon") is not None

    # Urgences : barre SOS EN GRAND + carte (V2-61) + santé (chap. D) + numéros.
    # La carte d'urgences ne montre QUE les POI de cet onglet (santé & sécurité :
    # hôpitaux, pharmacies, médecins, police, vétérinaire — chap. D via `_POI_TAB`).
    emergency_pois = [p for p in pois if _POI_TAB.get(p["chapter"], "home") == "emergency"]
    emergency_map_pois = _cap_emergency_map_pois(
        [p for p in emergency_pois
         if p.get("lat") is not None and p.get("lon") is not None])
    big_sos = _render_sos(area_facts, big=True, lang=lang)
    numbers = _render_numbers(area_facts, _CHAPTER_COLORS["I"], lang)
    pv_facts = set((preview or {}).get("facts") or [])
    if preview and not numbers and "emergency_numbers" in pv_facts \
            and "emergency" in tab_order:
        numbers = _pending_numbers(lang)                      # V2-102b
        pv_labels.setdefault("emergency", []).append(_t(lang, "numbers"))
    # Carte SOUS la barre SOS, au-dessus des sections santé : là où localiser compte
    # le plus. Émise seulement si le logement est situé ET qu'il y a un lieu médical
    # à cadrer (sinon une épingle maison seule dans « Urgences » n'aide pas).
    emap_html = ('<div id="emap"></div>'
                 if home_has_coords and emergency_map_pois else "")
    vital_note = _vital_gap_note(pois, lang) if guest_guide else ""
    emergency_inner = (([big_sos] if big_sos else []) + ([emap_html] if emap_html else [])
                       + ([vital_note] if vital_note else [])
                       + panels["emergency"] + ([numbers] if numbers else []))

    # Autour de vous : carte + puces de filtre (bâties sur les POI de cet espace).
    around_pois = [p for p in pois if _POI_TAB.get(p["chapter"], "home") == "around"]
    map_data = {
        "property": {"name": prop.get("name"), "lat": prop.get("lat"), "lon": prop.get("lon")},
        "pois": [_map_poi(p) for p in around_pois
                 if p.get("lat") is not None and p.get("lon") is not None],
        # Sous-ensemble Urgences (V2-61) : lu par `initEmergencyMap` côté client.
        "emergency": [_map_poi(p) for p in emergency_map_pois],
        # Activités plaçables (V2-73) : marqueur DISTINCT sur la carte « Autour »
        # (`initMap` les tague `_catCode=activities` → filtre par la tuile du sommaire).
        "activities": _activities_map_points(area_facts.get("activities") or {}),
    }
    data_json = json.dumps(map_data, ensure_ascii=False).replace("</", "<\\/")
    has_map = map_data["property"]["lat"] is not None

    around_chapters = [ch for ch in _CHAPTER_ORDER
                       if any(p["chapter"] == ch for p in around_pois)]
    chips = [f'<button class="chip on" data-chapter="">{_esc(_t(lang, "all"))}</button>']
    for ch in around_chapters:
        chip_name = _seed_label(lang, _i18n_mod.chapter_tab_key(ch, "around"),
                                _CHAPTER_TAB_NAMES.get((ch, "around")),
                                _chapter_name(ch, lang))
        chips.append(f'<button class="chip" data-chapter="{ch}">{_esc(chip_name)}</button>')
    around_inner: list[str] = []
    # Ordre de l'onglet (V2-72b) : onglets → CARTE → sommaire → sections. Le voyageur
    # voit la carte AVANT la liste (recette réelle) ; elle situe d'un coup d'œil. La
    # grille de services et les puces de filtre suivent, les listes en dessous.
    if has_map:
        # UNE seule carte dans « Autour » (V2-72). Historique : V2-72 y avait posé le
        # médaillon pays du guide voyageur, faute de carte de situation chez lui.
        # V2-96b : le guide voyageur a désormais SA carte de situation (onglet « Arriver »)
        # → le médaillon pays y retourne (coin de la carte de situation, dessin V2-59) et
        # quitte « Autour » : un seul élément qui situe, plus de doublon. Sans onglet
        # « Arriver » (point inconnu) il n'y a pas de médaillon du tout (il lui faut un point).
        around_inner.append('<div id="map"></div>')
    # Grille de services (V2-12) : navigation principale (sur mobile, une grille d'icônes
    # bat dix intitulés). Tuiles adossées à un fait de zone (V2-07 volet 1bis) + tuile
    # « Activités » (V2-73, famille propre placée EN TÊTE — le contenu qui différencie).
    fact_tiles = _service_fact_tiles(sections, area_facts, lang)
    act_tile = _activities_tile(area_facts.get("activities") or {}, lang)
    if act_tile:
        fact_tiles = [act_tile, *fact_tiles]
    # V2-102b : tuiles des rubriques en préparation (catégories sans fiche d'« Autour »).
    pv_act_html = ""
    if preview:
        shown = {p["category_code"] for p in around_card_pois}
        for ch in _CHAPTER_ORDER:
            if _POI_TAB.get(ch, "home") != "around":
                continue
            for code, meta in sorted((pv_by_chapter.get(ch) or {}).items(),
                                     key=lambda kv: category_rank(kv[0])):
                pv_labels.setdefault("around", []).append(_pending_label(meta, lang))
                if code not in shown:
                    fact_tiles = [*fact_tiles, _pending_tile(meta, lang)]
        if "activities" in pv_facts and not act_tile:
            pv_act_html, pv_act_tile = _pending_activities(lang)
            fact_tiles = [pv_act_tile, *fact_tiles]
            pv_labels.setdefault("around", []).insert(0, _t7(lang, "activities_title"))
    grid_html = _render_service_grid(around_card_pois, lang, fact_tiles=fact_tiles)
    if grid_html:
        around_inner.append(grid_html)
    if around_chapters:
        around_inner.append(
            f'<nav class="chips" aria-label="{_esc(_t(lang, "filter"))}">{"".join(chips)}</nav>')
    # Activités du secteur (V2-73) : vrai CHAPITRE, placé en TÊTE des chapitres de
    # « Autour » (différenciateur). Cartes + carte (marqueurs distincts). Rien si vide.
    activities_html = (_render_activities_chapter(area_facts.get("activities") or {}, lang)
                       or pv_act_html)
    if activities_html:
        around_inner.append(activities_html)
    around_inner += panels["around"]
    # Bouton flottant « Retour aux services » (V2-27) : rendu SSR mais masqué par
    # défaut (bonus JS) — app.js le révèle quand on défile dans « Autour de vous ».
    # N'a de sens que s'il y a une grille (POI en cartes ou tuile de fait de zone).
    back_float = (f'<a class="back-services back-float" href="#{_TAB_HASH["around"]}" '
                  f'aria-label="{_esc(_t(lang, "back_services"))}">'
                  f'{_esc(_t(lang, "back_services"))}</a>') if grid_html else ""

    # Onglets + panneaux (V2-09). Sans JS, tous les panneaux restent visibles
    # (CSS gated sur `html.js`) → aucune perte de contenu (noscript = rouleau).
    # Onglet « Arriver » du guide voyageur (V2-96b) : les briques de la section d'arrivée
    # du guide de logement, RÉUTILISÉES (pas copiées), dans le même ordre — bandeau,
    # adresse/GPS, carte de situation (+ médaillon pays), trajets. Aucune donnée de
    # propriétaire (check-in, wifi, règles) : le guide voyageur n'en a pas.
    arrive_inner: list[str] = []
    if arrive_tab:
        area = guest_anchor_is_area(prop)
        arrive_inner = [
            _render_nav_banner(prop.get("lat"), prop.get("lon"), lang, area=area),
            _render_arrival_meta(prop, lang, guest=True, area=area),
            ('<div class="situ-wrap">'
             + _render_situation_map(prop.get("lat"), prop.get("lon"))
             + '<div class="situ-medallion" id="situ-medallion" aria-hidden="true"></div>'
             '</div>'),
            _render_transport(transport_pois, prop.get("lat"), prop.get("lon"), lang,
                              area=area),
        ]
    if pv_arrive:                                             # V2-102b : trajets en attente
        arrive_inner += [_pending_cat_block(m, lang, "") for m in
                         sorted(pv_arrive, key=lambda m: category_rank(m["code"]))]
    _labels = {"home": _t(lang, "tab_home"), "emergency": _t(lang, "tab_emergency"),
               "around": _t(lang, "tab_around"), "arrive": _t7(lang, "tab_arrive")}
    _inner = {"home": "".join(panels["home"]),
              "emergency": "".join(emergency_inner),
              "around": "".join(around_inner),
              "arrive": "".join(x for x in arrive_inner if x)}
    tabs_btns, panels_html = [], []
    _first_tab = tab_order[0]
    for key in tab_order:
        on = " on" if key == _first_tab else ""
        sel = "true" if key == _first_tab else "false"
        active = " tab-active" if key == _first_tab else ""
        tabs_btns.append(
            f'<button class="tab{on}" role="tab" data-tab="{key}" id="tabbtn-{key}" '
            f'aria-controls="tab-{key}" aria-selected="{sel}">{_esc(_labels[key])}</button>')
        panels_html.append(
            f'<section class="tab-panel{active}" data-tab="{key}" id="tab-{key}" '
            f'role="tabpanel" aria-labelledby="tabbtn-{key}">{_inner[key]}</section>')
    tabs_nav = (f'<nav class="guide-tabs" role="tablist" '
                f'aria-label="{_esc(_t(lang, "tabs"))}">{"".join(tabs_btns)}</nav>')

    sos = _render_sos(area_facts, lang=lang)
    default_lang = prop.get("default_lang") or "fr"
    langs = _render_langs(default_lang, prop.get("published_langs") or [], lang,
                          lang_names)

    # Liens de partage élégants (M-25) : vignette Open Graph. L'URL canonique de
    # partage porte le slug lisible (le token reste l'autorité). La vitrine (V2-23c)
    # surcharge par son propre chemin `/v/{token}` (jamais un `/g/…` qui ne
    # résoudrait pas).
    # V2-59 : pour un guide voyageur, le nom PUBLIC (titre HTML, og:title, partages
    # WhatsApp) est la COMMUNE — jamais le « Guide — … » interne.
    plain_name = (_guest_place(prop) if guest_guide else prop.get("name")) \
        or _t(lang, "home")
    # V2-62 : les métadonnées de partage disent le VRAI produit. Un guide voyageur
    # (guest) n'a ni arrivée ni wifi → suffixe « Guide de séjour » (jamais « du
    # logement ») et description véridique (environs), localisés 7 langues (_t7).
    # Un guide propriétaire garde le wording actuel (juste pour lui).
    if guest_guide:
        share_suffix = _t7(lang, "share_title_suffix_guest")
        _place = ", ".join(x for x in [_guest_place(prop),
                 _country_name(prop.get("country_code") or "", lang)] if x)
        share_desc = _t7(lang, "share_desc_guest").replace("{place}", _place)
    else:
        share_suffix = _t(lang, "title_suffix")
        share_desc = _t(lang, "share_desc")
    share_title = f"{plain_name} — {share_suffix}"
    _path = canonical_path if canonical_path is not None else share_path(prop.get("name"), token)
    og_url = (base_url.rstrip("/") + _path) if base_url else ""
    og_html = _og_tags(title=share_title, desc=share_desc,
                       url=og_url, image=og_image_url,
                       locale=_OG_LOCALE.get(lang, "fr_FR"))

    # Bandeau « Aperçu du guide » (vitrine) : honnêteté vis-à-vis du prospect, et
    # le propriétaire voit d'un coup d'œil quel lien il a envoyé.
    showcase_banner = (f'<div class="showcase-banner">'
                       f'{_esc(_t(lang, "showcase_banner"))}</div>'
                       if variant == "showcase" else "")
    # V2-102b : bandeau d'aperçu — rubriques citées DANS L'ORDRE DES ONGLETS, chacune
    # une fois, toutes tirées des emplacements réellement posés ci-dessus.
    if preview:
        health = [_pending_label(meta, lang)             # santé (chap. D) → « Urgences »
                  for ch in _CHAPTER_ORDER if _POI_TAB.get(ch, "home") == "emergency"
                  for _c, meta in sorted((pv_by_chapter.get(ch) or {}).items(),
                                         key=lambda kv: category_rank(kv[0]))]
        pv_labels["emergency"] = health + pv_labels.get("emergency", [])
        ordered = [lab for key in tab_order for lab in pv_labels.get(key, [])]
        ordered = list(dict.fromkeys(ordered))
        showcase_banner = _preview_banner(ordered, preview, lang) + showcase_banner
    # V2-72 : retour à l'accueil Holaguia depuis l'en-tête (guest ET propriétaire — c'est
    # aussi de l'acquisition). Lien discret vers la racine du site (holaguia.com/).
    home_url = ((base_url or "").rstrip("/") + "/") or "/"
    home_link = (f'<a class="guide-home" href="{_esc(home_url)}">Holaguia</a>')
    # Accueil personnalisé (lien de séjour).
    welcome = (_stay_welcome_html(stay, lang)
               if variant == "stay" and stay else "")
    # §3.5 (V2-23c) : sur un lien de séjour dont la fiche connaît la langue du
    # locataire, on l'expose au DOM (`data-guest-lang`, UNE seule source de vérité)
    # → `app.js` sait que « la fiche sait » et n'y superpose plus ni la préférence
    # mémorisée ni `navigator.language` (M-09 reste intact sur `/g/` et quand la
    # fiche ne sait rien). Le routeur ne pose `stay["guest_lang"]` que si la langue
    # est réellement offerte par ce guide (repli sinon — invariant 15).
    guest_lang_attr = (f' data-guest-lang="{_esc(stay["guest_lang"])}"'
                       if variant == "stay" and stay and stay.get("guest_lang")
                       else "")
    # Guide voyageur (V2-54) : signale au client de poser un marqueur de carte
    # NEUTRE (point d'intérêt) au lieu du 🏠 « votre logement » — le vacancier n'est
    # pas encore sur place, la carte « Autour » est centrée sur l'adresse visée.
    # Porte aussi les libellés d'installation PWA (7 langues) lus par app.js `initInstall`.
    guest_guide_attr = (
        f' data-guest-guide="1" data-install-cta="{_esc(_t7(lang, "install_cta"))}"'
        f' data-install-ios="{_esc(_t7(lang, "install_ios"))}"' if guest_guide else "")
    # Prononciation du nom local (V2-67) : langue BCP47 du pays (« ja-JP »…) + libellé du
    # bouton, lus par `app.js initSpeak`. Absents pour un pays à écriture latine → aucun
    # bouton « écouter ». `initSpeak` n'affiche le bouton QUE si une voix existe (garde-fou).
    _speak = _speak_lang(prop.get("country_code"))
    speak_attr = (f' data-speak-lang="{_esc(_speak)}" data-listen="{_esc(_t7(lang, "listen"))}"'
                  if _speak else "")
    # Le manifeste PWA n'existe que pour le lien maison (`/g/`, QR imprimé, à
    # vie) : installer une PWA depuis un lien de séjour qui meurt à J+7 la
    # casserait (volet 1bis, §3). `manifest=False` sur séjour ET vitrine.
    manifest_link = (f'<link rel="manifest" href="/g/{_esc(token)}/manifest.webmanifest">'
                     if manifest else "")

    return f"""<!DOCTYPE html>
<html lang="{_esc(lang)}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex, nofollow">
<meta name="theme-color" content="#0E5A73">
<script>document.documentElement.className += " js";</script>
<title>{_esc(share_title)}</title>
<meta name="description" content="{_esc(share_desc)}">
{og_html}
{manifest_link}
<link rel="apple-touch-icon" href="/guide/icon-192.png">
<link rel="icon" href="/guide/icon-192.png">
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Fraunces:opsz,wght@9..144,600;9..144,700&family=Instrument+Sans:wght@400;500;600&display=swap" rel="stylesheet">
<link rel="stylesheet" href="{versioned('/guide/guide.css')}">
</head>
<body data-token="{_esc(token)}" data-api-base="{_esc(api_base)}" data-lang="{_esc(lang)}" data-default-lang="{_esc(default_lang)}"{guest_lang_attr}{guest_guide_attr} data-search-ph="{_esc(_t(lang, "search_placeholder"))}" data-search-none="{_esc(_t(lang, "search_none"))}" data-search-clear="{_esc(_t(lang, "search_clear"))}" data-secret-labels="{_esc(_secret_labels_json(lang))}" data-approx-label="{_esc(_t7(lang, "approx_position"))}" data-website-label="{_esc(_t(lang, "website"))}" data-in-guide-label="{_esc(_t7(lang, "see_in_guide"))}"{speak_attr}>
<div class="wrap">
  {showcase_banner}
  <header class="guide-head">
    {home_link}
    <div class="hrow">
      <div>
        <div class="eyebrow">{_esc(_t(lang, "eyebrow"))}</div>
        <h1>{name}</h1>
        {f'<div class="city">{_esc(place)}</div>' if place else ''}
      </div>
      {langs}
    </div>
    {welcome}
    {sos}
  </header>
  {tabs_nav}
  <main id="content">{"".join(panels_html)}</main>
  {_guest_footer_blocks(lang, prop.get("city"), base_url, holaquetal_url) if guest_guide else ''}
  <footer>{_esc(_t(lang, "footer"))}{_geocode_credit(pois, area_facts)}{_watermark_html(lang) if watermark else ''}</footer>
</div>
{back_float}
<script id="guide-data" type="application/json">{data_json}</script>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script type="module" src="{versioned('/guide/app.js')}"></script>
</body>
</html>"""


def build_manifest(prop: dict, token: str) -> dict:
    """Manifest PWA propre au guide : `start_url`/`scope` pointent sur ce guide
    précis (multi-tenant), le nom reprend celui du logement."""
    base = f"/g/{token}"
    return {
        "name": f"{prop.get('name') or 'Holaguia'} — Guide du logement",
        "short_name": (prop.get("name") or "Holaguia")[:24],
        "description": "Votre guide d'accueil : arrivée, wifi, urgences, "
                       "commerces, restaurants et carte du quartier.",
        "lang": prop.get("default_lang") or "fr",
        "start_url": base,
        "scope": base,
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#FAF7F2",
        "theme_color": "#0E5A73",
        "icons": [
            {"src": "/guide/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/guide/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/guide/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }


# ── Cahier de préparation « équipe d'entretien » (/s/{staff_token}, M-13) ─────
# Variante sobre du moteur de rendu M-08 : réutilise `_render_fields`,
# `_md_to_html`, `_render_media` mais SANS carte, SANS POI, SANS secrets, SANS
# area_facts (invariant 7). Mise en page « check-list » mobile. La page est
# servie même quand le logement est en brouillon (l'équipe prépare avant
# publication) : voir routers/guide.py.

def _render_staff_section(sec: dict) -> str:
    """Une section 'staff' rendue en fiche sobre (mêmes briques que le guide)."""
    schema = sec.get("field_schema") or {}
    content = sec.get("content") or {}
    title = _esc(_fr(sec.get("name_i18n"), sec.get("code", "")))
    parts: list[str] = [f"<h3>{title}</h3>"]
    # Cahier /s/ resté FR (M-13) : lang='fr' → overlay vide, rendu inchangé ; on
    # passe tout de même le code de section (cohérence des clés, sans effet ici).
    fields_html = _render_fields(schema, content, section_code=sec.get("code", ""))
    if fields_html:
        parts.append(fields_html)
    body_html = _md_to_html(sec.get("body_md"))
    if body_html:
        parts.append(f'<div class="prose">{body_html}</div>')
    parts.append(_render_media(sec.get("media") or []))
    body = "".join(p for p in parts if p)
    return f'<article class="sec-card staff-card">{body}</article>'


# ── Planning du cahier d'équipe (V2-23b, §2) ─────────────────────────────────
#
# L'entité affichée est la FENÊTRE, pas le séjour : *depuis quand la maison est
# libre*, *pour quand elle doit être prête*, *quoi faire*. Rendu server-side (le
# cahier reste lisible sans JS). Les données viennent de `care.build_planning`
# (pure) ; ici on ne fait que mettre en forme. Coordonnées déjà minimisées (RGPD)
# en amont : ce module ne « ré-ouvre » jamais un contact absent.

_WEEKDAYS_FR = ["lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim."]
_NATURE_LABELS_FR = {
    "reservation": "Réservation", "private": "Séjour privé", "works": "Travaux",
    "unavailable": "Indisponible", "unqualified": "À qualifier"}


def _fmt_wday_dm(d) -> str:
    """« sam. 01.08 » — jour de semaine + jour.mois (aucune surprise de fuseau)."""
    if not d:
        return ""
    return f"{_WEEKDAYS_FR[d.weekday()]} {d.day:02d}.{d.month:02d}"


def _fmt_hm(t) -> str:
    return t.strftime("%H:%M") if t else ""


def _fmt_window(minutes) -> str:
    """Durée de fenêtre lisible : « 5 h », « 3 h 30 », « 45 min »."""
    if minutes is None:
        return ""
    minutes = max(0, int(minutes))
    h, m = divmod(minutes, 60)
    if h and m:
        return f"{h} h {m:02d}"
    if h:
        return f"{h} h"
    return f"{m} min"


def _render_prep_tasks(tasks: list[str]) -> str:
    if not tasks:
        return ""
    items = "".join(f"<li>{_esc(t)}</li>" for t in tasks)
    return f'<div class="prep-tasks"><span>À préparer</span><ul>{items}</ul></div>'


def _render_window_entry(e: dict) -> str:
    checkin = _fmt_hm(e.get("checkin_time"))
    luggage = _fmt_hm(e.get("luggage_drop_time"))
    free_days = e.get("free_days")
    lines: list[str] = []

    if e.get("same_day") and e.get("free_since_time") is not None:
        # Rotation même jour : libre au départ, prochaine arrivée le jour même.
        since = f"{_fmt_wday_dm(e['free_since_date'])} à {_fmt_hm(e['free_since_time'])}"
        win = _fmt_window(e.get("window_minutes"))
        lines.append(
            f"Libre depuis <b>{since}</b> · prochaine arrivée <b>{checkin}</b>"
            + (f" → <b>fenêtre {win}</b>" if win else ""))
    elif free_days and free_days >= 1:
        # Longue vacance : on ancre sur l'arrivée (rafraîchissement la veille),
        # sans urgence — la fenêtre en heures n'aurait pas de sens.
        d = "jour" if free_days == 1 else "jours"
        lines.append(
            f"Libre depuis <b>{free_days} {d}</b> "
            f"({_fmt_wday_dm(e.get('free_since_date'))}) · prochaine arrivée "
            f"<b>{_fmt_wday_dm(e['arrival_date'])} à {checkin}</b>")
    else:
        # Aucune occupation antérieure connue : on affiche l'arrivée seule.
        lines.append(f"Arrivée <b>{_fmt_wday_dm(e['arrival_date'])} à {checkin}</b>")

    if luggage:
        lines.append(
            f'<span class="prep-luggage">Dépôt de bagages annoncé à '
            f"<b>{luggage}</b> — accessible et présentable pour cette heure-là ; "
            f"entrée à {checkin}, tout fini.</span>")

    sig = e.get("signal") or {}
    alert = ""
    if sig.get("level") in ("amber", "red"):
        alert = (f'<div class="prep-alert prep-alert-{sig["level"]}">'
                 f'{_esc(sig.get("message") or "")}</div>')

    who = ""
    if e.get("guest_name"):
        who = f'<div class="prep-guest">{_esc(e["guest_name"])}</div>'

    body = "".join(f'<div class="prep-line">{ln}</div>' for ln in lines)
    return (f'<article class="prep-card prep-window prep-sig-{sig.get("level","na")}">'
            f'<div class="prep-when">{_esc(_fmt_wday_dm(e["arrival_date"]))}</div>'
            f'<div class="prep-main">{who}{body}{alert}'
            f'{_render_prep_tasks(e.get("tasks") or [])}</div></article>')


# Langue du locataire → libellé humain pour l'équipe (abord à l'arrivée, §3.0).
_GUEST_LANG_LABELS = {"fr": "français", "en": "anglais", "es": "espagnol",
                      "de": "allemand", "nl": "néerlandais", "it": "italien",
                      "pt": "portugais"}


def _render_guest_contact_links(e: dict) -> str:
    """Coordonnées cliquables du locataire pour une intervention en cours de
    séjour (§3.0) : le téléphone est une ACTION (appel + WhatsApp depuis le mobile
    de la personne qui fait le ménage), l'email en est une autre (mailto:). Déjà
    minimisées (RGPD) en amont — `care.build_planning` n'expose ces champs que pour
    les séjours en cours/à venir. Rien à afficher → chaîne vide."""
    phone = (e.get("guest_phone") or "").strip()
    email = (e.get("guest_email") or "").strip()
    links: list[str] = []
    if phone:
        links.append(f'<a class="prep-tel" href="tel:{_tel(phone)}">'
                     f'📞 {_esc(phone)}</a>')
        links.append(f'<a class="prep-wa" href="https://wa.me/{_tel(phone).lstrip("+")}" '
                     f'target="_blank" rel="noopener">WhatsApp</a>')
    if email:
        links.append(f'<a class="prep-mail" href="mailto:{_esc(email)}">'
                     f'✉︎ {_esc(email)}</a>')
    if not links:
        return ""
    return f'<div class="prep-contact">{" · ".join(links)}</div>'


def _render_midstay_entry(e: dict) -> str:
    who = _esc(e.get("guest_name") or "Locataire")
    lang = e.get("guest_lang")
    if lang:
        label = _GUEST_LANG_LABELS.get(lang, lang)
        who += f' · <span class="prep-lang">parle {_esc(label)}</span>'
    return (f'<article class="prep-card prep-midstay">'
            f'<div class="prep-when">{_esc(_fmt_wday_dm(e["on"]))}</div>'
            f'<div class="prep-main">'
            f'<div class="prep-line"><b>{_esc(e.get("label") or "Intervention")}</b>'
            f' — maison habitée, sur rendez-vous</div>'
            f'<div class="prep-guest">{who}</div>'
            f'{_render_guest_contact_links(e)}'
            f'{_render_prep_tasks(e.get("tasks") or [])}</div></article>')


def _render_idle_entry(e: dict) -> str:
    label = _NATURE_LABELS_FR.get(e.get("nature"), "Séjour")
    rng = f"{_fmt_wday_dm(e['on'])} → {_fmt_wday_dm(e.get('ends_on'))}"
    return (f'<article class="prep-card prep-idle">'
            f'<div class="prep-when">{_esc(_fmt_wday_dm(e["on"]))}</div>'
            f'<div class="prep-main">'
            f'<div class="prep-line"><b>{_esc(label)}</b> — rien à préparer</div>'
            f'<div class="muted prep-range">{_esc(rng)}</div></div></article>')


def _render_planning(planning: list[dict]) -> str:
    """Frise chronologique du cahier d'équipe (§2). État vide explicite : aucune
    préparation à venir n'est un message rassurant, pas un trou."""
    if not planning:
        return ('<section class="prep-block"><h2 class="prep-title">Préparations '
                'à venir</h2><div class="staff-empty prep-empty"><p>Aucune '
                "préparation à venir pour l'instant. Les fenêtres apparaîtront ici "
                "dès qu'un séjour sera programmé.</p></div></section>")
    rows = []
    for e in planning:
        if e["kind"] == "window":
            rows.append(_render_window_entry(e))
        elif e["kind"] == "midstay":
            rows.append(_render_midstay_entry(e))
        else:
            rows.append(_render_idle_entry(e))
    return ('<section class="prep-block"><h2 class="prep-title">Préparations à '
            'venir</h2><div class="prep-list">' + "".join(rows) + "</div></section>")


def render_staff(prop: dict, sections: list[dict], token: str,
                 planning: list[dict] | None = None) -> str:
    """Cahier de préparation mobile de l'équipe d'entretien (§M-13).

    Jamais indexé, jamais de secrets ni de POI. Reste lisible sans JS (rendu
    côté serveur). Affiche un état vide explicite si aucune consigne n'est
    encore saisie (le cahier peut être ouvert dès la création du logement)."""
    name = _esc(prop.get("name") or "Votre logement")
    place = ", ".join(x for x in [prop.get("city"), prop.get("region")] if x)
    draft = prop.get("status") != "published"

    # Planning (§2) : la frise des fenêtres passe **en tête** — c'est ce dont
    # l'équipe a besoin en priorité (« quand, pour quand, quoi »). Les consignes
    # (sections) sont le « comment » et suivent. Absent si `planning is None`
    # (appel historique du rendu sans planning → rétrocompatibilité des tests).
    planning_html = _render_planning(planning) if planning is not None else ""

    if sections:
        instructions = "".join(_render_staff_section(s) for s in sections)
        instructions = (f'<section class="prep-block"><h2 class="prep-title">'
                        f'Consignes de préparation</h2>{instructions}</section>'
                        if planning is not None else instructions)
        body = planning_html + instructions
        # Retour en haut (V2-27) : sur une check-list longue, un chemin de retour
        # visible (page à défilement unique, sans onglets). Ancre native → #content.
        body += ('<a class="back-services" href="#content">'
                 f'{_esc(_UI["fr"]["back_top"])}</a>')
    elif planning is not None:
        body = planning_html + (
            '<div class="staff-empty"><p>Aucune consigne de préparation '
            "n'a encore été saisie pour ce logement. Revenez après que le "
            "propriétaire l'aura complété.</p></div>")
    else:
        body = ('<div class="staff-empty"><p>Aucune consigne de préparation '
                "n'a encore été saisie pour ce logement. Revenez après que le "
                "propriétaire l'aura complété.</p></div>")

    draft_note = ('<div class="staff-draft">Logement en préparation — ce cahier '
                  'peut être consulté avant la mise en ligne du guide voyageur.</div>'
                  if draft else '')

    return f"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex, nofollow">
<meta name="theme-color" content="#334049">
<title>{name} — Préparation du logement</title>
<link rel="icon" href="/guide/icon-192.png">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Fraunces:opsz,wght@9..144,600;9..144,700&family=Instrument+Sans:wght@400;500;600&display=swap" rel="stylesheet">
<link rel="stylesheet" href="{versioned('/guide/guide.css')}">
</head>
<body class="staff-page">
<div class="wrap">
  <header class="staff-head">
    <div class="eyebrow">Cahier de préparation · Équipe d'entretien</div>
    <h1>{name}</h1>
    {f'<div class="city">{_esc(place)}</div>' if place else ''}
    {draft_note}
  </header>
  <main id="content">{body}</main>
  <footer>Cahier interne Holaguia — réservé à l'équipe de préparation.</footer>
</div>
</body>
</html>"""


def render_staff_locked(prop: dict) -> str:
    """Cahier équipe indisponible : le plan du propriétaire n'inclut pas le guide
    équipe (réservé à l'offre Pro, V2-18b). Page sobre et digne — un membre de
    l'équipe peut tomber dessus : aucun message d'erreur brut, jamais de secret.
    Jamais indexé."""
    name = _esc(prop.get("name") or "Ce logement")
    return f"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<meta name="theme-color" content="#334049">
<title>Cahier équipe indisponible</title>
<link rel="stylesheet" href="{versioned('/guide/guide.css')}">
</head>
<body class="staff-page">
<div class="wrap notfound">
  <div class="nf-card">
    <div class="nf-emoji">🧹</div>
    <h1>Cahier de l'équipe indisponible</h1>
    <p>Le guide de l'équipe d'entretien de « {name} » est disponible avec
       l'offre&nbsp;Pro. Demandez à votre hôte d'activer l'offre Pro pour
       accéder au cahier de préparation.</p>
  </div>
</div>
</body>
</html>"""


def render_stay_expired() -> str:
    """Page neutre servie pour TOUS les cas morts des préfixes `/b/` (séjour) et
    `/v/` (vitrine) — token inconnu, séjour annulé, lien de séjour expiré (V2-23c,
    §1.2/§1.5). AUCUNE donnée du logement (pas même le nom) : un ancien locataire —
    ou un lien cassé — ne doit jamais retomber sur les vrais secrets. Jamais indexé.

    Libellé neutre volet 1bis (§4) : la même page sert un séjour expiré ET une
    vitrine inconnue (une vitrine n'« expire » pas, un prospect n'a pas d'« hôte »)
    → un ton unique, valable dans les deux cas, en FR/EN/ES."""
    return f"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>Lien non valable</title>
<link rel="stylesheet" href="{versioned('/guide/guide.css')}">
</head>
<body>
<div class="wrap notfound">
  <div class="nf-card">
    <div class="nf-emoji">⌛</div>
    <h1>Ce lien n'est plus valable</h1>
    <p>Demandez un lien à jour à la personne qui vous l'a envoyé.</p>
    <p lang="en">This link is no longer valid — please ask the person who sent it
       to you for an up-to-date link.</p>
    <p lang="es">Este enlace ya no es válido. Pídele un enlace actualizado a la
       persona que te lo envió.</p>
  </div>
</div>
</body>
</html>"""


def render_not_found() -> str:
    """Page 404 propre : token inconnu ou logement non publié (on ne révèle rien)."""
    return f"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>Guide introuvable</title>
<link rel="stylesheet" href="{versioned('/guide/guide.css')}">
</head>
<body>
<div class="wrap notfound">
  <div class="nf-card">
    <div class="nf-emoji">🧭</div>
    <h1>Guide introuvable</h1>
    <p>Ce lien n'est pas (ou plus) actif. Vérifiez l'adresse auprès de votre hôte,
       ou demandez-lui un nouveau lien.</p>
  </div>
</div>
</body>
</html>"""
