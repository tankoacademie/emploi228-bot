"""
Bot Emploi228 - publie automatiquement les nouvelles offres d'emploi
de la CEDEAO sur le canal Telegram @Emploi228.

Fonctionnement :
  1. lit la liste des sources (flux RSS) dans sources.txt
  2. repere les offres jamais publiees (memoire dans seen.json)
  3. publie chaque nouvelle offre sur le canal Telegram
"""

import hashlib
import html
import json
import os
import re
import sys
import time
from pathlib import Path

import feedparser
import requests

BASE = Path(__file__).parent
SOURCES_FILE = BASE / "sources.txt"
SEEN_FILE = BASE / "seen.json"

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHANNEL = os.environ.get("TELEGRAM_CHANNEL", "@Emploi228").strip()
DRY_RUN = os.environ.get("DRY_RUN", "0") == "1"           # 1 = teste sans publier
MAX_POSTS = int(os.environ.get("MAX_POSTS", "20"))        # max d'offres par passage
FIRST_RUN_POSTS = int(os.environ.get("FIRST_RUN_POSTS", "5"))  # offres publiees au tout 1er passage
MAX_SEEN = 8000
USER_AGENT = "Mozilla/5.0 (compatible; Emploi228Bot/1.0; +https://t.me/Emploi228)"

COUNTRIES = {
    "Togo": ["togo", "lomé", "lome", "kara", "sokodé", "atakpamé"],
    "Bénin": ["bénin", "benin", "cotonou", "porto-novo", "parakou"],
    "Côte d'Ivoire": ["côte d'ivoire", "cote d'ivoire", "côte d’ivoire", "ivoirien", "abidjan", "yamoussoukro", "bouaké"],
    "Sénégal": ["sénégal", "senegal", "dakar", "thiès"],
    "Burkina Faso": ["burkina", "ouagadougou", "bobo-dioulasso"],
    "Mali": ["mali", "bamako"],
    "Niger": ["niger ", "niamey"],
    "Nigeria": ["nigeria", "nigéria", "lagos", "abuja"],
    "Ghana": ["ghana", "accra", "kumasi"],
    "Guinée": ["guinée", "guinee", "conakry"],
    "Guinée-Bissau": ["guinée-bissau", "guinee-bissau", "bissau"],
    "Sierra Leone": ["sierra leone", "freetown"],
    "Liberia": ["liberia", "libéria", "monrovia"],
    "Gambie": ["gambie", "gambia", "banjul"],
    "Cap-Vert": ["cap-vert", "cabo verde", "cape verde", "praia"],
}


def log(msg):
    print(msg, flush=True)


def load_sources():
    """Chaque ligne : adresse | options (facultatif)
    options possibles, séparées par des espaces :
      page        -> page web (pas un flux RSS), on lit les liens d'offres
      lien=TEXTE  -> pour une page : ne garder que les liens contenant TEXTE
      pays=NOM    -> pays imposé pour toutes les offres de la source (ex. pays=Canada)
      nom=NOM     -> nom de la source affiché dans le message
      max=N       -> nombre maximum d'offres publiées par passage pour cette source
      filtre      -> ne garder que les articles dont le TITRE parle d'emploi
                     (pour les sites d'actualité qui mélangent emploi et autres sujets)
    """
    sources = []
    for line in SOURCES_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        url, _, opts = line.partition("|")
        src = {"url": url.strip(), "page": False, "lien": None, "pays": None, "nom": None, "max": None,
               "filtre": False}
        for opt in opts.split():
            if opt == "page":
                src["page"] = True
            elif opt == "filtre":
                src["filtre"] = True
            elif "=" in opt:
                k, v = opt.split("=", 1)
                if k in src:
                    src[k] = int(v) if k == "max" else v.replace("_", " ")
        sources.append(src)
    return sources


def load_seen():
    if SEEN_FILE.exists():
        try:
            return json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return []


def save_seen(seen):
    SEEN_FILE.write_text(json.dumps(seen[-MAX_SEEN:], ensure_ascii=False, indent=0), encoding="utf-8")


def offer_id(entry):
    key = entry.get("link") or entry.get("id") or entry.get("title", "")
    return hashlib.sha1(key.strip().lower().encode("utf-8")).hexdigest()[:16]


def clean_text(raw, limit):
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = html.unescape(html.unescape(text))
    text = re.sub(r"\s+", " ", text).strip()
    # retire les mentions automatiques WordPress du type "The post ... appeared first on ..."
    text = re.sub(r"(L’article|L'article|The post) .*$", "", text).strip()
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0] + "…"
    return text


def detect_countries(text):
    low = f" {text.lower()} "
    found = [name for name, keys in COUNTRIES.items() if any(k in low for k in keys)]
    return found[:3]


MOTS_EMPLOI = [
    "recrut", "offre d'emploi", "offre d’emploi", "offres d'emploi", "offres d’emploi", "emploi",
    "stage", "stagiaire", "poste à pourvoir", "postes à pourvoir", "appel à candidature", "appel a candidature",
    "appels à candidatures", "avis de vacance", "vacance de poste", "concours", "bourse",
    "embauche", "job", "jobs", "hiring", "vacancy", "vacancies", "internship", "fellowship",
    "candidature", "consultance", "termes de référence",
]


