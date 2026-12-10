"""Gabarits d'emails transactionnels (V2-08) — français, sobres.

Chaque fonction renvoie un `Email` (sujet + texte + HTML léger aux couleurs du
produit : sable `#FAF7F2`, encre `#1E2A32`, mer `#0E5A73`). Aucun secret n'est
inséré : seul le lien à usage unique (jeton à haute entropie) figure dans le
corps. Le HTML reste minimal (compatible clients mail) et se double toujours
d'une version texte lisible sans HTML.
"""
from __future__ import annotations

import html as _html

from . import i18n as _i18n
from .mailer import Email

# Palette produit (guide_preview.html)
_SAND = "#FAF7F2"
_INK = "#1E2A32"
_SEA = "#0E5A73"
_MUTED = "#5B6B72"

_BRAND = "Holaguia"


def _button(url: str, label: str) -> str:
    """Bouton d'action (table-based pour la compatibilité clients mail)."""
    safe = _html.escape(url, quote=True)
    return (
        f'<table role="presentation" cellspacing="0" cellpadding="0" '
        f'style="margin:24px 0;"><tr><td '
        f'style="border-radius:8px;background:{_SEA};">'
        f'<a href="{safe}" style="display:inline-block;padding:12px 22px;'
        f'font-family:Helvetica,Arial,sans-serif;font-size:15px;font-weight:600;'
        f'color:#ffffff;text-decoration:none;border-radius:8px;">{_html.escape(label)}</a>'
        f"</td></tr></table>"
    )


def _hero(image_url: str) -> str:
    """Photo d'en-tête (vignette du logement) — arrondie, pleine largeur de la
    carte. Table-based pour la compatibilité clients mail."""
    safe = _html.escape(image_url, quote=True)
    return (
        f'<img src="{safe}" alt="" width="100%" '
        f'style="display:block;width:100%;max-width:100%;height:auto;'
        f'border-radius:10px;margin:0 0 20px;object-fit:cover;">'
    )


def _shell(title: str, body_html: str, *, footer: str | None = None,
           hero_url: str | None = None) -> str:
    """Enveloppe HTML commune (identité sable/encre/mer). `hero_url` insère une
    vignette sous l'en-tête ; `footer` remplace le pied par défaut (« envoyé
    automatiquement… ») — les envois de guide ont un pied plus chaleureux."""
    hero = _hero(hero_url) if hero_url else ""
    foot = footer if footer is not None else (
        f"Ce message vous est envoyé automatiquement par {_html.escape(_BRAND)}. "
        f"Merci de ne pas y répondre.")
    return (
        f'<div style="margin:0;padding:24px;background:{_SAND};">'
        f'<div style="max-width:520px;margin:0 auto;background:#ffffff;'
        f'border-radius:12px;padding:32px;'
        f'font-family:Helvetica,Arial,sans-serif;color:{_INK};line-height:1.55;">'
        f'<div style="font-size:20px;font-weight:700;color:{_SEA};'
        f'margin-bottom:20px;">{_html.escape(_BRAND)}</div>'
        f"{hero}"
        f'<h1 style="font-size:19px;margin:0 0 14px;color:{_INK};">{_html.escape(title)}</h1>'
        f"{body_html}"
        f'<p style="font-size:13px;color:{_MUTED};margin-top:28px;">{foot}</p>'
        f"</div></div>"
    )


def _greeting(full_name: str | None) -> str:
    return f"Bonjour {full_name}," if full_name else "Bonjour,"


def reset_password_email(reset_url: str, full_name: str | None = None) -> Email:
    """Email de réinitialisation de mot de passe (lien valable 60 min, usage unique)."""
    hello = _greeting(full_name)
    subject = f"{_BRAND} — réinitialisation de votre mot de passe"

    text = (
        f"{hello}\n\n"
        "Vous avez demandé à réinitialiser le mot de passe de votre compte "
        f"{_BRAND}. Cliquez sur le lien ci-dessous pour choisir un nouveau mot "
        "de passe :\n\n"
        f"{reset_url}\n\n"
        "Ce lien est valable 60 minutes et ne peut servir qu'une seule fois.\n\n"
        "Si vous n'êtes pas à l'origine de cette demande, ignorez simplement cet "
        "email : votre mot de passe reste inchangé.\n\n"
        f"— L'équipe {_BRAND}"
    )

    body_html = (
        f'<p style="margin:0 0 12px;">{_html.escape(hello)}</p>'
        f'<p style="margin:0 0 12px;">Vous avez demandé à réinitialiser le mot de '
        f"passe de votre compte {_html.escape(_BRAND)}. Cliquez sur le bouton "
        "ci-dessous pour en choisir un nouveau :</p>"
        f"{_button(reset_url, 'Réinitialiser mon mot de passe')}"
        f'<p style="margin:0 0 12px;font-size:14px;color:{_MUTED};">Ce lien est '
        "valable <strong>60 minutes</strong> et ne peut servir qu'une seule fois.</p>"
        f'<p style="margin:0;font-size:14px;color:{_MUTED};">Si vous n\'êtes pas à '
        "l'origine de cette demande, ignorez cet email : votre mot de passe reste "
        "inchangé.</p>"
    )
    return Email(subject=subject, text=text, html=_shell(
        "Réinitialisation de votre mot de passe", body_html))


