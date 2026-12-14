"""Séances, nouveautés et ressorties de mes cinémas (Pathé Labège, Pathé Wilson, UGC Montaudran).

Lancement : uv run cine.py
Avec mise en ligne (docs/ -> GitHub Pages) et envoi du mail : uv run --env-file .env cine.py --mail
Essai sans rien publier : uv run --env-file .env cine.py --test (tous les mails arrivent chez MAIL_USER)
Simuler un autre jour (ex. le mail du mercredi) : ajouter --date 2026-12-16
  .env : MAIL_USER (Gmail d'envoi), MAIL_PASSWORD (mot de passe d'application),
         MAIL_TO="moi@x.fr:Pathé Wilson;alex@y.fr:UGC Montaudran" (cinéma facultatif = tous)
Écrit seances.json (séances brutes), annees.json (cache Wikidata) et cine.html (la page à ouvrir dans le navigateur, gabarit template.html).
"""

import argparse
import html
import json
import logging
import os
import re
import shutil
import smtplib
import subprocess
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from email.message import EmailMessage

logger = logging.getLogger("cine")

DAYS_AHEAD = 30
PATHE_CINEMAS = {"cinema-pathe-labege": "Pathé Labège", "cinema-pathe-wilson": "Pathé Wilson"}
UGC_CINEMAS = {"56": "UGC Montaudran"}
# Étiquettes Pathé qui correspondent à un format de projection "bonus"
PATHE_FORMATS = {"imax": "IMAX", "4dx": "4DX", "dolby": "Dolby Cinema", "3d": "3D"}
# Un film sorti au moins 2 ans avant sa séance est considéré comme une ressortie
RERELEASE_MIN_AGE = 2
# Pathé et UGC bloquent les clients qui ne ressemblent pas à un navigateur
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


SITE_URL = "https://jejewargun.github.io/cineprog/"
MONTHS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre"]
WEEKDAYS = ["lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim."]
YEARS_CACHE = "annees.json"  # année d'origine trouvée sur Wikidata, par "titre | réalisateur"
WIKIDATA_USER_AGENT = "cine-script/0.1 (personal use)"  # Wikidata demande un client qui se présente
# Films (ou sous-classes) dont le titre ressemble, avec leur année de sortie et leurs réalisateurs
WIKIDATA_QUERY = """SELECT (MIN(YEAR(?date)) AS ?year) (GROUP_CONCAT(DISTINCT ?directorLabel; separator=", ") AS ?directors) WHERE {
  SERVICE wikibase:mwapi { bd:serviceParam wikibase:api "EntitySearch"; wikibase:endpoint "www.wikidata.org";
    mwapi:search "%s"; mwapi:language "fr". ?film wikibase:apiOutputItem mwapi:item. }
  ?film wdt:P31/wdt:P279* wd:Q11424; wdt:P577 ?date; wdt:P57 ?director.
  ?director rdfs:label ?directorLabel. FILTER(LANG(?directorLabel) IN ("fr", "en"))
} GROUP BY ?film"""


def parse_arguments():
    parser = argparse.ArgumentParser(description="Récupère les séances de cinéma Pathé et UGC.")
    # store_true : l'option seule vaut True, absente False (pas besoin de type=bool)
    parser.add_argument("--mail", action="store_true", help="met la page en ligne et envoie les mails")
    parser.add_argument("--test", action="store_true", help="envoie tous les mails à MAIL_USER, sans mettre la page en ligne")
    # type=date.fromisoformat : argparse convertit "2026-12-16" en date et refuse une date mal écrite
    parser.add_argument("--date", type=date.fromisoformat, default=date.today(), help="fait comme si on était ce jour-là (AAAA-MM-JJ)")
    return parser.parse_args()


def fetch(url, params=None, user_agent=USER_AGENT):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers={"User-Agent": user_agent})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                text = response.read().decode("utf-8")
            break
        except urllib.error.HTTPError as error:
            # 429 = trop de requêtes : on attend le délai demandé par le serveur puis on réessaie
            if error.code != 429 or attempt == 2:
                raise
            wait = int(error.headers.get("Retry-After", 10))
            logger.warning("Trop de requêtes, nouvel essai dans %s s", wait)
            time.sleep(wait)
    time.sleep(0.2)  # rester poli avec les serveurs
    return text


