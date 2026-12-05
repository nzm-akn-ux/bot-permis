#!/usr/bin/env python3
"""
Bot Telegram - Alertes rendez-vous EXAMEN THEORIQUE PERMIS B (centre ACT Evere / Bruxelles)
Version GitHub Actions : GitHub lance ce script toutes les ~5 minutes, 24h/24.

Le site examen.autocontrole.be demande d'abord la date d'expiration de la carte
d'identite, puis affiche les types d'examen. Le bot fait le meme chemin et
regarde UNIQUEMENT la carte "Cat. B - AM - A1 - A2 - A".

Secrets a mettre dans GitHub (Settings > Secrets and variables > Actions) :
  TELEGRAM_TOKEN     token du bot (BotFather)
  TELEGRAM_CHAT_ID   ton chat_id
  ID_EXPIRATION      date d'expiration de ta carte d'identite, format JJ/MM/AAAA
"""

import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

# =====================================================================
# REGLAGES
# =====================================================================
BASE = "https://examen.autocontrole.be"
LIEN_RESERVATION = BASE + "/"
TOUJOURS_RIEN_MINUTES = 60        # message "toujours rien" toutes les X minutes (0 = jamais)
TOUJOURS_RIEN_SILENCIEUX = False  # True = sans sonnerie
ERREURS_AVANT_ALERTE = 3          # nb de verifications ratees d'affilee avant de te prevenir
# =====================================================================

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
ID_EXPIRATION_BRUT = os.environ.get("ID_EXPIRATION", "")


def normaliser_date(brut):
    """Accepte 5/3/2031, 05-03-2031, 05.03.2031, 05 03 2031, 05/03/31... -> '05/03/2031'."""
    morceaux = re.findall(r"\d+", brut or "")
    if len(morceaux) != 3:
        return ""
    j, m, a = (int(x) for x in morceaux)
    if j > 1900:  # format 2031-03-05
        j, a = a, j
    if a < 100:
        a += 2000
    if not (1 <= j <= 31 and 1 <= m <= 12 and 1900 <= a <= 2100):
        return ""
    return f"{j:02d}/{m:02d}/{a}"


def forme(brut):
    """Montre la forme de ce qui a ete tape sans reveler la valeur (chiffres -> 9, lettres -> A)."""
    if not brut:
        return "(vide)"
    return "'" + re.sub(r"[^\W\d_]", "A", re.sub(r"\d", "9", brut)) + "'"


ID_EXPIRATION = normaliser_date(ID_EXPIRATION_BRUT)

# Phrases "complet" (FR + NL), en minuscules
MARQUEURS_COMPLET = [
    "plus de places disponibles",
    "plus de place disponible",
    "pas de places disponibles",
    "geen beschikbare plaatsen",
    "geen plaatsen meer beschikbaar",
]
# Texte du bouton quand on peut reserver (FR + NL)
MARQUEURS_OUVERT = ["sélectionner", "selectionner", "selecteren", "selecteer", "kiezen"]

FICHIER_ETAT = Path(__file__).with_name("etat_bot.json")
FUSEAU = ZoneInfo("Europe/Brussels")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def maintenant():
    return datetime.now(FUSEAU)