def verify_email(verify_url: str, full_name: str | None = None) -> Email:
    """Email de vérification d'adresse à l'inscription (lien valable 60 min)."""
    hello = _greeting(full_name)
    subject = f"{_BRAND} — confirmez votre adresse email"

    text = (
        f"{hello}\n\n"
        f"Bienvenue sur {_BRAND} ! Pour confirmer votre adresse email, cliquez "
        "sur le lien ci-dessous :\n\n"
        f"{verify_url}\n\n"
        "Ce lien est valable 60 minutes.\n\n"
        "Vous pouvez utiliser votre espace propriétaire dès maintenant : cette "
        "vérification nous aide simplement à garder votre compte en sécurité.\n\n"
        f"— L'équipe {_BRAND}"
    )

    body_html = (
        f'<p style="margin:0 0 12px;">{_html.escape(hello)}</p>'
        f'<p style="margin:0 0 12px;">Bienvenue sur {_html.escape(_BRAND)} ! '
        "Confirmez votre adresse email en cliquant sur le bouton ci-dessous :</p>"
        f"{_button(verify_url, 'Confirmer mon adresse')}"
        f'<p style="margin:0 0 12px;font-size:14px;color:{_MUTED};">Ce lien est '
        "valable <strong>60 minutes</strong>.</p>"
        f'<p style="margin:0;font-size:14px;color:{_MUTED};">Vous pouvez utiliser '
        "votre espace propriétaire dès maintenant : cette vérification nous aide "
        "simplement à garder votre compte en sécurité.</p>"
    )
    return Email(subject=subject, text=text, html=_shell(
        "Confirmez votre adresse email", body_html))


def _days_label(days_left: int) -> str:
    if days_left <= 1:
        return "demain" if days_left == 1 else "aujourd'hui"
    return f"dans {days_left} jours"


def trial_reminder_email(days_left: int, dashboard_url: str,
                         full_name: str | None = None) -> Email:
    """Relance de fin d'essai (V2-18a) : J-7 / J-2. Ton sobre, sans alarmisme —
    l'essai continue et les guides restent en ligne quoi qu'il arrive. `days_left`
    est le nombre de jours restants (7 ou 2)."""
    hello = _greeting(full_name)
    when = _days_label(days_left)
    subject = f"{_BRAND} — votre essai se termine {when}"

    text = (
        f"{hello}\n\n"
        f"Votre essai {_BRAND} se termine {when}. Vos guides d'accueil resteront "
        "en ligne, mais la modification de vos logements sera suspendue tant "
        "qu'une offre n'est pas choisie.\n\n"
        "Pour continuer à éditer vos guides sans interruption, choisissez votre "
        "offre ici :\n\n"
        f"{dashboard_url}\n\n"
        "Rien n'est perdu : à tout moment, souscrire réactive immédiatement "
        "l'accès complet à vos logements.\n\n"
        f"— L'équipe {_BRAND}"
    )

    body_html = (
        f'<p style="margin:0 0 12px;">{_html.escape(hello)}</p>'
        f'<p style="margin:0 0 12px;">Votre essai {_html.escape(_BRAND)} se '
        f"termine <strong>{_html.escape(when)}</strong>. Vos guides d'accueil "
        "resteront en ligne, mais la modification de vos logements sera suspendue "
        "tant qu'une offre n'est pas choisie.</p>"
        f"{_button(dashboard_url, 'Choisir mon offre')}"
        f'<p style="margin:0;font-size:14px;color:{_MUTED};">Rien n\'est perdu : '
        "souscrire réactive immédiatement l'accès complet à vos logements.</p>"
    )
    return Email(subject=subject, text=text, html=_shell(
        f"Votre essai se termine {when}", body_html))


def guest_service_request_email(*, property_name: str, service_label: str,
                                note: str | None, guest_name: str | None,
                                stay_label: str | None,
                                calendar_url: str,
                                full_name: str | None = None) -> Email:
    """Notification au propriétaire d'une demande de service du voyageur (V2-23b,
    §3.1). Sobre : la demande est **en attente** — le propriétaire l'accepte ou la
    refuse depuis son calendrier, où elle devient (si acceptée) une intervention
    visible par l'équipe. Aucun secret, aucune coordonnée dans le corps."""
    hello = _greeting(full_name)
    who = f" (séjour de {guest_name})" if guest_name else ""
    stay = f" — {stay_label}" if stay_label else ""
    subject = f"{_BRAND} — nouvelle demande d'un voyageur : {service_label}"

    note_text = f'\n\nMessage du voyageur :\n« {note} »' if note else ""
    text = (
        f"{hello}\n\n"
        f"Un voyageur de « {property_name} »{who}{stay} vient de demander : "
        f"{service_label}.{note_text}\n\n"
        "Cette demande est en attente. Vous pouvez l'accepter ou la refuser depuis "
        "votre calendrier ; une demande acceptée devient une intervention visible "
        "par votre équipe d'entretien :\n\n"
        f"{calendar_url}\n\n"
        f"— {_BRAND}"
    )

    note_html = (f'<p style="margin:0 0 12px;padding:12px 14px;background:{_SAND};'
                 f'border-radius:8px;font-style:italic;">'
                 f"« {_html.escape(note)} »</p>") if note else ""
    body_html = (
        f'<p style="margin:0 0 12px;">{_html.escape(hello)}</p>'
        f'<p style="margin:0 0 12px;">Un voyageur de <strong>'
        f'{_html.escape(property_name)}</strong>{_html.escape(who)}'
        f'{_html.escape(stay)} vient de demander : '
        f'<strong>{_html.escape(service_label)}</strong>.</p>'
        f"{note_html}"
        f"{_button(calendar_url, 'Voir la demande')}"
        f'<p style="margin:0;font-size:14px;color:{_MUTED};">Cette demande est '
        "<strong>en attente</strong>. Acceptez-la ou refusez-la depuis votre "
        "calendrier ; acceptée, elle devient une intervention visible par votre "
        "équipe d'entretien.</p>"
    )
    return Email(subject=subject, text=text, html=_shell(
        "Nouvelle demande d'un voyageur", body_html))