def normalize(title):
    """Clé commune aux titres Pathé ("La La Land") et UGC ("LA LA LAND")."""
    text = unicodedata.normalize("NFKD", html.unescape(title)).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def pathe_showings(start, end):
    """Toutes les séances Pathé entre start et end (dates ISO), une ligne par séance."""
    rows = []
    films = {}  # détail d'un film (requête en cours ou finie), partagé entre les deux cinémas
    pool = ThreadPoolExecutor(max_workers=6)  # 6 requêtes à la fois : bien plus rapide, sans assommer Pathé
    for cinema_slug, cinema_name in PATHE_CINEMAS.items():
        # 1. Films programmés dans ce cinéma, avec leurs jours de séance
        shows = json.loads(fetch(f"https://www.pathe.fr/api/cinema/{cinema_slug}/shows", {"language": "fr"}))["shows"]
        programmed = {slug: info for slug, info in shows.items() if any(start <= day <= end for day in info["days"])}
        logger.info("%s : %s films programmés, récupération des horaires", cinema_name, len(programmed))
        count_before = len(rows)

        # 2. On lance d'un coup toutes les requêtes de ce cinéma (détail + horaires de chaque film),
        # elles tournent en parallèle pendant qu'on lit les réponses dans l'ordre
        showtimes_requests = {}
        for film_slug in programmed:
            if film_slug not in films:
                films[film_slug] = pool.submit(fetch, f"https://www.pathe.fr/api/show/{film_slug}", {"language": "fr"})
            showtimes_requests[film_slug] = pool.submit(fetch, f"https://www.pathe.fr/api/show/{film_slug}/showtimes/{cinema_slug}", {"language": "fr"})

        for film_slug, info in programmed.items():
            days = [day for day in info["days"] if start <= day <= end]

            # 3. Détail du film (titre original, date de sortie, numéro interne) ; result() attend la réponse
            film = json.loads(films[film_slug].result())
            event = info["days"][days[0]].get("flag")  # Théâtre, Ballet, Avant-première, IMAX...

            # 4. Horaires précis de ce film dans ce cinéma (result() relance l'erreur HTTP s'il y en a eu une)
            try:
                showtimes = json.loads(showtimes_requests[film_slug].result())
            except urllib.error.HTTPError:
                # Pathé répond 403 tant que les horaires ne sont pas publiés : on garde le jour, sans l'heure
                logger.info("  %s : horaires pas encore publiés, jours seulement", film["title"])
                showtimes = {
                    day: [{"time": day, "version": "/".join(info["days"][day]["versions"]), "tags": info["days"][day]["tags"], "refCmd": None}]
                    for day in days
                }
            if not showtimes:  # l'API renvoie [] au lieu de {} quand il n'y a rien
                continue
            for day, seances in showtimes.items():
                if not start <= day <= end:
                    continue
                for seance in seances:
                    tags = seance["tags"]
                    rows.append(
                        {
                            "cinema": cinema_name,
                            "title": film["title"],
                            "original_title": film.get("originalTitle") or film["title"],
                            "time": seance["time"][:16],
                            "version": seance["version"].upper(),
                            "formats": [label for tag, label in PATHE_FORMATS.items() if tag in tags],
                            "event": "Avant-première" if "AVP" in tags else event,
                            "link": seance["refCmd"],
                            "release": (film["releaseAt"] or {}).get("FR_FR"),
                            "internal_ref": film.get("refVista"),
                            "poster": (film.get("posterPath") or {}).get("md"),
                            "directors": film.get("directors"),
                        }
                    )
        logger.info("%s : %s séances", cinema_name, len(rows) - count_before)
    pool.shutdown()
    return rows