def parle_emploi(titre):
    t = f" {titre.lower()} "
    return any(re.search(r"(?<![\wÀ-ÿ])" + re.escape(m), t) for m in MOTS_EMPLOI)


def fetch_page(src, content):
    """Lit les liens d'offres d'une page web (pour les sites sans flux RSS)."""
    page = content.decode("utf-8", errors="replace")
    entries, links = [], set()
    for m in re.finditer(r'<a\s[^>]*href="([^"]+)"[^>]*>(.*?)</a>', page, re.S | re.I):
        href, inner = html.unescape(m.group(1)), m.group(2)
        if src["lien"] and src["lien"] not in href:
            continue
        if (src["lien"] and href.rstrip("/").endswith(src["lien"].rstrip("/"))) or href in links:
            continue
        parts = [html.unescape(t).strip() for t in re.split(r"<[^>]+>", inner)]
        parts = [t for t in parts if t and t.lower() not in ("en savoir plus", "postuler", "voir l'offre")]
        if not parts:
            continue
        links.add(href)
        title = parts[-1] if len(parts) > 1 else parts[0]
        lieu = " · ".join(parts[:-1]) if len(parts) > 1 else ""
        entries.append(feedparser.FeedParserDict(title=title, link=href, summary=f"📍 {lieu}" if lieu else ""))
    entries.reverse()  # sur une page, les offres récentes sont en haut : on les met en dernier
    return entries


def ville_depuis_fiche(url):
    """Sur la fiche d'une offre, la ville est la ligne courte juste sous le titre principal."""
    try:
        r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=20)
        r.raise_for_status()
    except requests.RequestException:
        return ""
    page = r.content.decode("utf-8", errors="replace")
    m = re.search(r"<h1[^>]*>.*?</h1>(.{0,1500})", page, re.S | re.I)
    if not m:
        return ""
    for t in re.split(r"<[^>]+>", m.group(1)):
        t = html.unescape(t).strip()
        if not t:
            continue
        if len(t) <= 40 and not re.search(r"[!?.:]", t):
            return t
        return ""
    return ""


def completer_offre(e):
    """Pour les offres lues sur une page web sans ville, va chercher la ville sur la fiche de l'offre."""
    if not e.get("_page") or e.get("summary"):
        return
    ville = ville_depuis_fiche(e.get("link", ""))
    if ville:
        titre = e.get("title", "")
        if titre.lower().startswith(ville.lower() + " "):
            e["title"] = titre[len(ville):].strip()
        e["summary"] = f"📍 {ville}"


def fetch_feed(src):
    url = src["url"]
    try:
        r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=30)
        r.raise_for_status()
    except requests.RequestException as e:
        log(f"  ⚠️  source ignorée ({url}) : {e}")
        return []
    if src["page"]:
        entries = fetch_page(src, r.content)
        site = src["nom"] or url.split("/")[2]
    else:
        feed = feedparser.parse(r.content)
        entries = list(feed.entries)
        if src["filtre"]:
            avant = len(entries)
            entries = [e for e in entries if parle_emploi(clean_text(e.get("title", ""), 300))]
            log(f"  🔎 filtre emploi : {len(entries)} gardées sur {avant}")
        site = src["nom"] or clean_text(feed.feed.get("title", ""), 60) or url.split("/")[2]
    for e in entries:
        e["_site"] = site
        e["_pays"] = src["pays"]
        e["_max"] = src["max"]
        e["_src"] = url
        e["_page"] = src["page"]
    log(f"  ✅ {site} : {len(entries)} offres lues")
    return entries


def entry_time(e):
    t = e.get("published_parsed") or e.get("updated_parsed")
    return time.mktime(t) if t else 0


def format_message(e):
    title = clean_text(e.get("title", "Offre d'emploi"), 200)
    title = title[:1].upper() + title[1:]
    summary = clean_text(e.get("summary", ""), 220)
    link = e.get("link", "")
    if e.get("_pays"):
        countries = [e["_pays"]]
    else:
        countries = detect_countries(f"{title} {summary}")

    lines = [f"💼 <b>{html.escape(title, quote=False)}</b>", ""]
    if countries:
        lines.append(f"🌍 {html.escape(', '.join(countries), quote=False)}")
    if summary:
        prefix = "" if summary.startswith("📍") else "📝 "
        lines.append(f"{prefix}{html.escape(summary, quote=False)}")
    lines += [
        "",
        f"🔗 <a href=\"{html.escape(link, quote=True)}\">Voir l'offre et postuler</a>",
        f"📰 Source : {html.escape(e['_site'], quote=False)}",
        "",
    ]
    region = [] if countries and all(c not in COUNTRIES for c in countries) else ["#CEDEAO"]
    tags = ["#Emploi"] + region + ["#" + re.sub(r"[^\wÀ-ÿ]", "", c) for c in countries]
    lines.append(" ".join(tags))
    lines.append("👉 Rejoignez @Emploi228 pour ne rien manquer")
    return "\n".join(lines)