# ── Envoi du guide au voyageur / au prospect (V2-23d, volet 1) ───────────────
# Contrairement aux emails ci-dessus (transactionnels, propriétaire, restés FR),
# ces deux emails partent VERS le voyageur/prospect → ils sont LOCALISÉS. Les
# copies FR/EN/ES vivent ici (source du code) ; les langues supplémentaires
# (nl/de/it/sq) sont superposées depuis `ui_translations` via l'overlay i18n
# (clés `email.*`, générées plus tard — V2-29), avec repli FR sans trou. Les
# placeholders {property}/{name}/{start}/{end} sont substitués par le builder.
_EMAIL: dict[str, dict[str, str]] = {
    "fr": {
        "stay_subject": "Votre guide pour {property} — séjour du {start} au {end}",
        "stay_title": "Votre guide de séjour",
        "stay_hello": "Bonjour {name},",
        "stay_hello_generic": "Bonjour,",
        "stay_intro": "voici votre guide personnel pour votre séjour : arrivée et "
                      "accès, wifi, bonnes adresses, plages, numéros utiles — tout "
                      "y est, consultable hors connexion.",
        "showcase_subject": "Découvrez {property} en visite guidée",
        "showcase_title": "Votre visite guidée",
        "showcase_hello": "Bonjour,",
        "showcase_intro": "avant même de réserver, visitez {property} comme si vous "
                          "y étiez : le quartier, l'accès et le parking, les plages "
                          "et restaurants à proximité, les équipements — le guide "
                          "complet que reçoivent nos voyageurs.",
        "showcase_signoff": "À votre disposition pour toute question — au plaisir "
                            "de vous accueillir !",
        "button": "Ouvrir le guide",
        "footer": "Guide propulsé par Holaguia. Bon séjour !",
        "guest_subject": "Votre Guide Voyageur est prêt",
        "guest_title": "Votre guide des environs",
        "guest_intro": "merci ! Votre guide des environs est prêt : commerces, "
                       "restaurants, plages, numéros d'urgence — tout y est, "
                       "consultable hors connexion. Ajoutez-le à votre écran "
                       "d'accueil pour l'avoir sous la main tout le séjour.",
        "guest_resend_subject": "Votre Guide Voyageur (renvoi)",
        "guest_retry_subject": "Votre Guide Voyageur — une dernière étape",
        "guest_retry_title": "Une précision sur l'adresse",
        "guest_retry_intro": "votre paiement est bien reçu, merci ! Nous n'avons pas "
                             "pu situer l'adresse avec certitude. Ajustez le point sur "
                             "la carte (aucun nouveau paiement) et votre guide se "
                             "génère aussitôt.",
        "guest_retry_button": "Ajuster l'adresse",
        "guest_retry_subject_tech": "Votre Guide Voyageur — un incident de notre côté",
        "guest_retry_title_tech": "Un incident de notre côté",
        "guest_retry_intro_tech": "votre paiement est bien reçu, merci ! La préparation "
                                  "de votre guide a été interrompue par un incident "
                                  "technique de notre côté — votre adresse n'est pas en "
                                  "cause, vous n'avez rien à corriger. Relancez la "
                                  "préparation (aucun nouveau paiement) ; si cela se "
                                  "reproduit, répondez simplement à cet e-mail.",
        "guest_retry_button_tech": "Relancer la préparation",
        # V2-107 — guide RETENU (incomplet) : UN courriel d'information, sans action.
        "guest_hold_subject": "Votre Guide Voyageur — nous le finalisons",
        "guest_hold_title": "Nous finalisons votre guide",
        "guest_hold_intro": "votre paiement est bien reçu, merci ! La préparation de "
                            "votre guide prend plus de temps que prévu : nous le "
                            "finalisons. Vous le recevrez par e-mail dès qu'il est "
                            "complet — vous n'avez rien à faire.",
        "guest_hold_preview": "En attendant, l'aperçu de votre guide reste consultable :",
        "guest_hold_button": "Voir l'aperçu",
    },
    "en": {
        "stay_subject": "Your guide for {property} — stay from {start} to {end}",
        "stay_title": "Your stay guide",
        "stay_hello": "Hello {name},",
        "stay_hello_generic": "Hello,",
        "stay_intro": "here is your personal guide for your stay: arrival and "
                      "access, wifi, great local spots, beaches, useful numbers — "
                      "everything is here, available offline.",
        "showcase_subject": "Discover {property} on a guided tour",
        "showcase_title": "Your guided tour",
        "showcase_hello": "Hello,",
        "showcase_intro": "even before booking, explore {property} as if you were "
                          "already there: the neighbourhood, access and parking, "
                          "nearby beaches and restaurants, the amenities — the full "
                          "guide our guests receive.",
        "showcase_signoff": "I'm here for any questions — looking forward to "
                            "welcoming you!",
        "button": "Open the guide",
        "footer": "Guide powered by Holaguia. Enjoy your stay!",
        "guest_subject": "Your Travel Guide is ready",
        "guest_title": "Your guide to the area",
        "guest_intro": "thank you! Your guide to the area is ready: shops, "
                       "restaurants, beaches, emergency numbers — it's all here, "
                       "available offline. Add it to your home screen to keep it "
                       "handy throughout your stay.",
        "guest_resend_subject": "Your Travel Guide (resend)",
        "guest_retry_subject": "Your Travel Guide — one last step",
        "guest_retry_title": "A detail about the address",
        "guest_retry_intro": "your payment went through, thank you! We couldn't "
                             "pinpoint the address with certainty. Adjust the point "
                             "on the map (no new payment) and your guide is generated "
                             "right away.",
        "guest_retry_button": "Adjust the address",
        "guest_retry_subject_tech": "Your Travel Guide — a hiccup on our side",
        "guest_retry_title_tech": "A hiccup on our side",
        "guest_retry_intro_tech": "your payment went through, thank you! Preparing your "
                                  "guide was interrupted by a technical issue on our "
                                  "side — your address is not the problem, there is "
                                  "nothing to correct. Restart the preparation (no new "
                                  "payment); if it happens again, simply reply to this "
                                  "e-mail.",
        "guest_retry_button_tech": "Restart the preparation",
        # V2-107 — guide on HOLD (incomplete): ONE information e-mail, no action.
        "guest_hold_subject": "Your Travel Guide — we are finalising it",
        "guest_hold_title": "We are finalising your guide",
        "guest_hold_intro": "your payment has been received, thank you! Preparing "
                            "your guide is taking longer than expected: we are "
                            "finalising it. You will receive it by e-mail as soon as "
                            "it is complete — there is nothing you need to do.",
        "guest_hold_preview": "In the meantime, the preview of your guide is still "
                              "available:",
        "guest_hold_button": "See the preview",
    },
    "es": {
        "stay_subject": "Tu guía para {property} — estancia del {start} al {end}",
        "stay_title": "Tu guía de estancia",
        "stay_hello": "Hola {name}:",
        "stay_hello_generic": "Hola:",
        "stay_intro": "aquí tienes tu guía personal para tu estancia: llegada y "
                      "acceso, wifi, buenas direcciones, playas, números útiles — "
                      "todo está aquí, disponible sin conexión.",
        "showcase_subject": "Descubre {property} en una visita guiada",
        "showcase_title": "Tu visita guiada",
        "showcase_hello": "Hola:",
        "showcase_intro": "antes incluso de reservar, visita {property} como si ya "
                          "estuvieras allí: el barrio, el acceso y el aparcamiento, "
                          "las playas y restaurantes cercanos, los equipamientos — "
                          "la guía completa que reciben nuestros viajeros.",
        "showcase_signoff": "Quedo a tu disposición para cualquier pregunta. "
                            "¡Un placer darte la bienvenida!",
        "button": "Abrir la guía",
        "footer": "Guía con tecnología de Holaguia. ¡Feliz estancia!",
        "guest_subject": "Tu Guía de Viaje está lista",
        "guest_title": "Tu guía de la zona",
        "guest_intro": "¡gracias! Tu guía de la zona está lista: comercios, "
                       "restaurantes, playas, números de emergencia — todo está "
                       "aquí, disponible sin conexión. Añádela a tu pantalla de "
                       "inicio para tenerla a mano durante toda tu estancia.",
        "guest_resend_subject": "Tu Guía de Viaje (reenvío)",
        "guest_retry_subject": "Tu Guía de Viaje — un último paso",
        "guest_retry_title": "Un detalle sobre la dirección",
        "guest_retry_intro": "¡tu pago se ha recibido, gracias! No hemos podido "
                             "situar la dirección con certeza. Ajusta el punto en el "
                             "mapa (sin ningún pago nuevo) y tu guía se genera al "
                             "instante.",
        "guest_retry_button": "Ajustar la dirección",
        "guest_retry_subject_tech": "Tu Guía de Viaje — un incidente por nuestra parte",
        "guest_retry_title_tech": "Un incidente por nuestra parte",
        "guest_retry_intro_tech": "¡tu pago se ha recibido, gracias! La preparación de tu "
                                  "guía se interrumpió por un incidente técnico por "
                                  "nuestra parte — tu dirección no es el problema, no "
                                  "tienes nada que corregir. Reinicia la preparación "
                                  "(sin ningún pago nuevo); si vuelve a ocurrir, "
                                  "responde simplemente a este correo.",
        "guest_retry_button_tech": "Reiniciar la preparación",
        # V2-107 — guía RETENIDA (incompleta): UN correo informativo, sin acción.
        "guest_hold_subject": "Tu Guía de Viaje — la estamos finalizando",
        "guest_hold_title": "Estamos finalizando tu guía",
        "guest_hold_intro": "¡hemos recibido tu pago, gracias! La preparación de tu "
                            "guía está tardando más de lo previsto: la estamos "
                            "finalizando. La recibirás por correo en cuanto esté "
                            "completa — no tienes que hacer nada.",
        "guest_hold_preview": "Mientras tanto, la vista previa de tu guía sigue "
                              "disponible:",
        "guest_hold_button": "Ver la vista previa",
    },
}