def ugc_showings(start, end):
    """Toutes les séances UGC entre start et end, en lisant la page de séances jour par jour."""
    rows = []
    day = date.fromisoformat(start)
    while day.isoformat() <= end:
        for cinema_id, cinema_name in UGC_CINEMAS.items():
            page = fetch(
                "https://www.ugc.fr/showingsCinemaAjaxAction!getShowingsForCinemaPage.action",
                {"cinemaId": cinema_id, "date": day.isoformat()},
            )
            count_before = len(rows)
            # 1. Un bloc par film ; les blocs sans séance ce jour-là n'ont pas de data-showing
            for block in page.split('id="bloc-showing-film-')[1:]:
                release = re.search(r"Sortie le\s*<span[^>]*>([^<(]*)", block)
                poster = re.search(r'data-src="([^"]*/poster/[^"]*)"', block)
                directors = re.search(r">\s*De\s*<span[^>]*>([^<]*)", block)
                # 2. Chaque séance est une balise avec ses infos en attributs data-*
                for tag in re.findall(r'data-showing="[^>]*>', block):
                    attrs = dict(re.findall(r'data-([a-zA-Z]+)="([^"]*)"', tag))
                    room = re.search(r"screening-room\">\s*([^<]*?)\s*<", block[block.find(tag) :])
                    rows.append(
                        {
                            "cinema": cinema_name,
                            "title": html.unescape(attrs["film"]).title(),
                            "original_title": html.unescape(attrs["film"]),
                            "time": f"{day.isoformat()} {attrs['seanceHour']}",
                            "version": attrs["version"].upper(),
                            "formats": [],  # ponytail: UGC n'affiche que la salle, pas le format ; à ajouter si un UGC IMAX/4DX entre dans la liste
                            "event": html.unescape(attrs.get("labelNom") or "") or None,
                            "link": f"https://www.ugc.fr/reservationSeances.html?id={attrs['showing']}",
                            "release": html.unescape(release.group(1)).strip() if release else None,
                            "internal_ref": attrs["filmId"],
                            "room": room.group(1) if room else None,
                            "poster": poster.group(1) if poster else None,
                            "directors": html.unescape(directors.group(1)).strip() if directors else None,
                        }
                    )
            logger.info("%s %s : %s séances", cinema_name, day.isoformat(), len(rows) - count_before)
        day += timedelta(days=1)
    return rows


def has_old_ref(row):
    """Vrai si le film est entré il y a longtemps dans le catalogue de la chaîne (numéro interne bas)."""
    # ponytail: seuils fixés à l'œil en déc. 2026 (Pathé ~HO9000, UGC ~17500 pour les sorties du moment), à remonter de temps en temps
    number = int(re.sub(r"\D", "", row["internal_ref"] or "") or 0)
    limit = 4000 if row["cinema"].startswith("Pathé") else 15000
    return 0 < number < limit


def wikidata_year(title, directors):
    """Année de sortie d'origine selon Wikidata, en ne gardant que les films du même réalisateur.

    Le réalisateur départage les homonymes : "Moulin" (László Nemes) ne doit pas trouver Moulin Rouge (2001).
    """
    if not directors:
        return None
    wanted = [normalize(name) for name in directors.split(",") if name.strip()]
    # Pathé préfixe certaines ressorties ("Il était une fois... Taxi Driver", "La Séance Ciné Hits : QUANTUM OF SOLACE") :
    # on cherche aussi le titre seul, la partie après le dernier ":" ou "..."
    queries = {title, re.split(r"\s*(?::|\.\.\.|…)\s*", title)[-1]}
    years = []
    for query in queries:
        if not query:
            continue
        text = fetch(
            "https://query.wikidata.org/sparql",
            {"query": WIKIDATA_QUERY % query.replace('"', " "), "format": "json"},
            user_agent=WIKIDATA_USER_AGENT,
        )
        for result in json.loads(text)["results"]["bindings"]:
            found = normalize(result["directors"]["value"])
            if any(name in found for name in wanted):
                years.append(int(result["year"]["value"]))
    return min(years, default=None)


def release_date(text):
    """Date de sortie : "2026-12-09" (Pathé) ou "09 décembre 2026" (UGC) ; None si absente ou illisible."""
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    parts = text.split()
    if len(parts) == 3 and parts[1] in MONTHS and parts[0].isdigit() and parts[2].isdigit():
        return date(int(parts[2]), MONTHS.index(parts[1]) + 1, int(parts[0]))
    return None


