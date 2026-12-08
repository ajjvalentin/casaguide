-- ============================================================================
-- CasaGuide — Schéma PostgreSQL (v1.0)
-- Aligné sur le cahier des charges v1.0 (§4, §5, §7, §8)
-- Prérequis : PostgreSQL 15+, extensions postgis et pgcrypto
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS postgis;      -- géométrie, distances, index spatiaux
CREATE EXTENSION IF NOT EXISTS pgcrypto;     -- chiffrement des données sensibles
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";  -- génération d'UUID

-- ============================================================================
-- 1. COMPTES ET ABONNEMENTS (multi-tenant)
-- ============================================================================

CREATE TABLE owners (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    email           TEXT NOT NULL UNIQUE,
    password_hash   TEXT,                          -- NULL si OAuth uniquement
    oauth_provider  TEXT,                          -- 'google' | NULL
    oauth_sub       TEXT,                          -- identifiant OAuth
    full_name       TEXT NOT NULL,
    company_name    TEXT,                          -- conciergeries
    phone           TEXT,
    locale          TEXT NOT NULL DEFAULT 'fr',    -- langue du back-office
    email_verified  BOOLEAN NOT NULL DEFAULT FALSE,
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE plans (
    id              TEXT PRIMARY KEY,              -- 'free' | 'solo' | 'pro'
    name            TEXT NOT NULL,
    max_properties  INT,                           -- NULL = illimité
    enrich_quota    INT NOT NULL,                  -- enrichissements IA / mois / logement
    price_month_cts INT NOT NULL,                  -- prix en centimes
    features        JSONB NOT NULL DEFAULT '{}',   -- flags : multilingue, stats, marque blanche…
    stripe_price_id TEXT,                           -- Price Stripe synchronisé (V2-05b, NULL pour 'free')
    addon_property_price_cts INT,                   -- add-on « logement supplémentaire » (V2-18b ; NULL = pas d'add-on)
    addon_stripe_price_id    TEXT                   -- Price Stripe de l'add-on (V2-18b, écrit par le sync)
);

CREATE TABLE subscriptions (
    id                     UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    owner_id               UUID NOT NULL REFERENCES owners(id) ON DELETE CASCADE,
    plan_id                TEXT NOT NULL REFERENCES plans(id),
    stripe_customer_id     TEXT,
    stripe_subscription_id TEXT,
    status                 TEXT NOT NULL DEFAULT 'trialing',
                           -- trialing | active | past_due | canceled
    trial_ends_at          TIMESTAMPTZ,        -- échéance de l'essai (V2-18a ; NULL hors essai)
    reminder_7d_sent_at    TIMESTAMPTZ,        -- relance d'essai J-7 expédiée (V2-18a, idempotence)
    reminder_2d_sent_at    TIMESTAMPTZ,        -- relance d'essai J-2 expédiée (V2-18a, idempotence)
    addon_qty              INT NOT NULL DEFAULT 0,   -- logements supplémentaires (V2-18b ; écrit SEULEMENT par le webhook)
    staff_grandfathered    BOOL NOT NULL DEFAULT false, -- grand-père du guide équipe (V2-18b ; true = comptes migrés avant V2-18b)
    current_period_end     TIMESTAMPTZ,
    scheduled_plan_id      TEXT REFERENCES plans(id),  -- offre programmée à l'échéance (V2-18e ; NULL = aucune ; écrit SEULEMENT par le webhook)
    scheduled_change_at    TIMESTAMPTZ,                -- date d'effet du changement programmé (V2-18e ; fin de période)
    created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_subscriptions_owner ON subscriptions(owner_id);

-- Journal d'idempotence des webhooks Stripe (V2-05b) : un event.id déjà présent
-- est ignoré silencieusement (Stripe rejoue ses événements). Le webhook est la
-- seule source de vérité du status/plan_id/current_period_end des abonnements.
CREATE TABLE stripe_events (
    id           TEXT PRIMARY KEY,                   -- event.id Stripe (evt_...)
    type         TEXT NOT NULL,
    received_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    processed_at TIMESTAMPTZ
);

-- ============================================================================
-- 2. LOGEMENTS
-- ============================================================================

CREATE TABLE properties (
    id               UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    owner_id         UUID NOT NULL REFERENCES owners(id) ON DELETE CASCADE,
    name             TEXT NOT NULL,                -- nom interne ("Villa Mar Azul")
    -- Adresse structurée
    address_line1    TEXT NOT NULL,
    address_line2    TEXT,
    postal_code      TEXT,
    city             TEXT NOT NULL,
    region           TEXT,
    country_code     CHAR(2) NOT NULL,             -- ISO 3166-1 ('ES', 'FR'…)
    -- Géolocalisation (source du calcul des distances)
    geom             GEOMETRY(Point, 4326),        -- rempli par le géocodage
    geocode_source   TEXT,                         -- 'nominatim' | 'google' | 'manual'
    geocode_accuracy TEXT,                         -- 'rooftop' | 'street' | 'city'
    -- Ancrage d'un guide voyageur (V2-96b, migration 048) : comment le tunnel a obtenu
    -- le point. NULL = inconnu (repli sur geocode_accuracy).
    anchor_kind      TEXT CHECK (anchor_kind IN ('address', 'placed', 'neighborhood')),
    -- Copie d'un guide voyageur (V2-96e, migration 049) : id du guide RÉELLEMENT généré
    -- dont cette fiche recopie le contenu ; NULL = guide généré. Sans clé étrangère
    -- (une copie orpheline ne doit jamais redevenir candidate du cache).
    cloned_from      UUID,
    -- Lieu du point (V2-97, migration 051) — colonnes SYSTÈME, issues du géocodage
    -- inverse à la génération ; `city`/adresse saisis ne sont jamais réécrits.
    official_commune      TEXT,                    -- commune officielle (« Orihuela »)
    official_commune_norm TEXT,                    -- sa forme normalisée (clé)
    place_label           TEXT,                    -- « La Zenia, Orihuela »
    -- Faits de secteur retenus par la génération ({fact_type: area_facts.id}) : le
    -- guide affiche EXACTEMENT ceux-là (NULL = fiche antérieure, lecture par nom).
    area_fact_ids         JSONB,
    -- Étape d'un guide voyageur publié (V2-102a, migration 054) : 'preview' = aperçu
    -- publié pendant la génération, 'complete' = guide complet ; NULL sinon.
    guest_stage           TEXT CHECK (guest_stage IN ('preview', 'complete')),
    -- Guide de QUALIFICATION d'un pays (V2-111, migration 057) : id du passage
    -- (`guest_qualifications`) qui l'a fait naître ; NULL = guide ordinaire. Jamais
    -- source de copie. Sans clé étrangère (comme `cloned_from`).
    qualification_id      UUID,
    -- Publication
    guide_token      TEXT NOT NULL UNIQUE
                     DEFAULT encode(gen_random_bytes(16), 'hex'), -- lien secret 128 bits
    -- Second lien secret, distinct du lien voyageur : cahier de préparation de
    -- l'équipe d'entretien (§M-13). Même mécanique que guide_token (128 bits).
    staff_token      TEXT NOT NULL UNIQUE
                     DEFAULT encode(gen_random_bytes(16), 'hex'),
    -- Lien VITRINE (V2-23c) : prospect/annonce/démo. N'expose JAMAIS un secret
    -- réel (valeurs d'exemple). Généré à la demande (NULL tant que non partagé).
    showcase_token   TEXT UNIQUE,
    access_mode      TEXT NOT NULL DEFAULT 'link',
                     -- 'link' (MVP) | 'pin' | 'stay_dates' (V2)
    access_pin_hash  TEXT,                         -- si access_mode = 'pin'
    status           TEXT NOT NULL DEFAULT 'draft',-- draft | published | archived
    default_lang     TEXT NOT NULL DEFAULT 'fr',   -- langue source du contenu
    published_langs  TEXT[] NOT NULL DEFAULT '{}', -- langues traduites publiées
    -- Contact voyageur (§4.D)
    contact_name     TEXT,
    contact_phone    TEXT,
    contact_whatsapp TEXT,
    contact_email    TEXT,
    contact_backup   TEXT,                         -- contact de secours (voisin…)
    -- Réglementaire (§4.I)
    tourism_license  TEXT,                         -- n° VT/VUT en Espagne
    -- Heures standard du calendrier des séjours (V2-23a) — NULL sur un séjour = ces heures
    default_checkin_time  TIME NOT NULL DEFAULT '15:00',
    default_checkout_time TIME NOT NULL DEFAULT '10:00',
    -- Règles d'entretien du logement (V2-23b, §1.1) — jamais en dur (invariant 8).
    -- Défaut applicatif posé à la création (api/care.default_care_rules) : linge,
    -- ménage en cours de séjour, welcome pack, tranches d'âge & équipement suggéré,
    -- effort de rotation en hommes-heures. Voir db/migrations/017.
    care_rules       JSONB NOT NULL DEFAULT '{}'::jsonb,
    -- Envoi automatique du guide 7 jours avant l'arrivée (V2-23d volet 2) —
    -- interrupteur par logement, défaut ACTIVÉ. Le planificateur J-7 (timer
    -- quotidien, ops/send_guides.py) n'envoie que si ce drapeau est vrai.
    auto_send_guide  BOOLEAN NOT NULL DEFAULT TRUE,
    -- Guide voyageur auto-généré (V2-54) : fiche possédée par l'owner système,
    -- publiée automatiquement, servie amputée (Autour + Urgences). Exclue des
    -- listings/quotas propriétaires. FALSE = fiche propriétaire normale.
    guest_guide      BOOLEAN NOT NULL DEFAULT FALSE,
    -- Guide de DÉMONSTRATION de la vitrine (V2-58) : un guest_guide dédié, exclu du
    -- cache anti-abus, régénérable. Jamais un guide client.
    demo             BOOLEAN NOT NULL DEFAULT FALSE,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_properties_owner ON properties(owner_id);
CREATE INDEX idx_properties_geom  ON properties USING GIST(geom);
CREATE INDEX idx_properties_cloned_from ON properties(cloned_from) WHERE cloned_from IS NOT NULL;

-- Journal des générations de guides voyageur (V2-54, anti-abus) : limites par
-- e-mail / par IP. Voir db/migrations/035.
CREATE TABLE guest_guide_generations (
    id           UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    email        TEXT,
    ip           TEXT,
    property_id  UUID REFERENCES properties(id) ON DELETE SET NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_guest_gen_email ON guest_guide_generations(email, created_at);
CREATE INDEX idx_guest_gen_ip    ON guest_guide_generations(ip, created_at);

-- Commandes de l'offre « Guide Voyageur » (V2-54 Mission B) : paiement one-shot
-- Stripe sans compte. Le webhook est la seule source de vérité (génération après
-- paiement confirmé). Le `token` est la clé du parcours sans compte (suivi/reprise/
-- renvoi), jamais le guide_token du guide. Voir db/migrations/036.
CREATE TABLE guest_guide_orders (
    id                UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    token             TEXT NOT NULL UNIQUE DEFAULT encode(gen_random_bytes(16), 'hex'),
    stripe_session_id TEXT UNIQUE,
    email             TEXT NOT NULL,
    lang              TEXT NOT NULL DEFAULT 'fr',
    ip                TEXT,
    city              TEXT NOT NULL,
    country_code      CHAR(2) NOT NULL,
    address_line1     TEXT,
    postal_code       TEXT,
    region            TEXT,
    lat               DOUBLE PRECISION,
    lon               DOUBLE PRECISION,
    -- Ancrage choisi dans le tunnel (V2-96b, migration 048) : address|placed|neighborhood.
    anchor_kind       TEXT CHECK (anchor_kind IN ('address', 'placed', 'neighborhood')),
    status            TEXT NOT NULL DEFAULT 'pending',  -- pending|paid|generating|done|failed|held (V2-107)
    property_id       UUID REFERENCES properties(id) ON DELETE SET NULL,
    guide_token       TEXT,
    error             TEXT,
    paid_at           TIMESTAMPTZ,
    delivered_at      TIMESTAMPTZ,
    quality_notes     TEXT,                      -- ce qui manque au guide servi (V2-57)
    -- V2-107 (migration 056) : commande RETENUE (guide incomplet) et ses relances.
    held_at           TIMESTAMPTZ,               -- première mise en retenue
    hold_attempts     INT NOT NULL DEFAULT 0,    -- relances différées faites
    hold_next_at      TIMESTAMPTZ,               -- prochaine relance (NULL = aucune)
    hold_reason       TEXT,                      -- pannes restantes (exploitant)
    hold_email_at     TIMESTAMPTZ,               -- courriel d'information envoyé
    hold_exhausted_at TIMESTAMPTZ,               -- dernier essai fait, main à l'exploitant
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_guest_orders_email ON guest_guide_orders(email, created_at);
CREATE INDEX IF NOT EXISTS idx_guest_orders_held
    ON guest_guide_orders (hold_next_at) WHERE status = 'held';

-- Mémoire de secteur des picks éditoriaux « sorties » (V2-56c) : la découverte web
-- accumule au lieu d'échantillonner. Voir db/migrations/038.
CREATE TABLE editorial_picks (
    id            UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    country_code  CHAR(2) NOT NULL,
    city          TEXT NOT NULL,
    city_norm     TEXT NOT NULL,
    name          TEXT NOT NULL,
    name_norm     TEXT NOT NULL,
    category      TEXT NOT NULL,               -- restaurant | bar | cafe
    reason        TEXT,
    source_url    TEXT,
    verified_on   TEXT,
    geom          GEOMETRY(Point, 4326) NOT NULL,
    phone         TEXT,
    website       TEXT,
    locality      TEXT,
    name_local    TEXT,                         -- nom en écriture d'origine (V2-66b)
    first_seen    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen     TIMESTAMPTZ NOT NULL DEFAULT now(),
    sector_fact_id UUID                         -- marqueur `reputed_sorties` du secteur (V2-97)
);
CREATE UNIQUE INDEX ux_editorial_picks
    ON editorial_picks(sector_fact_id, category, name_norm)
 WHERE sector_fact_id IS NOT NULL;
CREATE INDEX idx_editorial_picks_sector
    ON editorial_picks(country_code, city_norm, last_seen);

-- Données sensibles chiffrées au niveau applicatif (§8) : le backend chiffre
-- (AES-GCM, clé hors base) avant insertion ; la base ne voit que du bytea.
CREATE TABLE property_secrets (
    property_id  UUID PRIMARY KEY REFERENCES properties(id) ON DELETE CASCADE,
    wifi_ssid    TEXT,                             -- legacy : miroir du réseau n°1 (M-15)
    wifi_pass_enc BYTEA,                           -- legacy : chiffré, miroir du réseau n°1
    wifi_networks_enc BYTEA,                       -- liste [{label,ssid,pass}] chiffrée (M-15)
    keybox_code_enc BYTEA,                         -- chiffré
    keybox_notes TEXT,                             -- emplacement, instructions
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Co-gestionnaires (V2) — prévu dès maintenant pour éviter une migration lourde
CREATE TABLE property_members (
    property_id UUID NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    owner_id    UUID NOT NULL REFERENCES owners(id) ON DELETE CASCADE,
    role        TEXT NOT NULL DEFAULT 'editor',    -- editor | viewer
    PRIMARY KEY (property_id, owner_id)
);

-- Calendrier des séjours (V2-23a) — voir db/migrations/014_calendar.sql pour le détail.
-- Flux iCal du logement (multi-flux). `ical_url_enc` est un SECRET (chiffré AES,
-- même régime que le wifi) : l'URL iCal donne accès au calendrier complet du bien.
CREATE TABLE property_calendars (
    id               UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    property_id      UUID NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    platform         TEXT NOT NULL DEFAULT 'other'
                     CHECK (platform IN ('airbnb', 'vrbo', 'booking', 'other')),
    ical_url_enc     BYTEA NOT NULL,               -- URL iCal chiffrée (secret)
    last_sync_at     TIMESTAMPTZ,
    last_sync_status TEXT,                          -- 'ok' | 'error' | NULL
    sync_error       TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_calendars_property ON property_calendars(property_id);

-- Séjours (importés par UID iCal ou saisis directement). Intervalle semi-ouvert
-- [starts_on, ends_on) : ends_on = jour du départ ; deux séjours qui se touchent
-- (départ = arrivée) ne se chevauchent pas (rotation). Un import disparu → status
-- 'cancelled' (jamais supprimé). Les champs manuels (nom/contact/heures/notes/nature)
-- ne sont jamais écrasés par une sync ; idempotence par (calendar_id, external_uid).
-- `nature` = SÉMANTIQUE (pilote la préparation) ; `status` = CYCLE DE VIE. « occupé »
-- = nature IN ('reservation','private') — voir db/migrations/015 (V2-23b).
CREATE TABLE bookings (
    id            UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    property_id   UUID NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    calendar_id   UUID REFERENCES property_calendars(id) ON DELETE SET NULL,
    starts_on     DATE NOT NULL,                    -- arrivée
    ends_on       DATE NOT NULL,                    -- départ (exclusif : dernière nuit = ends_on - 1)
    checkin_time  TIME,                             -- NULL = heure standard du logement
    checkout_time TIME,                             -- NULL = heure standard du logement
    luggage_drop_time  TIME,                        -- dépôt de bagages avant l'entrée
    luggage_until_time TIME,                        -- consigne de bagages après le départ
    source        TEXT NOT NULL DEFAULT 'direct'
                  CHECK (source IN ('airbnb', 'vrbo', 'booking', 'direct', 'other')),
    external_uid  TEXT,                             -- UID iCal (NULL si saisie directe)
    guest_name    TEXT,
    -- Lien de SÉJOUR (V2-23c) : personnalisé, rattachement certain des demandes,
    -- expire J+7 après le départ. Généré à la demande (NULL tant que non partagé).
    stay_token    TEXT UNIQUE,
    -- Surcharge du code de boîte à clés pour CE séjour (V2-23c volet 2, migration
    -- 024) : chiffrée AES (même régime que property_secrets, invariant 5). NULL =
    -- pas de surcharge → code du logement. Servie UNIQUEMENT par /b/{stay_token}/
    -- secrets → meurt à J+8 avec la page ; /g/ sert toujours le code du logement.
    keybox_code_enc BYTEA,
    guest_contact TEXT,                             -- legacy fourre-tout (repli tant que phone/email vides)
    -- Coordonnées séparées (V2-23b, §3.0) : le téléphone est une ACTION (tel:/
    -- WhatsApp cliquable pour un rendez-vous), l'email en est une autre (mailto:,
    -- lien du guide). guest_lang = langue du locataire (?lang=xx du guide, abord
    -- par l'équipe) — proposée depuis les langues PUBLIÉES, jamais en dur.
    guest_phone   TEXT,
    guest_email   TEXT,
    guest_lang    TEXT,
    notes         TEXT,
    -- Voyageurs (V2-23b, §1.0) — non transportés par l'iCal, saisis à la main.
    -- La checklist d'équipe est QUANTIFIÉE à partir de ces champs (draps/pack pour
    -- N). NULL = non renseigné → hypothèse pessimiste + relance (§0.6). Le nombre
    -- d'enfants se déduit de la longueur de children_ages (âges à l'arrivée).
    guest_count   INT,
    children_ages INT[],
    -- Rattachement d'un bloc miroir à son séjour (jamais supprimé, juste masqué).
    linked_booking_id UUID REFERENCES bookings(id) ON DELETE SET NULL,
    -- Dates ajustées à la main (V2-23g, migration 026) : dès que le propriétaire
    -- déplace les dates d'un séjour IMPORTÉ, dates_overridden passe TRUE et la
    -- synchro cesse de les rafraîchir (les dates ajustées font foi partout —
    -- rotations, planning, envoi J-7). feed_starts_on/feed_ends_on gardent la
    -- trace des DERNIÈRES dates du flux (mémorisées à chaque synchro) pour signaler
    -- une divergence (« le flux indique désormais autre chose »). NULL = jamais
    -- synchronisé depuis l'ajout des colonnes.
    dates_overridden BOOLEAN NOT NULL DEFAULT FALSE,
    feed_starts_on DATE,
    feed_ends_on   DATE,
    nature        TEXT NOT NULL DEFAULT 'unqualified'
                  CHECK (nature IN ('reservation', 'private', 'works', 'unavailable', 'unqualified')),
    status        TEXT NOT NULL DEFAULT 'active'
                  CHECK (status IN ('active', 'cancelled')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_bookings_property ON bookings(property_id);
CREATE INDEX idx_bookings_property_dates ON bookings(property_id, starts_on, ends_on);
CREATE INDEX idx_bookings_linked ON bookings(linked_booking_id)
    WHERE linked_booking_id IS NOT NULL;
CREATE UNIQUE INDEX idx_bookings_calendar_uid ON bookings(calendar_id, external_uid)
    WHERE calendar_id IS NOT NULL AND external_uid IS NOT NULL;

-- Catalogue de demandes particulières par logement (V2-23b, §1.2) — lit bébé,
-- chaise haute, parasol, lit d'appoint… Amorcé à la création du logement,
-- personnalisable. `is_active` désactive sans supprimer (garde l'historique).
CREATE TABLE property_request_types (
    id          UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    property_id UUID NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    code        TEXT NOT NULL,                    -- 'lit_bebe', 'chaise_haute'…
    label       TEXT NOT NULL,                    -- libellé affiché (FR)
    sort_order  INT  NOT NULL DEFAULT 0,
    is_active   BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_request_types_property ON property_request_types(property_id);
CREATE UNIQUE INDEX idx_request_types_property_code
    ON property_request_types(property_id, code);

-- Demandes rattachées à un séjour (V2-23b, §1.2). `origin='guest'` = demande du
-- voyageur (volet 3). `label` recopie le libellé du type → survit à sa suppression.
CREATE TABLE booking_requests (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    booking_id      UUID NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
    request_type_id UUID REFERENCES property_request_types(id) ON DELETE SET NULL,
    label           TEXT,
    quantity        INT NOT NULL DEFAULT 1,
    note            TEXT,
    origin          TEXT NOT NULL DEFAULT 'owner'
                    CHECK (origin IN ('owner', 'guest')),
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'accepted', 'declined')),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_booking_requests_booking ON booking_requests(booking_id);

-- Traçage des envois du guide par le backend (V2-23d, §1). Une ligne par envoi
-- « Envoyer par Holaguia » RÉUSSI (jamais sur échec) : mémoire du dernier envoi
-- (fenêtre d'envoi + socle de l'automatisation J-7, volet 2). booking_id NULL
-- pour un envoi de vitrine (kind='showcase').
CREATE TABLE guide_sends (
    id          UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    property_id UUID NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    booking_id  UUID REFERENCES bookings(id) ON DELETE SET NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('stay', 'showcase')),
    lang        TEXT NOT NULL,
    recipient   TEXT NOT NULL,
    -- Origine de l'envoi : 'manual' (fenêtre du back-office), 'auto' (planificateur
    -- J-7, V2-23d volet 2) ou 'whatsapp_assisted' (« Marquer envoyé » du J-7 assisté
    -- WhatsApp, V2-32 volet 1 — geste déclaratif : wa.me ne confirme rien). Le
    -- registre reste le verrou d'idempotence : une ligne kind='stay' (quelle que soit
    -- l'origine) empêche tout autre envoi (email automatique du lendemain compris).
    origin      TEXT NOT NULL DEFAULT 'manual'
                CHECK (origin IN ('manual', 'auto', 'whatsapp_assisted')),
    sent_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_guide_sends_property ON guide_sends(property_id, sent_at DESC);
CREATE INDEX idx_guide_sends_booking ON guide_sends(booking_id, sent_at DESC);

-- Registre des relances du planificateur d'envoi (V2-36 pièce 1). Une relance part
-- UNE FOIS par séjour et par motif (verrou UNIQUE (booking_id, code)) — jamais une
-- par jour ; même modèle que guide_sends. La pastille calendrier reste, elle,
-- calculée au rendu (care.missing_info) et n'a pas besoin de ce registre.
CREATE TABLE guide_reminders (
    id          UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    property_id UUID NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    booking_id  UUID NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
    code        TEXT NOT NULL,            -- motif de relance (ex. 'lang_missing')
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (booking_id, code)
);

-- ============================================================================
-- 3. STRUCTURE DU GUIDE — sections pré-définies (§4)
-- ============================================================================

-- Catalogue des sections (la checklist du cahier des charges).
-- Alimenté par un seed : A_checkin, A_checkout, A_keybox, B_wifi, C_trash,
-- D_emergency, D_hospital, E_taxi, E_food_delivery, F_restaurants, G_market…
CREATE TABLE section_templates (
    code         TEXT PRIMARY KEY,                 -- 'A_checkin', 'C_trash'…
    chapter      TEXT NOT NULL,                    -- 'A'..'I' (§4 du CdC)
    sort_order   INT  NOT NULL,
    icon         TEXT,
    name_i18n    JSONB NOT NULL,                   -- {"fr": "Arrivée", "en": "Check-in"…}
    description_i18n JSONB NOT NULL DEFAULT '{}',  -- aide à la saisie pour le propriétaire
    field_schema JSONB NOT NULL DEFAULT '{}',      -- schéma des champs structurés attendus
    ai_enrichable BOOLEAN NOT NULL DEFAULT FALSE,  -- section pré-remplissable par l'IA
    is_sensitive  BOOLEAN NOT NULL DEFAULT FALSE,  -- masquée tant que non authentifié (V2)
    -- Public cible de la section (M-13) : le guide voyageur ('guest') ou le
    -- cahier de préparation de l'équipe d'entretien ('staff'). Une section 'staff'
    -- ne sort JAMAIS sur /g ; une section 'guest' ne sort JAMAIS sur /s.
    audience      TEXT NOT NULL DEFAULT 'guest'    -- 'guest' | 'staff'
);

-- Instance d'une section pour un logement donné
CREATE TABLE property_sections (
    id            UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    property_id   UUID NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    template_code TEXT REFERENCES section_templates(code),
                  -- NULL = section personnalisée créée par le propriétaire
    custom_title  TEXT,                            -- pour les sections personnalisées
    sort_order    INT NOT NULL DEFAULT 0,
    is_visible    BOOLEAN NOT NULL DEFAULT TRUE,   -- masquer une section non pertinente
    title_override TEXT,                           -- titre de rubrique personnalisé (V2-42) ; NULL = nom du modèle
    -- Contenu dans la langue source du logement :
    content       JSONB NOT NULL DEFAULT '{}',     -- champs structurés (selon field_schema)
    body_md       TEXT,                            -- texte libre (Markdown)
    completed     BOOLEAN NOT NULL DEFAULT FALSE,  -- pour l'indicateur de complétude
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (property_id, template_code)
);
CREATE INDEX idx_psections_property ON property_sections(property_id);

-- Registre des langues du produit (V2-21a) — source unique de vérité des langues
-- offertes. Le produit n'offre JAMAIS que les langues `status='published'`
-- (invariant 8 étendu aux langues) : aucune liste de langues en dur ailleurs.
-- Seed dans seed.sql / migration 019. `register_note` = consigne de registre
-- (vouvoiement…) imposée au modèle à la génération.
CREATE TABLE languages (
    code        TEXT PRIMARY KEY,                  -- 'fr', 'en', 'es', 'nl'…
    name_native TEXT NOT NULL,                     -- 'Français', 'Shqip'…
    status      TEXT NOT NULL DEFAULT 'draft'
                CHECK (status IN ('draft','in_review','published')),
    sort_order  INT  NOT NULL DEFAULT 0,
    register_note TEXT
);

-- Traductions des libellés STATIQUES du produit (V2-21a, volet 2). UNE seule
-- source de vérité des libellés traduits par (langue, clé). Les libellés FR/EN/ES
-- restent portés par le code (guide_page._UI…) et le seed (name_i18n) ; cette
-- table ne porte QUE les langues supplémentaires (nl/de/it/sq…), superposées au
-- rendu SSR pour toute langue publiée. Clés = inventaire i18n/inventory.json.
CREATE TABLE ui_translations (
    lang        TEXT NOT NULL REFERENCES languages(code) ON DELETE CASCADE,
    key         TEXT NOT NULL,
    text        TEXT NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (lang, key)
);
CREATE INDEX idx_ui_translations_lang ON ui_translations(lang);

-- Traductions stockées (§9) — régénérées à chaque modification de la source
CREATE TABLE section_translations (
    section_id  UUID NOT NULL REFERENCES property_sections(id) ON DELETE CASCADE,
    lang        TEXT NOT NULL,                     -- 'en', 'es', 'de', 'nl'…
    content     JSONB NOT NULL DEFAULT '{}',
    body_md     TEXT,
    title_override TEXT,                            -- titre de rubrique traduit (V2-42) ; NULL = repli source
    is_stale    BOOLEAN NOT NULL DEFAULT FALSE,    -- source modifiée depuis la traduction
    reviewed_by_owner BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (section_id, lang)
);

-- Photos et documents (façade, boîte à clés, notices PDF…)
CREATE TABLE media (
    id          UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    property_id UUID NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    section_id  UUID REFERENCES property_sections(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL DEFAULT 'photo',     -- photo | pdf
    storage_key TEXT NOT NULL,                     -- clé S3
    caption     TEXT,
    sort_order  INT NOT NULL DEFAULT 0,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_media_property ON media(property_id);

-- Photo de couverture du logement (V2-30) : image de « façade » commerciale servie
-- hors du guide (vignette des emails, og-image des liens partagés). Déclarée ici,
-- APRÈS `media`, car `properties` (plus haut) précède la table `media`. Un média de
-- couverture peut être sans section (média du logement) — il ne fuit alors dans
-- aucun rendu de section. ON DELETE SET NULL : suppression du média → repli gracieux.
ALTER TABLE properties
    ADD COLUMN cover_media_id UUID REFERENCES media(id) ON DELETE SET NULL;

-- ============================================================================
-- 4. POINTS D'INTÉRÊT (POI) — enrichissement et carte (§5, §6)
-- ============================================================================

CREATE TABLE poi_categories (
    code       TEXT PRIMARY KEY,     -- 'hospital','pharmacy','police','supermarket',
                                     -- 'market','mall','restaurant','bar','beach',
                                     -- 'taxi','babysitter','food_delivery','bus_stop',
                                     -- 'atm','bakery','laundry','activity','airport'…
    chapter    TEXT NOT NULL,        -- rattachement au chapitre du guide ('C','D','E','F','G','H')
    name_i18n  JSONB NOT NULL,
    icon       TEXT,
    map_color  TEXT,
    default_radius_m INT NOT NULL,   -- rayon de recherche PRÉFÉRÉ (pharmacie 2000, hôpital 25000…)
    max_radius_m INT,                -- rayon MAXIMAL de complétion en rural (V2-44) : au-delà de la
                                     -- préférence, on complète avec les plus proches jusqu'à MIN_RESULTS.
                                     -- NULL = pas d'escalade (rayon fixe : parking, arrêt de bus, aéroport)
    travel_mode TEXT                 -- mode de trajet préféré (V2-24) : 'driving' (toujours voiture, ex. station-service),
                                     -- 'walking' (à pied si raisonnable, ex. plage), NULL = auto selon distance
      CHECK (travel_mode IN ('driving', 'walking'))
);

CREATE TABLE pois (
    id             UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    property_id    UUID NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    category_code  TEXT NOT NULL REFERENCES poi_categories(code),
    name           TEXT NOT NULL,
    geom           GEOMETRY(Point, 4326) NOT NULL,
    address        TEXT,
    locality       TEXT,                            -- commune / localité du lieu (addr:city), V2-38
    phone          TEXT,
    website        TEXT,
    opening_hours  TEXT,                           -- format OSM ou texte libre
    price_level    SMALLINT,                       -- 1-4, optionnel
    cuisine        TEXT,                            -- type de cuisine (tag OSM normalisé, M-16)
    subtype        TEXT,                            -- sous-type sport/loisir (OSM sport|leisure), V2-71
    weekday        SMALLINT CHECK (weekday BETWEEN 1 AND 7),  -- jour du marché (1=lundi ISO), V2-33
    weekday_note   TEXT,                            -- précision du jour (« été seulement »…), V2-33
    completion_meta JSONB,                          -- provenance de la complétion auto (tel/site/horaires), V2-07 volet 2
    description_md TEXT,                           -- rédigé par l'IA ou le propriétaire
    owner_comment  TEXT,                           -- le "coup de cœur" personnel (§4.F)
    -- Distances pré-calculées (cache — aucun appel API côté voyageur)
    dist_walk_m    INT, walk_min  INT,
    dist_drive_m   INT, drive_min INT,
    -- Traçabilité (§5.2)
    source         TEXT NOT NULL,                  -- 'osm' | 'google' | 'claude' | 'owner'
    source_ref     TEXT,                           -- osm node id, google place id…
    fetched_at     TIMESTAMPTZ,
    -- Workflow de validation (§5.1 étape 5)
    status         TEXT NOT NULL DEFAULT 'suggested',
                   -- suggested | approved | edited | rejected
    -- Provenance par champ (V2-91, migration 042) : colonnes dont la valeur courante
    -- vient d'un humain (noms admis = enrich.locks.LOCKABLE_FIELDS) ; qui a statué et quand.
    human_fields   TEXT[] NOT NULL DEFAULT '{}'
                   CONSTRAINT pois_human_fields_check
                   CHECK (human_fields <@ ARRAY['category_code', 'name', 'address', 'locality',
                                                'phone', 'website', 'opening_hours', 'cuisine',
                                                'weekday', 'weekday_note', 'description_md',
                                                'owner_comment', 'geom']::text[]),
    status_by      TEXT CONSTRAINT pois_status_by_check
                   CHECK (status_by IN ('owner', 'judge', 'system')),   -- NULL = suggested (personne n'a statué) ; system : doublon retiré (047)
    status_at      TIMESTAMPTZ,                    -- date de la dernière décision de statut
    -- Revérification planifiée (V2-93, migration 044) : dernier contrôle par identifiant
    -- auprès de la source (fetched_at = date de moisson) et ce que la source en dit.
    last_checked_at    TIMESTAMPTZ,
    source_state       TEXT CONSTRAINT pois_source_state_check
                       CHECK (source_state IN ('ok', 'closed', 'missing', 'requalified')),
                       -- NULL = jamais contrôlé ; 'requalified' (V2-94, migration 045) :
                       -- l'élément existe mais ne correspond plus à la catégorie
    source_state_since TIMESTAMPTZ,                -- depuis quand la source est dans cet état
    -- V2-94 (migration 045) : dernière TENTATIVE de contrôle, aboutie ou non (Overture
    -- hors cache) ; `last_checked_at` = dernier contrôle RÉUSSI.
    last_attempt_at    TIMESTAMPTZ,
    -- V2-94b (migration 046) : étiquettes OSM au dernier contrôle réussi (NULL = jamais
    -- relevé) — la requalification compare deux relevés, jamais les règles du jour seules.
    source_tags        JSONB,
    sort_order     INT NOT NULL DEFAULT 0,
    -- V2-96f (migration 050) : FALSE = fiche SANS emplacement physique (service en ligne
    -- ou téléphonique). `geom` vaut alors le point de SON logement et n'est jamais
    -- affiché : ni pastille, ni itinéraire, ni distance.
    has_location   BOOLEAN NOT NULL DEFAULT TRUE,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_pois_property        ON pois(property_id);
CREATE INDEX idx_pois_property_status ON pois(property_id, status);
CREATE INDEX idx_pois_geom            ON pois USING GIST(geom);
CREATE INDEX idx_pois_refresh_due     ON pois(property_id, last_checked_at)
    WHERE status IN ('approved', 'edited') AND source IN ('osm', 'overture')
      AND source_ref IS NOT NULL;

-- Traductions des descriptions de POI
CREATE TABLE poi_translations (
    poi_id     UUID NOT NULL REFERENCES pois(id) ON DELETE CASCADE,
    lang       TEXT NOT NULL,
    description_md TEXT,
    owner_comment  TEXT,
    is_stale   BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (poi_id, lang)
);

-- Données pays/commune générées par l'IA (numéros d'urgence, règles de tri,
-- réglementation bruit) — mutualisables entre logements d'une même zone
-- V2-97 (migration 051) : retrouvés par le LIEU — réglementaires par commune officielle
-- (`commune_norm`, une référence par clé), géographiques par proximité (`geom`, rayon
-- fonction de la densité). Plus d'unicité par nom de commune saisi.
CREATE TABLE area_facts (
    id           UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    country_code CHAR(2) NOT NULL,
    admin_area   TEXT,                             -- commune (lisible) ; NULL = national
    fact_type    TEXT NOT NULL,                    -- 'emergency_numbers' | 'waste_rules' | 'noise_rules'
    content      JSONB NOT NULL,
    source       TEXT,
    fetched_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    geom         GEOMETRY(Point, 4326),            -- point de collecte (fait géographique)
    density      INT,                              -- densité mesurée à la collecte
    commune_norm TEXT,                             -- clé d'un fait réglementaire
    superseded_at TIMESTAMPTZ,                     -- doublon hérité, conservé non lu
    legacy_key   BOOLEAN NOT NULL DEFAULT FALSE    -- ligne d'avant V2-97 (lecture par nom)
);
CREATE UNIQUE INDEX ux_area_facts_commune
    ON area_facts(country_code, commune_norm, fact_type)
 WHERE commune_norm IS NOT NULL AND superseded_at IS NULL;
CREATE INDEX idx_area_facts_geog
    ON area_facts USING gist ((geom::geography))
 WHERE geom IS NOT NULL AND superseded_at IS NULL;

-- ============================================================================
-- 5. PIPELINE D'ENRICHISSEMENT — suivi et coûts (§5)
-- ============================================================================

CREATE TABLE enrichment_jobs (
    id           UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    property_id  UUID NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    trigger      TEXT NOT NULL DEFAULT 'manual',   -- manual | initial | refresh
    status       TEXT NOT NULL DEFAULT 'pending',  -- pending | running | done | failed
    steps        JSONB NOT NULL DEFAULT '{}',      -- état par étape (geocode, overpass, claude, osrm)
    error        TEXT,
    started_at   TIMESTAMPTZ,
    finished_at  TIMESTAMPTZ,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_enrich_property ON enrichment_jobs(property_id);

-- Comptabilité des coûts API par logement (pilotage de la marge, §5.2)
CREATE TABLE api_costs (
    id          BIGSERIAL PRIMARY KEY,
    property_id UUID REFERENCES properties(id) ON DELETE SET NULL,
    job_id      UUID REFERENCES enrichment_jobs(id) ON DELETE SET NULL,
    provider    TEXT NOT NULL,                     -- 'anthropic' | 'google' | 'deepl'…
    operation   TEXT NOT NULL,                     -- 'enrich' | 'translate' | 'geocode'
    units       INT NOT NULL DEFAULT 1,            -- tokens, requêtes…
    cost_cts    NUMERIC(10,4) NOT NULL DEFAULT 0,  -- coût en centimes
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ============================================================================
-- 6. CONSULTATION VOYAGEUR — statistiques anonymes (§3.1, §8 RGPD)
-- ============================================================================

CREATE TABLE guide_views (
    id           BIGSERIAL PRIMARY KEY,
    property_id  UUID NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    section_code TEXT,                             -- NULL = page d'accueil / carte
    lang         TEXT,
    visitor_hash TEXT,                             -- hash journalier anonymisé (pas d'IP stockée)
    viewed_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_views_property_date ON guide_views(property_id, viewed_at);

-- Signalement d'information obsolète par un voyageur (V2)
CREATE TABLE issue_reports (
    id          UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    property_id UUID NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    section_id  UUID REFERENCES property_sections(id) ON DELETE SET NULL,
    poi_id      UUID REFERENCES pois(id) ON DELETE SET NULL,
    message     TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'open',      -- open | resolved | dismissed
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Journal des recherches d'aide (V2-31 volet 3a, migration 027). Chaque recherche
-- de l'index d'aide du back-office est tracée ; le taux de zéro-résultat
-- (results_count = 0) est la métrique de santé de l'index. Écriture best-effort
-- côté API (un échec de journal ne casse jamais la recherche, purement front).
CREATE TABLE help_searches (
    id            BIGSERIAL PRIMARY KEY,
    owner_id      UUID NOT NULL REFERENCES owners(id) ON DELETE CASCADE,
    query         TEXT NOT NULL,
    results_count INT  NOT NULL,
    searched_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_help_searches_results ON help_searches(results_count, searched_at DESC);

-- ============================================================================
-- 7. UTILITAIRES
-- ============================================================================

-- Mise à jour automatique de updated_at
CREATE OR REPLACE FUNCTION set_updated_at() RETURNS trigger AS $$
BEGIN NEW.updated_at = now(); RETURN NEW; END;
$$ LANGUAGE plpgsql;

DO $$
DECLARE t TEXT;
BEGIN
  FOREACH t IN ARRAY ARRAY['owners','subscriptions','properties','property_sections','pois']
  LOOP
    EXECUTE format(
      'CREATE TRIGGER trg_%s_updated BEFORE UPDATE ON %I
       FOR EACH ROW EXECUTE FUNCTION set_updated_at()', t, t);
  END LOOP;
END $$;

-- V2-93 (migration 044) : sur `pois`, `updated_at` reste la date de la dernière
-- modification RÉELLE : une écriture dont SEULES les colonnes de contrôle changent de
-- valeur (revérification sans changement) ne le bouge pas. Toute autre écriture le pose,
-- comme avant (y compris une écriture qui ne change aucune valeur). V2-94 (migration
-- 045) : `last_attempt_at` rejoint les colonnes de contrôle ; V2-94b (046) : `source_tags`.
DROP TRIGGER IF EXISTS trg_pois_updated ON pois;
CREATE TRIGGER trg_pois_updated BEFORE UPDATE ON pois
    FOR EACH ROW
    WHEN ((to_jsonb(OLD) - ARRAY['last_checked_at', 'last_attempt_at', 'source_state',
                                 'source_state_since', 'source_tags'])
              IS DISTINCT FROM
          (to_jsonb(NEW) - ARRAY['last_checked_at', 'last_attempt_at', 'source_state',
                                 'source_state_since', 'source_tags'])
          OR (OLD.last_checked_at, OLD.last_attempt_at, OLD.source_state,
              OLD.source_state_since, OLD.source_tags)
              IS NOT DISTINCT FROM
             (NEW.last_checked_at, NEW.last_attempt_at, NEW.source_state,
              NEW.source_state_since, NEW.source_tags))
    EXECUTE FUNCTION set_updated_at();

-- Exemple de requête clé (guide voyageur) : POI approuvés triés par distance
-- SELECT p.*, ST_Distance(p.geom::geography, pr.geom::geography) AS dist_m
-- FROM pois p JOIN properties pr ON pr.id = p.property_id
-- WHERE p.property_id = :pid AND p.status IN ('approved','edited')
-- ORDER BY p.category_code, dist_m;

-- ============================================================================
-- 8. JOURNAL DES MODIFICATIONS (V2-92, migration 043 — source de vérité : la migration)
-- ============================================================================
CREATE TABLE IF NOT EXISTS content_changes (
    id          BIGSERIAL PRIMARY KEY,
    -- Suppression des données d'un logement = suppression de son journal.
    property_id UUID REFERENCES properties(id) ON DELETE CASCADE,
    entity      TEXT NOT NULL DEFAULT 'poi'
                CHECK (entity IN ('poi', 'area_fact')),   -- area_fact : V2-93
    entity_id   UUID NOT NULL,                  -- SANS FK : survit à la suppression de la fiche
    action      TEXT NOT NULL
                CHECK (action IN ('create', 'update', 'status', 'delete', 'revert')),
    field       TEXT,                           -- colonne (update, status, revert d'un champ)
    -- Valeur avant / après. create/delete : instantané complet de la fiche ;
    -- status : {status, status_by, status_at} ; geom : {"lat":…, "lon":…}.
    old_value   JSONB,
    new_value   JSONB,
    actor       TEXT NOT NULL
                CHECK (actor IN ('system', 'judge', 'owner', 'support')),
    source      TEXT,                           -- repris de la fiche au moment de l'écriture
    source_ref  TEXT,
    job_id      UUID REFERENCES enrichment_jobs(id) ON DELETE SET NULL,
    batch_id    UUID,
    reverts_id  BIGINT REFERENCES content_changes(id),   -- ligne `revert` : la modification annulée
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_content_changes_property ON content_changes(property_id, created_at);
CREATE INDEX IF NOT EXISTS idx_content_changes_entity   ON content_changes(entity_id);
CREATE INDEX IF NOT EXISTS idx_content_changes_batch    ON content_changes(batch_id);
-- Une modification ne s'annule qu'UNE fois (garantie en base, même sous concurrence).
CREATE UNIQUE INDEX IF NOT EXISTS uq_content_changes_reverts
    ON content_changes(reverts_id) WHERE reverts_id IS NOT NULL;

-- Instantané d'une fiche : toutes ses colonnes, `geom` en {"lat","lon"}. Sert au
-- journal (create/delete) ET aux comparaisons du retour arrière (même représentation).
CREATE OR REPLACE FUNCTION journal_poi_snapshot(p pois) RETURNS jsonb
LANGUAGE sql STABLE AS $$
    SELECT (to_jsonb(p) - 'geom')
           || jsonb_build_object('geom', CASE WHEN p.geom IS NULL THEN NULL
                   ELSE jsonb_build_object('lat', ST_Y(p.geom), 'lon', ST_X(p.geom)) END)
$$;

CREATE OR REPLACE FUNCTION journal_pois() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    -- Colonnes suivies = enrich.locks.LOCKABLE_FIELDS, puis les colonnes suivies HORS
    -- champs verrouillables = enrich.journal.EXTRA_TRACKED (V2-94 : `source_ref`, le
    -- rattachement à un remplaçant) — garde par test ; `status` à part.
    tracked CONSTANT text[] := ARRAY['category_code', 'name', 'address', 'locality',
                                     'phone', 'website', 'opening_hours', 'cuisine',
                                     'weekday', 'weekday_note', 'description_md',
                                     'owner_comment', 'geom',
                                     'source_ref'];
    retained CONSTANT text[] := ARRAY['approved', 'edited'];
    v_actor  text   := COALESCE(NULLIF(current_setting('holaguia.actor', true), ''), 'system');
    v_batch  uuid   := NULLIF(current_setting('holaguia.batch_id', true), '')::uuid;
    v_job    uuid   := NULLIF(current_setting('holaguia.job_id', true), '')::uuid;
    v_rev    bigint := NULLIF(current_setting('holaguia.reverts_id', true), '')::bigint;
    o jsonb;
    n jsonb;
    f text;
BEGIN
    IF TG_OP = 'INSERT' THEN
        -- Création : seulement si la fiche naît retenue (lieu saisi à la main), ou
        -- recréation par une annulation de suppression.
        IF v_rev IS NULL AND NOT (NEW.status = ANY (retained)) THEN
            RETURN NULL;
        END IF;
        INSERT INTO content_changes (property_id, entity, entity_id, action, field,
                                     old_value, new_value, actor, source, source_ref,
                                     job_id, batch_id, reverts_id)
        VALUES (NEW.property_id, 'poi', NEW.id,
                CASE WHEN v_rev IS NULL THEN 'create' ELSE 'revert' END, NULL,
                NULL, journal_poi_snapshot(NEW), v_actor, NEW.source, NEW.source_ref,
                v_job, v_batch, v_rev);
        RETURN NULL;
    END IF;

    IF TG_OP = 'DELETE' THEN
        IF v_rev IS NULL AND NOT (OLD.status = ANY (retained)) THEN
            RETURN NULL;
        END IF;
        -- Suppression EN CASCADE du logement : son journal part avec lui, on n'en
        -- écrit pas un nouveau (la clé étrangère le refuserait d'ailleurs).
        IF NOT EXISTS (SELECT 1 FROM properties WHERE id = OLD.property_id) THEN
            RETURN NULL;
        END IF;
        INSERT INTO content_changes (property_id, entity, entity_id, action, field,
                                     old_value, new_value, actor, source, source_ref,
                                     job_id, batch_id, reverts_id)
        VALUES (OLD.property_id, 'poi', OLD.id,
                CASE WHEN v_rev IS NULL THEN 'delete' ELSE 'revert' END, NULL,
                journal_poi_snapshot(OLD), NULL, v_actor, OLD.source, OLD.source_ref,
                v_job, v_batch, v_rev);
        RETURN NULL;
    END IF;

    -- UPDATE — changement de statut : toujours.
    IF OLD.status IS DISTINCT FROM NEW.status THEN
        INSERT INTO content_changes (property_id, entity, entity_id, action, field,
                                     old_value, new_value, actor, source, source_ref,
                                     job_id, batch_id, reverts_id)
        VALUES (NEW.property_id, 'poi', NEW.id,
                CASE WHEN v_rev IS NULL THEN 'status' ELSE 'revert' END, 'status',
                jsonb_build_object('status', OLD.status, 'status_by', OLD.status_by,
                                   'status_at', OLD.status_at),
                jsonb_build_object('status', NEW.status, 'status_by', NEW.status_by,
                                   'status_at', NEW.status_at),
                v_actor, NEW.source, NEW.source_ref, v_job, v_batch, v_rev);
    END IF;

    -- Champs suivis : seulement si la fiche est retenue avant OU après l'écriture
    -- (une annulation est toujours tracée), une ligne par champ qui change vraiment.
    IF v_rev IS NULL AND NOT (OLD.status = ANY (retained))
                     AND NOT (NEW.status = ANY (retained)) THEN
        RETURN NULL;
    END IF;
    o := journal_poi_snapshot(OLD);
    n := journal_poi_snapshot(NEW);
    FOREACH f IN ARRAY tracked LOOP
        IF (o -> f) IS DISTINCT FROM (n -> f) THEN
            INSERT INTO content_changes (property_id, entity, entity_id, action, field,
                                         old_value, new_value, actor, source, source_ref,
                                         job_id, batch_id, reverts_id)
            VALUES (NEW.property_id, 'poi', NEW.id,
                    CASE WHEN v_rev IS NULL THEN 'update' ELSE 'revert' END, f,
                    o -> f, n -> f, v_actor, NEW.source, NEW.source_ref,
                    v_job, v_batch, v_rev);
        END IF;
    END LOOP;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS trg_pois_journal ON pois;
CREATE TRIGGER trg_pois_journal
    AFTER INSERT OR UPDATE OR DELETE ON pois
    FOR EACH ROW EXECUTE FUNCTION journal_pois();

-- ============================================================================
-- 9. FILE DE VALIDATION DES LIEUX (V2-94, migration 045 — source de vérité : la migration)
-- ============================================================================
-- File de validation (V2-94). `kind` : 'removal' seulement pour l'instant.
CREATE TABLE IF NOT EXISTS poi_reviews (
    id                 BIGSERIAL PRIMARY KEY,
    property_id        UUID NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    poi_id             UUID NOT NULL REFERENCES pois(id) ON DELETE CASCADE,
    kind               TEXT NOT NULL DEFAULT 'removal'
                       CONSTRAINT poi_reviews_kind_check CHECK (kind IN ('removal')),
    reason             TEXT NOT NULL
                       CONSTRAINT poi_reviews_reason_check
                       CHECK (reason IN ('missing', 'closed', 'requalified', 'duplicate',
                                         'criteria')),   -- criteria : V2-94b (046)
    -- L'épisode de la source auquel la demande se rapporte (pois.source_state_since à
    -- l'ouverture) : un « garder » vaut pour cet épisode, pas pour le suivant.
    source_state_since TIMESTAMPTZ,
    -- Constat, candidats remplaçants écartés et pourquoi, vérification web, gardes,
    -- would_auto_apply, identifiant de la ligne de journal d'un retrait appliqué.
    evidence           JSONB NOT NULL DEFAULT '{}'::jsonb,
    judge_verdict      TEXT CONSTRAINT poi_reviews_judge_verdict_check
                       CHECK (judge_verdict IN ('remove', 'keep')),   -- NULL = non consulté
    judge_confidence   REAL CONSTRAINT poi_reviews_judge_confidence_check
                       CHECK (judge_confidence BETWEEN 0 AND 1),
    judge_reason       TEXT,
    must_ask_owner     BOOLEAN NOT NULL DEFAULT FALSE,
    state              TEXT NOT NULL DEFAULT 'pending'
                       CONSTRAINT poi_reviews_state_check
                       CHECK (state IN ('pending', 'auto_applied', 'accepted', 'dismissed',
                                        'obsolete', 'merged')),   -- merged : V2-95 (047)
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at        TIMESTAMPTZ,
    resolved_by        TEXT CONSTRAINT poi_reviews_resolved_by_check
                       CHECK (resolved_by IN ('judge', 'owner', 'system'))
);
CREATE INDEX IF NOT EXISTS idx_poi_reviews_property ON poi_reviews(property_id, state);
CREATE INDEX IF NOT EXISTS idx_poi_reviews_poi      ON poi_reviews(poi_id);
-- Une seule demande en attente par (fiche, nature) — garantie en base.
CREATE UNIQUE INDEX IF NOT EXISTS uq_poi_reviews_pending
    ON poi_reviews(poi_id, kind) WHERE state = 'pending';

-- ============================================================================
-- MÉMOIRE PAR LIEU (V2-99b, migration 052) — description courte d'un lieu et ses
-- traductions, rangées PAR LIEU (jamais par type de guide). Alimentée UNIQUEMENT par la
-- sortie des appels de génération (describe_pois, traducteur) : aucun texte humain.
-- Identité : (ref_source, ref, category_code) pour une référence mondiale (osm,
-- overture) ; pays + catégorie + nom normalisé + proximité pour un lieu web (ref NULL).
-- Jamais supprimée par le pipeline : périmée ou invalidée, une ligne n'est plus lue.
-- ============================================================================
CREATE TABLE IF NOT EXISTS place_memory (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    country_code    CHAR(2) NOT NULL,
    category_code   TEXT NOT NULL,
    ref_source      TEXT,
    ref             TEXT,
    name            TEXT NOT NULL,
    name_norm       TEXT NOT NULL,
    geom            GEOMETRY(Point, 4326),
    description_md  TEXT,                          -- NULL = rien à dire
    input_hash      TEXT NOT NULL,
    prompt_v        INT NOT NULL,
    model           TEXT,
    described_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    invalidated_at  TIMESTAMPTZ,
    invalidated_why TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT place_memory_ref_pair CHECK ((ref_source IS NULL) = (ref IS NULL)),
    CONSTRAINT place_memory_invalidated_why_check CHECK (
        invalidated_why IS NULL
        OR invalidated_why IN ('closed', 'missing', 'requalified', 'purge'))
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_place_memory_ref
    ON place_memory (ref_source, ref, category_code) WHERE ref IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_place_memory_geog
    ON place_memory USING gist ((geom::geography)) WHERE geom IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_place_memory_name
    ON place_memory (country_code, category_code, name_norm) WHERE ref IS NULL;

CREATE TABLE IF NOT EXISTS place_memory_translations (
    place_id        UUID NOT NULL REFERENCES place_memory(id),
    lang            TEXT NOT NULL,
    description_md  TEXT NOT NULL,
    source_hash     TEXT NOT NULL,
    prompt_v        INT NOT NULL,
    translated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (place_id, lang)
);
CREATE INDEX IF NOT EXISTS idx_pois_place_memory
    ON pois ((completion_meta->'_place_memory'->>'id'))
 WHERE completion_meta ? '_place_memory';

-- V2-99c (migration 053) : traductions mémorisées du coup de cœur d'un pick éditorial
-- (`editorial_picks.reason`), par pick et par langue. Détail : la migration.
CREATE TABLE IF NOT EXISTS editorial_pick_translations (
    pick_id         UUID NOT NULL REFERENCES editorial_picks(id) ON DELETE CASCADE,
    lang            TEXT NOT NULL,
    reason          TEXT NOT NULL,
    source_hash     TEXT NOT NULL,
    prompt_v        INT NOT NULL,
    translated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (pick_id, lang)
);
CREATE INDEX IF NOT EXISTS idx_pois_editorial_pick
    ON pois ((completion_meta->'_editorial'->>'pick_id'))
 WHERE completion_meta->'_editorial' ? 'pick_id';

-- V2-106 (migration 055) : registre des pays du guide voyageur (on ne vend que là où
-- l'on sait livrer), son journal, et les demandes « Mon pays n'est pas dans la liste ».
-- Les pays ouverts au départ (ES, CH) sont inscrits par la migration. Détail : la migration.
CREATE TABLE IF NOT EXISTS guest_countries (
    country_code  CHAR(2) PRIMARY KEY
                  CONSTRAINT guest_countries_code_check CHECK (country_code ~ '^[A-Z]{2}$'),
    status        TEXT NOT NULL
                  CONSTRAINT guest_countries_status_check
                  CHECK (status IN ('open', 'validating', 'closed')),
    note          TEXT,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- V2-107 (migration 056) : guides consécutifs retenus (coupe-circuit).
    held_streak   INT NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS guest_country_events (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    country_code  CHAR(2) NOT NULL,
    at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    old_status    TEXT,
    new_status    TEXT NOT NULL,
    reason        TEXT,
    origin        TEXT NOT NULL
                  CONSTRAINT guest_country_events_origin_check
                  CHECK (origin IN ('ops', 'migration', 'qualification', 'coupe-circuit'))
);
CREATE INDEX IF NOT EXISTS guest_country_events_country_idx
    ON guest_country_events (country_code, at DESC);
CREATE TABLE IF NOT EXISTS guest_country_requests (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    country_code  CHAR(2) NOT NULL,
    place         TEXT,
    email         TEXT NOT NULL,
    lang          TEXT,
    ip            TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS guest_country_requests_once_idx
    ON guest_country_requests (country_code, lower(email));
CREATE INDEX IF NOT EXISTS guest_country_requests_ip_idx
    ON guest_country_requests (ip, created_at);

-- V2-111 (migration 057) : banc de qualification par pays — passages et lieux d'essai
-- (rien n'écrit dans le registre des pays). Détail : la migration.
CREATE TABLE IF NOT EXISTS guest_qualifications (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    country_code    CHAR(2) NOT NULL
                    CONSTRAINT guest_qualifications_code_check
                    CHECK (country_code ~ '^[A-Z]{2}$'),
    started_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at     TIMESTAMPTZ,
    -- running : en cours (ou interrompu — repris par la commande suivante) ;
    -- done : rapport rendu ; stopped : arrêt propre (plafond de coût) ; failed : erreur.
    state           TEXT NOT NULL DEFAULT 'running'
                    CONSTRAINT guest_qualifications_state_check
                    CHECK (state IN ('running', 'done', 'stopped', 'failed')),
    -- Verdict des contrôles AUTOMATIQUES (jamais un état du registre des pays).
    verdict         TEXT
                    CONSTRAINT guest_qualifications_verdict_check
                    CHECK (verdict IN ('vert', 'orange', 'rouge', 'non_concluant')),
    sites_source    TEXT NOT NULL DEFAULT 'data'
                    CONSTRAINT guest_qualifications_sites_source_check
                    CHECK (sites_source IN ('data', 'imposed')),
    max_cost_cts    NUMERIC(10,2) NOT NULL,
    cost_cts        NUMERIC(10,2) NOT NULL DEFAULT 0,
    data_versions   JSONB NOT NULL DEFAULT '{}',    -- release Overture, réglages du choix
    prompt_versions JSONB NOT NULL DEFAULT '{}',    -- versions des prompts et modèles
    selection       JSONB,                          -- chiffres qui ont conduit au choix
    report          JSONB,                          -- rapport complet (JSON)
    report_path     TEXT,                           -- fichier lisible hors dépôt
    error           TEXT
);
CREATE INDEX IF NOT EXISTS guest_qualifications_country_idx
    ON guest_qualifications (country_code, started_at DESC);

CREATE TABLE IF NOT EXISTS guest_qualification_sites (
    id                UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    qualification_id  UUID NOT NULL REFERENCES guest_qualifications(id) ON DELETE CASCADE,
    ord               SMALLINT NOT NULL,
    profile           TEXT NOT NULL
                      CONSTRAINT guest_qualification_sites_profile_check
                      CHECK (profile IN ('city', 'resort', 'village')),
    label             TEXT NOT NULL,
    lat               DOUBLE PRECISION NOT NULL,
    lon               DOUBLE PRECISION NOT NULL,
    why               JSONB NOT NULL DEFAULT '{}',  -- chiffres du choix (ou « imposé »)
    state             TEXT NOT NULL DEFAULT 'pending'
                      CONSTRAINT guest_qualification_sites_state_check
                      CHECK (state IN ('pending', 'generating', 'done', 'failed')),
    property_id       UUID,                         -- fiche générée (sans clé étrangère)
    started_at        TIMESTAMPTZ,
    finished_at       TIMESTAMPTZ,
    duration_s        NUMERIC(10,1),
    cost_cts          NUMERIC(10,2),
    held              BOOLEAN,
    checks            JSONB,                        -- résultats des contrôles
    error             TEXT,
    UNIQUE (qualification_id, ord)
);

CREATE INDEX IF NOT EXISTS idx_properties_qualification
    ON properties (qualification_id) WHERE qualification_id IS NOT NULL;