def _et(lang: str, key: str) -> str:
    """Libellé d'email dans `lang` : overlay des langues publiées supplémentaires
    (V2-21a, `ui_translations`, clé `email.*`) d'abord, puis le code (FR/EN/ES),
    puis le FR (repli, jamais de trou). Même mécanique que `guide_page._t`."""
    return (_i18n.overlaid(_i18n.email_key(key))
            or _EMAIL.get(lang, {}).get(key) or _EMAIL["fr"][key])


def guide_stay_email(*, property_name: str, guest_name: str | None,
                     start: str, end: str, url: str, image_url: str,
                     lang: str = "fr") -> Email:
    """Email « Envoyer par Holaguia » pour un SÉJOUR (V2-23d). Accueil personnalisé
    (prénom si connu), vignette du logement, bouton vers le lien de séjour `/b/`
    (le `guide_token` éternel n'y figure jamais). `start`/`end` déjà formatés."""
    name = (guest_name or "").strip()
    hello = (_et(lang, "stay_hello").replace("{name}", name) if name
             else _et(lang, "stay_hello_generic"))
    lead = f"{hello} {_et(lang, 'stay_intro')}"
    button = _et(lang, "button")
    subject = (_et(lang, "stay_subject").replace("{property}", property_name)
               .replace("{start}", start).replace("{end}", end))
    text = f"{lead}\n\n{url}\n\n— {_BRAND}"
    body_html = (f'<p style="margin:0 0 12px;">{_html.escape(lead)}</p>'
                 f"{_button(url, button)}")
    return Email(subject=subject, text=text, html=_shell(
        _et(lang, "stay_title"), body_html,
        footer=_html.escape(_et(lang, "footer")), hero_url=image_url))