def log(msg):
    print(f"[{maintenant():%d/%m %H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------------
# Lecture des pages
# ---------------------------------------------------------------------
class Lecteur(HTMLParser):
    """Recupere le texte visible + les champs <input> d'une page."""

    def __init__(self):
        super().__init__()
        self.morceaux = []
        self.inputs = {}
        self._ignore = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style", "noscript"):
            self._ignore += 1
        elif tag == "input":
            if a.get("name"):
                self.inputs[a["name"]] = a.get("value", "")
            if a.get("type") in ("submit", "button") and a.get("value"):
                self.morceaux.append(a["value"])

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self._ignore:
            self._ignore -= 1

    def handle_data(self, data):
        if not self._ignore:
            t = " ".join(data.split())
            if t:
                self.morceaux.append(t)


def lire(html):
    p = Lecteur()
    p.feed(html)
    return "\n".join(p.morceaux), p.inputs


def nouvelle_session():
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    opener.addheaders = [
        ("User-Agent", USER_AGENT),
        ("Accept-Language", "fr-BE,fr;q=0.9"),
    ]
    return opener


def ouvrir(opener, url, data=None):
    if data is not None:
        data = urllib.parse.urlencode(data).encode()
    with opener.open(url, data=data, timeout=30) as r:
        html = r.read().decode(r.headers.get_content_charset() or "utf-8", errors="replace")
        return html, r.geturl()


def page_types_examen():
    """Fait le chemin du site jusqu'a la page avec les cartes d'examen. Retourne son texte."""
    s = nouvelle_session()
    # 1. passer le site en francais
    ouvrir(s, BASE + "/Language/ChooseLanguage?culture=fr-BE&url=%2F")
    # 2. page d'accueil -> jeton du formulaire
    html, _ = ouvrir(s, BASE + "/")
    _, inputs = lire(html)
    jeton = inputs.get("__RequestVerificationToken")
    if not jeton:
        raise RuntimeError("jeton du formulaire introuvable sur la page d'accueil (le site a change ?)")
    # 3. "Afspraak maken / Prendre rendez-vous" + date d'expiration de la carte d'identite
    html, url = ouvrir(s, BASE + "/Home/CheckId", {
        "__RequestVerificationToken": jeton,
        "ExpirationDate": ID_EXPIRATION,
    })
    texte, _ = lire(html)
    if "SelectExamType" not in url:
        try:  # au cas ou la redirection ne se fait pas automatiquement
            html, url = ouvrir(s, BASE + "/Home/SelectExamType")
            texte, _ = lire(html)
        except Exception:
            pass
    return texte, url


def carte_permis_b(texte):
    """Isole le texte de la carte 'Cat. B - AM - A1 - A2 - A'."""
    debut = re.search(r"Cat\.?\s*B\s*-\s*AM", texte)
    if not debut:
        return None
    suite = texte[debut.end():]
    fin = re.search(r"Cat\.?\s*C1?\s*-", suite)
    return texte[debut.start(): debut.end() + (fin.start() if fin else 600)]


def statut_permis_b(texte):
    carte = carte_permis_b(texte)
    if carte is None:
        return "inconnu", None
    bas = carte.lower()
    if any(m in bas for m in MARQUEURS_COMPLET):
        return "complet", carte
    if any(m in bas for m in MARQUEURS_OUVERT):
        return "ouvert", carte
    return "inconnu", carte


# ---------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------
def telegram(methode, params=None):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{methode}"
    data = urllib.parse.urlencode(params or {}).encode()
    with urllib.request.urlopen(url, data=data, timeout=30) as r:
        return json.loads(r.read().decode())


def envoyer(message, silencieux=False):
    params = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message[:4000],
        "disable_web_page_preview": "true",
    }
    if silencieux:
        params["disable_notification"] = "true"
    try:
        telegram("sendMessage", params)
        log("Message Telegram envoye.")
    except Exception as e:
        log(f"ERREUR envoi Telegram : {e}")


# ---------------------------------------------------------------------
# Etat (memorise entre deux lancements)
# ---------------------------------------------------------------------
def charger_etat():
    try:
        return json.loads(FICHIER_ETAT.read_text(encoding="utf-8"))
    except Exception:
        return {}