def summarize(rows, today):
    """Regroupe les séances par film et décide nouveauté / ressortie."""
    # 1. Regroupement des séances de tous les cinémas par titre
    films = {}
    for row in rows:
        film = films.setdefault(
            normalize(row["title"]),
            {
                "title": row["title"],
                "poster": row["poster"],
                "directors": None,
                "years": [],
                "releases": [],
                "old_ref": False,
                "showings": [],
            },
        )
        if row["cinema"].startswith("Pathé"):  # titres Pathé mieux écrits que les MAJUSCULES UGC
            film["title"] = row["title"]
        film["poster"] = film["poster"] or row["poster"]
        film["directors"] = film["directors"] or row.get("directors")
        film["showings"].append(row)
        film["old_ref"] = film["old_ref"] or has_old_ref(row)
        if release_date(row["release"]):
            film["releases"].append(release_date(row["release"]))
        year = re.search(r"\d{4}", row["release"] or "")
        if year:
            film["years"].append(int(year.group()))

    # 2. Année Wikidata, mise en cache : l'année d'un film ne change pas, seuls les nouveaux films sont cherchés
    try:
        with open(YEARS_CACHE) as file:
            cache = json.load(file)
    except FileNotFoundError:
        cache = {}
    for film in films.values():
        film["cache_key"] = f"{normalize(film['title'])} | {normalize(film['directors'] or '')}"
    missing = [film for film in films.values() if film["cache_key"] not in cache]
    logger.info("Wikidata : %s films en cache, %s à chercher", len(films) - len(missing), len(missing))
    for film in missing:
        try:
            cache[film["cache_key"]] = wikidata_year(film["title"], film["directors"])  # None = pas trouvé, gardé aussi
            logger.info("  Wikidata : %s -> %s", film["title"], cache[film["cache_key"]])
        except urllib.error.HTTPError as error:
            # Panne passagère : pas mis en cache, on retentera au prochain lancement
            logger.warning("  Wikidata indisponible pour %r (%s), ignoré", film["title"], error.code)
    for film in films.values():
        film["wikidata_year"] = cache.get(film.pop("cache_key"))
    with open(YEARS_CACHE, "w") as file:
        json.dump(cache, file, ensure_ascii=False, indent=1, sort_keys=True)

    # 3. Ressortie si Wikidata ou une chaîne donne une vieille date de sortie, ou si le film est ancien dans son catalogue
    # (Pathé remet parfois la date de ressortie, ex. La La Land au 09/12/2026, d'où les autres indices)
    for film in films.values():
        known_year = film.pop("wikidata_year")
        if known_year:
            film["years"].append(known_year)
        year = min(film.pop("years"), default=None)
        old_date = bool(year and year <= today.year - RERELEASE_MIN_AGE)
        film["origin_year"] = year if old_date else None  # sinon c'est la date de ressortie, pas l'année d'origine
        film["rerelease"] = old_date or film.pop("old_ref")
        film["showings"].sort(key=lambda row: row["time"])
        # Date de sortie en France (Pathé et UGC sont d'accord, au pire on prend la plus tôt)
        first_release = min(film.pop("releases"), default=None)
        film["release"] = first_release.isoformat() if first_release else None
    return sorted(films.values(), key=lambda film: film["showings"][0]["time"])


def render(rows, today):
    """Écrit cine.html : le gabarit template.html avec les films injectés en JSON."""
    films = summarize(rows, today)
    data = {"films": films, "generated": today.isoformat()}
    # "</" échappé pour qu'un titre ne puisse pas fermer la balise <script>
    payload = json.dumps(data, ensure_ascii=False, indent=1).replace("</", "<\\/")
    with open("template.html") as file:
        page = file.read().replace("/*DATA*/null", payload)
    with open("cine.html", "w") as file:
        file.write(page)
    logger.info("cine.html : %s séances, %s films, %s ressorties", len(rows), len(films), sum(film["rerelease"] for film in films))
    return films