def guide_showcase_email(*, property_name: str, url: str, image_url: str,
                         lang: str = "fr") -> Email:
    """Email « Envoyer par Holaguia » pour la VITRINE (V2-23d) : outil de vente
    adressé à un prospect. Bouton vers le lien vitrine `/v/` (secrets d'exemple)."""
    intro = _et(lang, "showcase_intro").replace("{property}", property_name)
    lead = f"{_et(lang, 'showcase_hello')} {intro}"
    signoff = _et(lang, "showcase_signoff")
    button = _et(lang, "button")
    subject = _et(lang, "showcase_subject").replace("{property}", property_name)
    text = f"{lead}\n\n{url}\n\n{signoff}\n\n— {_BRAND}"
    body_html = (f'<p style="margin:0 0 12px;">{_html.escape(lead)}</p>'
                 f"{_button(url, button)}"
                 f'<p style="margin:0;">{_html.escape(signoff)}</p>')
    return Email(subject=subject, text=text, html=_shell(
        _et(lang, "showcase_title"), body_html,
        footer=_html.escape(_et(lang, "footer")), hero_url=image_url))


def guide_purchase_email(*, url: str, lang: str = "fr",
                         image_url: str | None = None,
                         resend: bool = False) -> Email:
    """Livraison de l'offre « Guide Voyageur » (V2-54 Mission B) : e-mail sans compte
    portant le lien du guide `/g/{token}`. `resend=True` → sujet « renvoi » (endpoint
    « renvoyer mon guide »)."""
    lead = f"{_et(lang, 'stay_hello_generic')} {_et(lang, 'guest_intro')}"
    button = _et(lang, "button")
    subject = _et(lang, "guest_resend_subject" if resend else "guest_subject")
    text = f"{lead}\n\n{url}\n\n— {_BRAND}"
    body_html = (f'<p style="margin:0 0 12px;">{_html.escape(lead)}</p>'
                 f"{_button(url, button)}")
    return Email(subject=subject, text=text, html=_shell(
        _et(lang, "guest_title"), body_html,
        footer=_html.escape(_et(lang, "footer")), hero_url=image_url))


def guide_retry_email(*, retry_url: str, lang: str = "fr",
                      kind: str = "address") -> Email:
    """Reprise après échec de génération (V2-54 Mission B, §3) : le paiement est
    acquis, AUCUN nouveau paiement. Aucune donnée de logement.

    V2-80 — CHAQUE MOTIF A SON MESSAGE. `address` (commune incohérente, ancrage trop
    imprécis) : ajuster le point. `technical` (tout le reste) : l'adresse n'est PAS en
    cause, on relance — jamais « précisez l'adresse » quand elle était juste (Seminyak,
    05/10 : le client a été mis sur une fausse piste)."""
    sfx = "_tech" if kind == "technical" else ""
    lead = f"{_et(lang, 'stay_hello_generic')} {_et(lang, 'guest_retry_intro' + sfx)}"
    button = _et(lang, "guest_retry_button" + sfx)
    subject = _et(lang, "guest_retry_subject" + sfx)
    text = f"{lead}\n\n{retry_url}\n\n— {_BRAND}"
    body_html = (f'<p style="margin:0 0 12px;">{_html.escape(lead)}</p>'
                 f"{_button(retry_url, button)}")
    return Email(subject=subject, text=text, html=_shell(
        _et(lang, "guest_retry_title" + sfx), body_html,
        footer=_html.escape(_et(lang, "footer"))))


def watchdog_restart_email(reason: str, when_utc: str) -> Email:
    """Alerte d'exploitation (OPS-3) envoyée au propriétaire de la plateforme après un
    redémarrage automatique par le watchdog local. La panne se lit dans la boîte, pas
    dans les journaux. `reason` = message humain déjà formé (« 3 échecs consécutifs
    /health (503 base) → casaguide redémarré ») ; `when_utc` = horodatage lisible."""
    subject = f"{_BRAND} — redémarrage automatique du serveur"
    text = (
        "Bonjour,\n\n"
        f"{_BRAND} s'est relancé seul à {when_utc} :\n"
        f"  {reason}\n\n"
        "Le site est reparti automatiquement (watchdog). Si tu reçois plusieurs de "
        "ces messages rapprochés, jette un œil au serveur (journalctl -u casaguide, "
        "ou -u casaguide-watchdog).\n\n"
        f"— Supervision {_BRAND}"
    )
    body_html = (
        '<p style="margin:0 0 12px;">Bonjour,</p>'
        f'<p style="margin:0 0 12px;">{_html.escape(_BRAND)} s\'est relancé seul à '
        f'<strong>{_html.escape(when_utc)}</strong> :</p>'
        f'<p style="margin:0 0 16px;padding:12px 14px;background:{_SAND};'
        f'border-radius:8px;font-size:14px;color:{_INK};">{_html.escape(reason)}</p>'
        f'<p style="margin:0;font-size:14px;color:{_MUTED};">Le site est reparti '
        "automatiquement (watchdog). Plusieurs alertes rapprochées → inspecter le "
        "serveur (<code>journalctl -u casaguide-watchdog</code>).</p>"
    )
    return Email(subject=subject, text=text, html=_shell(
        "Redémarrage automatique du serveur", body_html))