def sauver_etat(etat):
    FICHIER_ETAT.write_text(json.dumps(etat, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------
# Logique
# ---------------------------------------------------------------------
def analyser(statut, carte, texte_page, etat):
    """Compare avec la verification precedente. Retourne la liste des alertes."""
    avant = etat.get("permis_b")
    messages = []

    if statut == "ouvert" and avant != "ouvert":
        messages.append(
            "🚨 PLACES DISPONIBLES - examen theorique PERMIS B (Evere) !\n"
            "Reserve vite : " + LIEN_RESERVATION + "\n"
            "(Prendre rendez-vous > date de ta carte d'identite > Cat. B > Selectionner)"
        )
    elif statut == "complet" and avant == "ouvert":
        messages.append("Le permis B est de nouveau complet.")
    elif statut == "inconnu" and avant != "inconnu":
        extrait = carte if carte else texte_page[:700]
        messages.append(
            "⚠️ Je n'arrive pas a lire la carte du permis B (le site a peut-etre change).\n"
            "Va verifier toi-meme : " + LIEN_RESERVATION + "\n\nCe que je vois :\n" + extrait[:700]
        )

    etat["permis_b"] = statut
    etat["derniere_verif"] = maintenant().strftime("%H:%M")
    return messages


def statut_texte(etat):
    if "permis_b" not in etat:
        return "Je n'ai pas encore pu verifier la page, reessaie dans quelques minutes."
    heure = etat.get("derniere_verif", "?")
    s = etat["permis_b"]
    if s == "complet":
        return f"😴 Toujours rien pour le permis B (derniere verification a {heure}). Je continue de surveiller."
    if s == "ouvert":
        return f"🚨 Il y a des PLACES pour le permis B (verifie a {heure}) !\nReserve vite : {LIEN_RESERVATION}"
    return f"⚠️ Je n'arrive pas a lire la page (verifie a {heure}). Va voir : {LIEN_RESERVATION}"


def repondre_aux_messages(etat):
    params = {"timeout": 0, "allowed_updates": '["message"]'}
    if etat.get("offset"):
        params["offset"] = etat["offset"]
    try:
        r = telegram("getUpdates", params)
    except Exception as e:
        log(f"Erreur lecture messages : {e}")
        return
    deja_repondu = False
    for u in r.get("result", []):
        etat["offset"] = u["update_id"] + 1
        msg = u.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != str(TELEGRAM_CHAT_ID):
            continue  # on ne repond qu'a toi
        if msg.get("text") and not deja_repondu:
            log(f"Message recu : {msg['text'][:40]}")
            envoyer(statut_texte(etat))
            deja_repondu = True


def une_verification():
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        sys.exit("Secrets TELEGRAM_TOKEN / TELEGRAM_CHAT_ID manquants dans GitHub.")

    etat = charger_etat()

    if not ID_EXPIRATION:
        if not etat.get("alerte_id"):
            envoyer("⚠️ Le secret ID_EXPIRATION (date d'expiration de ta carte d'identite) est vide ou "
                    f"illisible. Forme recue : {forme(ID_EXPIRATION_BRUT)} - attendu : 99/99/9999.")
            etat["alerte_id"] = True
        repondre_aux_messages(etat)
        sauver_etat(etat)
        sys.exit(f"ID_EXPIRATION vide ou illisible. Forme recue : {forme(ID_EXPIRATION_BRUT)} "
                 "(9 = chiffre, A = lettre). Attendu : 99/99/9999")
    etat.pop("alerte_id", None)

    if etat.get("version") != 2:
        envoyer("✅ Bot permis demarre sur GitHub : je surveille l'examen theorique PERMIS B 24h/24, "
                "meme quand ton Mac est eteint.")
        etat = {"version": 2, "offset": etat.get("offset")}

    messages = []
    try:
        texte, url = page_types_examen()
        statut, carte = statut_permis_b(texte)
        messages = analyser(statut, carte, texte, etat)
        for m in messages:
            envoyer(m)
        log(f"Permis B : {statut} (page : {url})")
        etat["erreurs"] = 0
    except Exception as e:
        etat["erreurs"] = etat.get("erreurs", 0) + 1
        log(f"Erreur pendant la verification : {e}")
        if etat["erreurs"] == ERREURS_AVANT_ALERTE:
            envoyer(f"⚠️ Je n'arrive plus a lire le site depuis {ERREURS_AVANT_ALERTE} essais.\nErreur : {e}")

    if (
        TOUJOURS_RIEN_MINUTES > 0
        and etat.get("permis_b") == "complet"
        and not messages
        and time.time() - etat.get("dernier_rien", 0) >= TOUJOURS_RIEN_MINUTES * 60 - 90
    ):
        envoyer(
            f"😴 Toujours rien pour le permis B a {maintenant():%H:%M} - je continue de surveiller.",
            silencieux=TOUJOURS_RIEN_SILENCIEUX,
        )
        etat["dernier_rien"] = time.time()

    repondre_aux_messages(etat)
    sauver_etat(etat)


if __name__ == "__main__":
    une_verification()