def send(text):
    if DRY_RUN:
        log("----- (TEST, non publié) -----\n" + text)
        return True
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    payload = {"chat_id": CHANNEL, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    for attempt in range(1, 3):
        try:
            r = requests.post(url, data=payload, timeout=(10, 25))
        except requests.RequestException as e:
            log(f"  ⚠️  Telegram ne répond pas (essai {attempt}/2) : {type(e).__name__}")
            time.sleep(5)
            continue
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.ok and data.get("ok"):
            return True
        retry = data.get("parameters", {}).get("retry_after")
        if retry:
            log(f"  ⏳ Telegram demande d'attendre {retry}s")
            time.sleep(int(retry) + 1)
            continue
        log(f"  ❌ Échec Telegram : {data.get('description') or r.text[:200]}")
        return False
    log("  ❌ Telegram injoignable pour cette offre, nouvel essai au prochain passage")
    return False


def check_telegram():
    """Vérifie que le token et le canal fonctionnent, avec un message clair sinon."""
    base = f"https://api.telegram.org/bot{TOKEN}"
    try:
        me = requests.get(f"{base}/getMe", timeout=(10, 20)).json()
    except requests.RequestException as e:
        log(f"❌ Impossible de joindre Telegram : {type(e).__name__}")
        sys.exit(1)
    if not me.get("ok"):
        log(f"❌ Token refusé par Telegram ({me.get('description')}). Recopiez le token de BotFather dans le secret.")
        sys.exit(1)
    log(f"🤖 Bot connecté : @{me['result']['username']}")
    try:
        chat = requests.get(f"{base}/getChat", params={"chat_id": CHANNEL}, timeout=(10, 20)).json()
    except requests.RequestException as e:
        log(f"❌ Telegram ne répond pas pour le canal : {type(e).__name__}")
        sys.exit(1)
    if not chat.get("ok"):
        log(f"❌ Canal {CHANNEL} inaccessible ({chat.get('description')}). Ajoutez le bot comme administrateur du canal.")
        sys.exit(1)
    log(f"📢 Canal trouvé : {chat['result'].get('title')}")


def main():
    if not TOKEN and not DRY_RUN:
        log("❌ Le secret TELEGRAM_BOT_TOKEN est manquant. Voir le guide, étape 3.")
        sys.exit(1)

    if not DRY_RUN:
        check_telegram()

    seen = load_seen()
    seen_set = set(seen)
    first_run = len(seen) == 0

    log("📡 Lecture des sources…")
    entries = []
    fetched = []
    for src in load_sources():
        got = fetch_feed(src)
        entries.extend(got)
        if got:
            fetched.append(src["url"])

    new = []
    batch_ids = set()
    for e in entries:
        oid = offer_id(e)
        if oid in seen_set or oid in batch_ids:
            continue
        batch_ids.add(oid)
        e["_id"] = oid
        new.append(e)
    new.sort(key=entry_time)  # les plus anciennes d'abord, pour garder l'ordre chronologique
    log(f"🆕 {len(new)} nouvelles offres trouvées")

    # Tri par source : une source ajoutée récemment ne publie que ses offres les plus récentes,
    # et l'option max=N limite le nombre d'offres d'une source par passage.
    by_src = {}
    for e in new:
        by_src.setdefault(e["_src"], []).append(e)
    to_post = []
    for src_url, items in by_src.items():
        marker = "src:" + hashlib.sha1(src_url.encode("utf-8")).hexdigest()[:12]
        keep = items
        if first_run or marker not in seen_set:
            keep = items[-FIRST_RUN_POSTS:] if FIRST_RUN_POSTS else []
            log(f"  ✨ Nouvelle source, on commence par ses {len(keep)} offres les plus récentes")
        limit = items[0].get("_max")
        if limit:
            keep = keep[-limit:]
        for e in items:
            if e not in keep:
                seen.append(e["_id"])
        to_post.extend(keep)
    for src_url in fetched:
        marker = "src:" + hashlib.sha1(src_url.encode("utf-8")).hexdigest()[:12]
        if marker not in seen_set:
            seen.append(marker)
            seen_set.add(marker)

    to_post.sort(key=entry_time)
    if len(to_post) > MAX_POSTS:
        for e in to_post[:-MAX_POSTS]:
            seen.append(e["_id"])  # trop d'offres d'un coup : on garde les plus récentes
        to_post = to_post[-MAX_POSTS:]

    posted = 0
    start = time.time()
    for e in to_post:
        if time.time() - start > 360:
            log("⏱️  Temps limite atteint, la suite au prochain passage")
            break
        completer_offre(e)
        if send(format_message(e)):
            seen.append(e["_id"])
            posted += 1
            if not DRY_RUN:
                save_seen(seen)  # on mémorise au fur et à mesure
            time.sleep(3)  # rythme doux pour Telegram

    if not DRY_RUN:
        save_seen(seen)
    log(f"✅ Terminé : {posted} offre(s) publiée(s) sur {CHANNEL}")


if __name__ == "__main__":
    main()