def watchdog_unreachable_open_email(*, since_utc: str, detail: str) -> Email:
    """Alerte d'exploitation (OPS-9) : le site est injoignable DE L'EXTÉRIEUR alors que
    l'application et Caddy répondent en local — le réseau du serveur manque. Le
    watchdog ne relance RIEN (une relance n'y peut rien et interrompt ce qui tourne).
    Souvent envoyée en retard : le réseau manque, justement."""
    subject = f"{_BRAND} — site injoignable de l'extérieur (serveur sain)"
    text = (
        "Bonjour,\n\n"
        f"Depuis {since_utc}, {_BRAND} ne répond plus par son adresse publique "
        f"({detail or 'échec /health'}), mais l'application et Caddy répondent "
        "normalement sur le serveur lui-même.\n\n"
        "C'est le réseau du serveur qui manque (adresse, DHCP, hébergeur) : le "
        "watchdog ne relance rien. Un second message dira quand le site est de "
        "nouveau joignable, et combien de temps cela a duré.\n\n"
        "À regarder : journalctl -u systemd-networkd, ip addr.\n\n"
        f"— Supervision {_BRAND}"
    )
    body_html = (
        '<p style="margin:0 0 12px;">Bonjour,</p>'
        f'<p style="margin:0 0 12px;">Depuis <strong>{_html.escape(since_utc)}</strong>, '
        f'{_html.escape(_BRAND)} ne répond plus par son adresse publique, mais '
        "l'application et Caddy répondent normalement sur le serveur lui-même.</p>"
        f'<p style="margin:0 0 16px;padding:12px 14px;background:{_SAND};'
        f'border-radius:8px;font-size:14px;color:{_INK};">'
        f"{_html.escape(detail or 'échec /health')}</p>"
        f'<p style="margin:0;font-size:14px;color:{_MUTED};">Le réseau du serveur '
        "manque : aucune relance. À regarder : <code>journalctl -u systemd-networkd"
        "</code>.</p>"
    )
    return Email(subject=subject, text=text, html=_shell(
        "Site injoignable de l'extérieur", body_html))


def watchdog_unreachable_close_email(*, since_utc: str, until_utc: str,
                                     duration: str) -> Email:
    """Fin d'un épisode « injoignable de l'extérieur » (OPS-9), avec sa durée."""
    subject = f"{_BRAND} — site de nouveau joignable ({duration})"
    text = (
        "Bonjour,\n\n"
        f"{_BRAND} est de nouveau joignable de l'extérieur depuis {until_utc}.\n"
        f"Coupure vue de l'extérieur : {since_utc} → {until_utc}, soit {duration}.\n\n"
        "L'application n'a pas été relancée (elle répondait en local).\n\n"
        f"— Supervision {_BRAND}"
    )
    body_html = (
        '<p style="margin:0 0 12px;">Bonjour,</p>'
        f'<p style="margin:0 0 12px;">{_html.escape(_BRAND)} est de nouveau joignable '
        f'de l\'extérieur depuis <strong>{_html.escape(until_utc)}</strong>.</p>'
        f'<p style="margin:0 0 16px;padding:12px 14px;background:{_SAND};'
        f'border-radius:8px;font-size:14px;color:{_INK};">'
        f"{_html.escape(since_utc)} → {_html.escape(until_utc)} — "
        f"<strong>{_html.escape(duration)}</strong></p>"
        f'<p style="margin:0;font-size:14px;color:{_MUTED};">L\'application n\'a pas '
        "été relancée (elle répondait en local).</p>"
    )
    return Email(subject=subject, text=text, html=_shell(
        "Site de nouveau joignable", body_html))


def offsite_backup_failed_email(reason: str, when_utc: str, local_file: str) -> Email:
    """Alerte d'exploitation (OPS-8) : la copie HORS SITE de la sauvegarde nocturne a
    échoué. Même patron que `watchdog_restart_email`. `reason` est un message humain
    déjà formé par `ops/offsite_copy.py` à partir d'une CLASSE d'erreur (rclone absent,
    configuration illisible, réseau, quota, vérification…) — jamais la sortie brute de
    rclone, jamais le contenu de la configuration. `local_file` = la sauvegarde locale,
    qui reste valable."""
    subject = f"{_BRAND} — copie hors site de la sauvegarde en échec"
    text = (
        "Bonjour,\n\n"
        f"La copie hors site de la sauvegarde a échoué ({when_utc}) :\n"
        f"  {reason}\n\n"
        f"La sauvegarde LOCALE reste valable : {local_file or '(aucune)'}.\n"
        "Mais tant que la copie n'est pas refaite, une perte du serveur emporterait "
        "la base ET ses sauvegardes.\n\n"
        "Diagnostic : journalctl -u casaguide-backup -n 50, puis\n"
        "  sudo -u casaguide /opt/casaguide/.venv/bin/python "
        "/opt/casaguide/ops/offsite_copy.py --dry-run\n\n"
        f"— Supervision {_BRAND}"
    )
    body_html = (
        '<p style="margin:0 0 12px;">Bonjour,</p>'
        '<p style="margin:0 0 12px;">La copie <strong>hors site</strong> de la '
        f'sauvegarde a échoué (<strong>{_html.escape(when_utc)}</strong>) :</p>'
        f'<p style="margin:0 0 16px;padding:12px 14px;background:{_SAND};'
        f'border-radius:8px;font-size:14px;color:{_INK};">{_html.escape(reason)}</p>'
        '<p style="margin:0 0 12px;">La sauvegarde locale reste valable : '
        f'<code>{_html.escape(local_file or "(aucune)")}</code>. Tant que la copie '
        "n'est pas refaite, une perte du serveur emporterait la base et ses "
        "sauvegardes.</p>"
        f'<p style="margin:0;font-size:14px;color:{_MUTED};">Diagnostic : '
        "<code>journalctl -u casaguide-backup -n 50</code>, puis "
        "<code>ops/offsite_copy.py --dry-run</code>.</p>"
    )
    return Email(subject=subject, text=text, html=_shell(
        "Copie hors site en échec", body_html))


