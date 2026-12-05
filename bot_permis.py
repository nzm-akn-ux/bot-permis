#!/usr/bin/env python3
"""
Bot Telegram - Alertes rendez-vous examen theorique (centre ACT Evere / Bruxelles)
Version GitHub Actions : GitHub lance ce script toutes les ~5 minutes, 24h/24.

A chaque lancement :
  1. verifie https://examen.autocontrole.be/
  2. t'envoie une alerte si des places s'ouvrent ou si de nouvelles dates apparaissent
  3. t'envoie "Toujours rien" une fois par heure
  4. repond a tes messages (ex: "alors?")

Le token et le chat_id ne sont PAS dans ce fichier : ils sont dans les
"Secrets" du depot GitHub (TELEGRAM_TOKEN et TELEGRAM_CHAT_ID).
"""

import hashlib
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
URL_A_SURVEILLER = "https://examen.autocontrole.be/"
TOUJOURS_RIEN_MINUTES = 60        # message "toujours rien" toutes les X minutes (0 = jamais)
TOUJOURS_RIEN_SILENCIEUX = False  # True = sans sonnerie
ERREURS_AVANT_ALERTE = 3          # nb de verifications ratees d'affilee avant de te prevenir
# =====================================================================

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

MARQUEURS_COMPLET = [
    "geen beschikbare plaatsen",
    "plus de places disponibles",
    "pas de places disponibles",
    "plus de place disponible",
    "aucune place disponible",
]

FICHIER_ETAT = Path(__file__).with_name("etat_bot.json")
FUSEAU = ZoneInfo("Europe/Brussels")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
REGEX_DATE = re.compile(r"\b(\d{1,2})[/.\-](\d{1,2})[/.\-](20\d{2})\b")


def maintenant():
    return datetime.now(FUSEAU)


def log(msg):
    print(f"[{maintenant():%d/%m %H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------------
# Lecture de la page
# ---------------------------------------------------------------------
class ExtracteurTexte(HTMLParser):
    def __init__(self):
        super().__init__()
        self.morceaux = []
        self._ignore = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self._ignore += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self._ignore:
            self._ignore -= 1

    def handle_data(self, data):
        if not self._ignore:
            t = " ".join(data.split())
            if t:
                self.morceaux.append(t)


def texte_visible(html):
    p = ExtracteurTexte()
    p.feed(html)
    return "\n".join(p.morceaux)


def telecharger(url):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept-Language": "fr-BE,fr;q=0.9,nl;q=0.8"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode(r.headers.get_content_charset() or "utf-8", errors="replace")


def extraire_dates(texte):
    dates = set()
    for j, m, a in REGEX_DATE.findall(texte):
        dates.add(f"{int(j):02d}/{int(m):02d}/{a}")
    return sorted(dates, key=lambda d: (d[6:], d[3:5], d[:2]))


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
def analyser(texte, etat):
    """Compare la page avec la verification precedente. Retourne la liste des alertes."""
    bas = texte.lower()
    complet = any(m in bas for m in MARQUEURS_COMPLET)
    dates = extraire_dates(texte)
    empreinte = hashlib.sha256(texte.encode()).hexdigest()
    messages = []

    if "empreinte" not in etat:
        if not complet:
            messages.append(
                "Le message 'plus de places' n'est PAS affiche sur la page.\n"
                "Il y a peut-etre des places : va verifier !\n" + URL_A_SURVEILLER
            )
    else:
        etait_complet = etat.get("complet", True)
        nouvelles_dates = [d for d in dates if d not in set(etat.get("dates", []))]

        if etait_complet and not complet:
            msg = "🚨 PLANNING OUVERT - examen theorique (Evere) !\nReserve vite : " + URL_A_SURVEILLER
            if dates:
                msg += "\n\nDates visibles :\n" + "\n".join("• " + d for d in dates)
            messages.append(msg)
        elif not complet and nouvelles_dates:
            messages.append(
                "📅 Nouvelles dates disponibles :\n"
                + "\n".join("• " + d for d in nouvelles_dates)
                + "\n\n" + URL_A_SURVEILLER
            )
        elif not etait_complet and complet:
            messages.append("Le planning est de nouveau complet.")
        elif empreinte != etat.get("empreinte") and not complet:
            messages.append("ℹ️ La page a change :\n\n" + texte[:600] + "\n\n" + URL_A_SURVEILLER)

    etat.update({
        "complet": complet,
        "dates": dates,
        "empreinte": empreinte,
        "derniere_verif": maintenant().strftime("%H:%M"),
    })
    return messages


def statut(etat):
    if "empreinte" not in etat:
        return "Je n'ai pas encore pu verifier la page, reessaie dans quelques minutes."
    heure = etat.get("derniere_verif", "?")
    if etat.get("complet", True):
        return f"😴 Toujours rien (derniere verification a {heure}). Je continue de surveiller."
    msg = f"🚨 Le planning est OUVERT (verifie a {heure}) !\nReserve vite : {URL_A_SURVEILLER}"
    if etat.get("dates"):
        msg += "\n\nDates visibles :\n" + "\n".join("• " + d for d in etat["dates"])
    return msg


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
            envoyer(statut(etat))
            deja_repondu = True  # une seule reponse meme si tu as envoye plusieurs messages


def une_verification():
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        sys.exit("Secrets TELEGRAM_TOKEN / TELEGRAM_CHAT_ID manquants dans GitHub.")

    etat = charger_etat()

    if not etat.get("demarre"):
        envoyer("✅ Bot permis demarre sur GitHub : je surveille 24h/24, meme quand ton Mac est eteint.")
        etat["demarre"] = True

    messages = []
    try:
        texte = texte_visible(telecharger(URL_A_SURVEILLER))
        messages = analyser(texte, etat)
        for m in messages:
            envoyer(m)
        log("Complet." if etat["complet"] else f"PAS complet - dates : {etat['dates'] or 'aucune'}")
        etat["erreurs"] = 0
    except Exception as e:
        etat["erreurs"] = etat.get("erreurs", 0) + 1
        log(f"Erreur pendant la verification : {e}")
        if etat["erreurs"] == ERREURS_AVANT_ALERTE:
            envoyer(f"⚠️ Je n'arrive plus a lire la page depuis {ERREURS_AVANT_ALERTE} essais.\nErreur : {e}")

    if (
        TOUJOURS_RIEN_MINUTES > 0
        and etat.get("complet", False)
        and not messages
        and time.time() - etat.get("dernier_rien", 0) >= TOUJOURS_RIEN_MINUTES * 60 - 90
    ):
        envoyer(
            f"😴 Toujours rien a {maintenant():%H:%M} - je continue de surveiller.",
            silencieux=TOUJOURS_RIEN_SILENCIEUX,
        )
        etat["dernier_rien"] = time.time()

    repondre_aux_messages(etat)
    sauver_etat(etat)


if __name__ == "__main__":
    une_verification()