def parse_recipients(value):
    """MAIL_TO="moi@x.fr:Pathé Wilson;alex@y.fr:UGC Montaudran" -> [("moi@x.fr", "Pathé Wilson"), ...].

    Sans ":cinéma", la personne reçoit les films de tous les cinémas.
    """
    known = set(PATHE_CINEMAS.values()) | set(UGC_CINEMAS.values())
    recipients = []
    for item in value.split(";"):
        address, _, cinema = item.partition(":")
        address, cinema = address.strip(), cinema.strip() or None
        if not address:
            continue
        if cinema and cinema not in known:
            raise ValueError(f"Cinéma inconnu dans MAIL_TO : {cinema!r} (au choix : {', '.join(sorted(known))})")
        recipients.append((address, cinema))
    return recipients


def table_row(film, showings):
    """Une ligne de tableau : film, prochaine séance, nombre de séances, langues et formats."""
    first = showings[0]["time"]
    day = date.fromisoformat(first[:10])
    hour = f" {first[11:]}" if len(first) > 10 else ""  # pas d'heure tant que Pathé n'a pas publié les horaires
    # VF, VFST, VOST, VOSTF... ramenés à VF / VO
    languages = sorted({version[:2] for showing in showings for version in showing["version"].split("/")})
    formats = sorted({fmt for showing in showings for fmt in showing["formats"]})
    year = f' <span style="color:#888">({film["origin_year"]})</span>' if film["origin_year"] else ""
    cell = 'style="padding:6px 10px;border-bottom:1px solid #eee"'
    return (
        f"<tr><td {cell}><b>{html.escape(film['title'])}</b>{year}</td>"
        f"<td {cell}>{WEEKDAYS[day.weekday()]} {day.day}/{day.month}{hour}</td>"
        f'<td {cell} align="center">{len(showings)}</td>'
        f"<td {cell}>{' / '.join(languages)}</td>"
        f"<td {cell}>{' '.join(formats)}</td></tr>"
    )


def table(title, items):
    """Un titre et son tableau ; rien si la liste est vide."""
    if not items:
        return ""
    head = "".join(
        f'<th align="left" style="padding:6px 10px;background:#ffd23f">{name}</th>'
        for name in ["Film", "Prochaine séance", "Séances", "Langues", "Formats"]
    )
    rows = "".join(table_row(film, showings) for film, showings in items)
    return f'<h2 style="font-family:sans-serif">{title}</h2><table style="border-collapse:collapse;font-family:sans-serif;font-size:14px">{head}{rows}</table>'


def build_mail(films, cinema, today):
    """Sujet et corps HTML du mail pour un cinéma (None = tous), classé par date de sortie."""
    # 1. Pour chaque film, seulement les séances de ce cinéma ; tri alphabétique
    items = []
    for film in films:
        showings = [showing for showing in film["showings"] if cinema is None or showing["cinema"] == cinema]
        if showings:
            items.append((film, showings))
    items.sort(key=lambda item: normalize(item[0]["title"]))

    # 2. Tout le programme en 4 tableaux. Les films sortent le mercredi, jour du mail :
    # « sorties de la semaine » = sortis depuis le jeudi d'il y a 6 jours, jour du mail inclus
    week_start = (today - timedelta(days=6)).isoformat()
    reruns, new, coming, still = [], [], [], []
    for film, showings in items:
        release = film["release"] or ""  # sans date (concerts, opéras...) : rangé dans « toujours à l'affiche »
        if film["rerelease"]:
            reruns.append((film, showings))
        elif release > today.isoformat():
            coming.append((film, showings))  # avant-premières et préventes
        elif release >= week_start:
            new.append((film, showings))
        else:
            still.append((film, showings))
    place = cinema or "tes cinémas"
    subject = f"🍿 {cinema or 'Ciné'} : {len(reruns)} ressortie{'s' * (len(reruns) > 1)}, {len(new)} nouveauté{'s' * (len(new) > 1)}"
    body = f'<p style="font-family:sans-serif">Le programme des {DAYS_AHEAD} prochains jours à <b>{html.escape(place)}</b>.</p>'
    body += table("📼 Ressorties à l'affiche", reruns)
    body += table("✨ Sorties de la semaine", new)
    body += table("🔜 Prochainement (avant-premières)", coming)
    body += table("🎬 Toujours à l'affiche", still)
    body += f'<p style="font-family:sans-serif">Tous les cinémas, les horaires et les liens de réservation : <a href="{SITE_URL}">{SITE_URL}</a></p>'
    return subject, body