def web_failures_alert_email(*, place: str, country: str, token: str,
                             job_status: str, failures: list[dict],
                             location: dict | None = None) -> Email:
    """Alerte d'exploitation (V2-104) : un guide voyageur s'est terminé avec au moins une
    collecte web en échec. UN e-mail par guide (jamais par collecte). Même patron que
    `watchdog_restart_email`. `failures` = `[{step, reason}]` (motifs déjà courts) ;
    `location` = résumé `steps.web_location` s'il y en a un. Le guide a été traité comme
    d'habitude (statut, publication, courriel au client inchangés) : l'e-mail le DIT."""
    short = (token or "?")[:8]
    subject = (f"{_BRAND} — guide {short} ({place}, {country}) : "
               f"{len(failures)} collecte(s) web perdue(s)")
    lines = "\n".join(f"  - {f.get('step')} : {f.get('reason')}" for f in failures)
    loc_txt = ""
    if location:
        loc_txt = (f"\nPays retiré de la recherche web : {location.get('country')} — "
                   f"{location.get('calls_without_location')} appel(s) partis sans lui, "
                   f"{location.get('retried_after_refusal')} relancé(s) après refus"
                   + (f" ; pays de rattachement utilisé : {location.get('parent')}"
                      if location.get("parent") else "") + ".\n")
    cmd = (f"sudo -u casaguide /opt/casaguide/.venv/bin/python "
           f"/opt/casaguide/ops/web_failures.py --rerun {short}")
    text = (
        "Bonjour,\n\n"
        f"Le guide voyageur {short} ({place}, {country}) s'est terminé "
        f"(job {job_status}) avec {len(failures)} collecte(s) web en échec :\n"
        f"{lines}\n{loc_txt}\n"
        "Le guide a été traité comme d'habitude (publication et courriel au client "
        "inchangés). Pour le relancer :\n"
        f"  {cmd}        (à blanc ; ajouter --run pour relancer)\n\n"
        f"— Supervision {_BRAND}"
    )
    items = "".join(
        f"<li><strong>{_html.escape(str(f.get('step')))}</strong> : "
        f"{_html.escape(str(f.get('reason')))}</li>" for f in failures)
    loc_html = (f'<p style="margin:0 0 12px;">{_html.escape(loc_txt.strip())}</p>'
                if loc_txt else "")
    body_html = (
        '<p style="margin:0 0 12px;">Bonjour,</p>'
        f'<p style="margin:0 0 12px;">Le guide voyageur <strong>{_html.escape(short)}'
        f'</strong> ({_html.escape(place)}, {_html.escape(country)}) s\'est terminé '
        f'(job {_html.escape(job_status)}) avec <strong>{len(failures)}</strong> '
        "collecte(s) web en échec :</p>"
        f'<ul style="margin:0 0 16px;padding:12px 14px 12px 32px;background:{_SAND};'
        f'border-radius:8px;font-size:14px;color:{_INK};">{items}</ul>'
        f"{loc_html}"
        '<p style="margin:0 0 12px;">Le guide a été traité comme d\'habitude '
        "(publication et courriel au client inchangés).</p>"
        f'<p style="margin:0;font-size:14px;color:{_MUTED};">Relance (à blanc, puis '
        f"<code>--run</code>) : <code>{_html.escape(cmd)}</code></p>"
    )
    return Email(subject=subject, text=text, html=_shell(
        "Collectes web en échec", body_html))


# ── V2-107 : guide voyageur RETENU (incomplet) ───────────────────────────────

def guide_hold_email(*, lang: str = "fr", preview_url: str | None = None) -> Email:
    """Courriel d'information au client à la PREMIÈRE mise en retenue de sa commande
    (V2-107) : « nous finalisons votre guide », aucune action demandée, l'aperçu s'il
    existe. Le courriel « votre guide est prêt » partira, lui, à la livraison."""
    lead = f"{_et(lang, 'stay_hello_generic')} {_et(lang, 'guest_hold_intro')}"
    text = f"{lead}\n\n— {_BRAND}"
    body_html = f'<p style="margin:0 0 12px;">{_html.escape(lead)}</p>'
    if preview_url:
        note = _et(lang, "guest_hold_preview")
        text = f"{lead}\n\n{note}\n{preview_url}\n\n— {_BRAND}"
        body_html += (f'<p style="margin:0 0 12px;">{_html.escape(note)}</p>'
                      f"{_button(preview_url, _et(lang, 'guest_hold_button'))}")
    return Email(subject=_et(lang, "guest_hold_subject"), text=text, html=_shell(
        _et(lang, "guest_hold_title"), body_html,
        footer=_html.escape(_et(lang, "footer"))))


def _pannes_lines(pannes: list[dict]) -> list[str]:
    out = []
    for p in pannes or []:
        if p.get("kind") == "translate":
            out.append(f"traduction : langue(s) manquante(s) {', '.join(p.get('langs') or [])}"
                       + (f" ({p['reason']})" if p.get("reason") else ""))
        else:
            out.append(f"{p.get('step')} : {p.get('reason')}")
    return out


def _ops_email(subject: str, title: str, paragraphs: list[str],
               items: list[str], cmd: str | None) -> Email:
    """Alerte d'exploitation sobre (patron `web_failures_alert_email`)."""
    text = "Bonjour,\n\n" + "\n".join(paragraphs) + "\n"
    if items:
        text += "".join(f"  - {i}\n" for i in items)
    if cmd:
        text += f"\nRelance à la main :\n  {cmd}        (à blanc ; ajouter --run)\n"
    text += f"\n— Supervision {_BRAND}"
    body = '<p style="margin:0 0 12px;">Bonjour,</p>' + "".join(
        f'<p style="margin:0 0 12px;">{_html.escape(p)}</p>' for p in paragraphs)
    if items:
        body += (f'<ul style="margin:0 0 16px;padding:12px 14px 12px 32px;'
                 f'background:{_SAND};border-radius:8px;font-size:14px;color:{_INK};">'
                 + "".join(f"<li>{_html.escape(i)}</li>" for i in items) + "</ul>")
    if cmd:
        body += (f'<p style="margin:0;font-size:14px;color:{_MUTED};">Relance à la main '
                 f"(à blanc, puis <code>--run</code>) : <code>{_html.escape(cmd)}</code></p>")
    return Email(subject=subject, text=text, html=_shell(title, body))


def _rerun_cmd(short: str) -> str:
    return (f"sudo -u casaguide /opt/casaguide/.venv/bin/python "
            f"/opt/casaguide/ops/web_failures.py --rerun {short}")


def guide_held_alert_email(*, place: str, country: str, token: str,
                           pannes: list[dict], next_in_min: int | None,
                           immediate: dict | None = None) -> Email:
    """Alerte d'exploitation (V2-107) : un guide voyageur est RETENU après la relance
    immédiate — non publié comme complet, commande non terminée, aucun courriel « prêt »
    au client. UN e-mail à la mise en retenue (remplace, pour ce guide, l'alerte V2-104)."""
    short = (token or "?")[:8]
    imm = immediate or {}
    paras = [f"Le guide voyageur {short} ({place}, {country}) est RETENU : il reste "
             f"incomplet après la relance immédiate "
             f"({float(imm.get('cost_cts') or 0):.2f} ct, "
             f"{float(imm.get('duration_s') or 0):.0f} s).",
             "Il n'est pas publié comme complet, la commande n'est pas terminée et le "
             "client n'a pas reçu le courriel « votre guide est prêt » (l'aperçu reste "
             "consultable). Pannes restantes :"]
    after = ([f"Prochaine relance automatique dans {next_in_min} min (chien de garde)."]
             if next_in_min is not None else ["Aucune relance automatique prévue."])
    email = _ops_email(f"{_BRAND} — guide {short} ({place}, {country}) RETENU : "
                       f"{len(pannes)} panne(s)", "Guide voyageur retenu",
                       paras, _pannes_lines(pannes), _rerun_cmd(short))
    # le paragraphe « prochaine relance » après la liste
    extra = " ".join(after)
    return Email(subject=email.subject,
                 text=email.text.replace("\nRelance à la main", f"\n{extra}\n\nRelance à la main", 1),
                 html=email.html.replace('<p style="margin:0;font-size:14px;',
                                         f'<p style="margin:0 0 12px;">{_html.escape(extra)}</p>'
                                         '<p style="margin:0;font-size:14px;', 1))


def guide_hold_exhausted_email(*, place: str, country: str, token: str,
                               pannes: list[dict], attempts: int) -> Email:
    """Alerte d'exploitation (V2-107) : dernière relance automatique faite, le guide est
    toujours incomplet — la commande RESTE retenue, plus aucune relance automatique."""
    short = (token or "?")[:8]
    paras = [f"Le guide voyageur {short} ({place}, {country}) est toujours incomplet "
             f"après {attempts} relance(s) automatique(s). La commande reste retenue ; "
             "plus aucune relance automatique. Pannes restantes :"]
    return _ops_email(f"{_BRAND} — guide {short} ({place}, {country}) : relances "
                      "épuisées, à reprendre à la main", "Relances épuisées",
                      paras, _pannes_lines(pannes), _rerun_cmd(short))


def country_breaker_email(*, country: str, n: int, tokens: list[str]) -> Email:
    """Alerte d'exploitation (V2-107) : coupe-circuit — `n` guides consécutifs du pays
    retenus après la relance immédiate ; le pays passe `validating` (plus vendu). Les
    commandes déjà payées restent honorées. Réouverture : `ops/guest_countries.py`."""
    cmd = (f"sudo -u casaguide /opt/casaguide/.venv/bin/python "
           f"/opt/casaguide/ops/guest_countries.py --open {country} --run")
    paras = [f"Coupe-circuit : {n} guide(s) consécutif(s) en {country} retenu(s) après "
             f"la relance immédiate. Le pays {country} passe en validation : il n'est "
             "plus proposé à la vente. Les commandes déjà payées restent honorées.",
             "Dernier(s) guide(s) retenu(s) :"]
    email = _ops_email(f"{_BRAND} — coupe-circuit : {country} fermé à la vente",
                       "Coupe-circuit pays", paras, [t[:8] for t in tokens], None)
    tail = f"Réouverture (à la main, jamais automatique) : {cmd}"
    return Email(subject=email.subject,
                 text=email.text.replace(f"\n— Supervision", f"\n{tail}\n\n— Supervision", 1),
                 html=email.html.replace("</ul>", f"</ul><p style=\"margin:0;\">"
                                         f"{_html.escape(tail)}</p>", 1))