def send_mail(films, today, attach_page, test):
    """Un mail par destinataire, sur son cinéma. MAIL_USER, MAIL_PASSWORD (mot de passe d'application) et MAIL_TO viennent du .env.
    En test, chaque mail part chez MAIL_USER, avec le vrai destinataire dans le sujet pour savoir quelle version on lit."""
    recipients = parse_recipients(os.environ.get("MAIL_TO") or os.environ["MAIL_USER"])

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
        smtp.login(os.environ["MAIL_USER"], os.environ["MAIL_PASSWORD"])
        logger.info("Connecté à Gmail, %s destinataire(s)", len(recipients))
        for address, cinema in recipients:
            # Mail en HTML ; la page complète (tous cinémas) est en ligne, lien en bas du mail
            subject, body = build_mail(films, cinema, today)
            to = os.environ["MAIL_USER"] if test else address
            if test:
                subject = f"[TEST pour {address}] {subject}"
            message = EmailMessage()
            message["Subject"] = subject
            message["From"] = os.environ["MAIL_USER"]
            message["To"] = to
            message.set_content(f"Ce mail est en HTML. Toutes les séances : {SITE_URL}")
            message.add_alternative(body, subtype="html")
            if attach_page:
                # Secours si la mise en ligne a échoué : la page du jour voyage avec le mail
                with open("cine.html", "rb") as file:
                    message.add_attachment(file.read(), maintype="text", subtype="html", filename=f"{today:%Y%m%d}_cine.html")
            smtp.send_message(message)
            logger.info("Mail envoyé à %s (%s) : %s", to, cinema or "tous les cinémas", subject)


def publish(today):
    """Met la page en ligne (GitHub Pages) : copie dans docs/ puis git push, avec la deploy key configurée dans .git/config."""
    shutil.copy("cine.html", "docs/index.html")
    subprocess.run(["git", "add", "docs/index.html"], check=True)
    # Rien à committer si la page n'a pas changé depuis le dernier envoi : pas une erreur
    subprocess.run(["git", "commit", "-q", "-m", f"chore: programme du {today}", "docs/index.html"], check=False)
    try:
        subprocess.run(["git", "push", "-q", "origin", "main"], check=True)
    except subprocess.CalledProcessError:
        # Clé absente, GitHub en panne, réseau coupé : le mail part quand même, avec la page en pièce jointe
        logger.error("Mise en ligne ratée, la page part en pièce jointe")
        return False
    logger.info("Page publiée : %s", SITE_URL)
    return True


def main():
    args = parse_arguments()
    # Vérifié avant le téléchargement (~1 min) plutôt qu'au moment d'envoyer
    if (args.mail or args.test) and "MAIL_USER" not in os.environ:
        raise SystemExit("MAIL_USER absent : lance avec  uv run --env-file .env cine.py --mail (ou --test)")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    today = args.date
    start, end = today.isoformat(), (today + timedelta(days=DAYS_AHEAD)).isoformat()
    logger.info("Séances du %s au %s", start, end)
    rows = pathe_showings(start, end) + ugc_showings(start, end)
    # Copie brute des séances, pratique pour régénérer la page sans tout re-télécharger
    with open("seances.json", "w") as file:
        json.dump(rows, file, ensure_ascii=False, indent=1)
    films = render(rows, today)
    if args.mail or args.test:
        # En test, rien ne part sur GitHub : la page voyage en pièce jointe
        published = publish(today) if not args.test else False
        send_mail(films, today, attach_page=not published, test=args.test)
    logger.info("Terminé")


if __name__ == "__main__":
    main()
