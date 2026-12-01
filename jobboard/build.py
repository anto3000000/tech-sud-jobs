#!/usr/bin/env python3
"""Merge every source into the single feed the site reads.

    python jobboard/build.py

Inputs (whichever exist):
    jobboard/data/wttj_paca.json          Layer 1  (already normalized, tech-filtered)
    jobboard/data/wttj_remote_fr.json     Layer 1  full-remote France (city "Remote", scope "remote-fr")
    jobboard/data/francetravail_paca.json Layer 1c (already normalized, tech-filtered)
    jobboard/data/ats_jobs.json           Layer 3  (fetch_jobs.py output, raw shape)

Steps: normalize -> keep PACA + Tech/Data/Product -> de-duplicate
(company+title; a direct-ATS link beats a WTTJ link) -> drop postings whose
link 404s (LINKCHECK=0 skips) -> sort newest first.

Outputs:
    jobboard/site/jobs.json          feed for the static site
    jobboard/data/jobs.json          same, for inspection
"""
import hashlib
import json
import os
import re
import socket
import sys
import unicodedata
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
from jobboard.classify import classify, CORE  # noqa: E402

DATA = os.path.join(HERE, "data")
SITE = os.path.join(HERE, "site")

PACA_RX = re.compile(
    r"\b(aix|marseille|nice|sophia|antipolis|antibes|cannes|toulon|avignon|"
    r"rousset|carros|marignane|valbonne|gemenos|la ciotat|manosque|gap|"
    r"saint.paul.lez.durance|cadarache|six.fours|vitrolles|pertuis|aubagne|gardanne|"
    r"fos.sur.mer|istres|martigues|salon.de.provence|meyreuil|venelles|bouc.bel.air|"
    r"biot|mougins|grasse|frejus|fr[eé]jus|hy[eè]res|la seyne|draguignan|le tholonet|"
    r"provence|paca|alpes-maritimes|bouches-du-rh|\bvar\b|vaucluse|hautes-alpes|"
    r"alpes-de-haute|cote d.azur|\b06\d{3}\b|\b13\d{3}\b|\b83\d{3}\b|\b84\d{3}\b|"
    r"\b(06|13|83|84|04|05)\b)",
    re.I,
)
REMOTE_RX = re.compile(r"\b(remote|t[eé]l[eé]travail|full.?remote|100%\s*remote|"
                       r"anywhere|partout en france)\b", re.I)
# ATS boards are worldwide; a Lever/Greenhouse feed for an FR company still lists
# its Madrid / NYC / Bangalore roles. Reject anything explicitly anchored abroad.
FOREIGN_RX = re.compile(
    r"\b(madrid|barcelona|sevilla|lisbon|lisboa|porto|london|manchester|dublin|"
    r"berlin|munich|münchen|hamburg|frankfurt|cologne|amsterdam|rotterdam|"
    r"brussels|bruxelles|antwerp|milan|milano|rome|roma|turin|madrid|"
    r"new york|nyc|san francisco|sfo|seattle|austin|boston|chicago|denver|"
    r"atlanta|miami|los angeles|toronto|montreal|vancouver|qu[eé]bec|"
    r"sydney|melbourne|singapore|bangalore|bengaluru|mumbai|hyderabad|tokyo|"
    r"warsaw|warszawa|krakow|kraków|prague|praha|bucharest|bucurești|sofia|"
    r"tallinn|vilnius|casablanca|tunis|cairo|dubai|tel aviv|bangkok|"
    r"são paulo|sao paulo|mexico city|bogota|bogotá|buenos aires|"
    r"remote\s*[-–,]?\s*(?:us|usa|u\.s\.|uk|emea|apac|latam|na\b|north america|"
    r"germany|spain|italy|india|poland|portugal|brazil|canada|australia))\b",
    re.I,
)


# A remote role outside PACA is only useful if it can be done from France:
# the location must say so (or say nothing beyond "remote"). "Spain - Remote",
# "Montréal - Remote", "Anywhere in Belgium" are anchored elsewhere -> out.
FR_OK_RX = re.compile(
    r"(france|français|francais|\bfr\b|paris|lyon|bordeaux|toulouse|nantes|lille|"
    r"rennes|strasbourg|montpellier|grenoble|europe|emea|à distance|a distance|"
    r"t[eé]l[eé]travail)", re.I)
# Companies known to be full-remote: their France-remote postings count as PACA-reachable.
FULL_REMOTE_COMPANIES = {"alan", "pennylane", "aircall", "lemlist"}
BARE_REMOTE_RX = re.compile(r"^\W*(remote|anywhere|worldwide|global)?\W*$", re.I)


# Recruiters occasionally publish a dummy posting to preview their WTTJ page
# layout (title flagged "[TEST]" / "NE PAS POSTULER" — e.g. La Poste Groupe,
# Sept. 2026). Drop these before they ever reach the feed.
TEST_POSTING_RX = re.compile(r"\btest\b.{0,20}ne pas postuler|ne pas postuler.{0,20}\btest\b", re.I)


# Recruitment firms post the same full-remote role for their clients; the client's
# own posting (when it exists) is the one worth linking.
REMOTE_FR_SKIP_COMPANIES = {"bluecoders"}


def _is_test_posting(title):
    return bool(TEST_POSTING_RX.search(title or ""))


def _remote_ok_from_france(loc):
    return bool(FR_OK_RX.search(loc)) or bool(BARE_REMOTE_RX.match(loc))


def _is_foreign(*fields):
    return bool(FOREIGN_RX.search(" ".join(str(f or "") for f in fields)))


def _slug(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def _norm_title(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\(?\b[hf]/?[hfx]\b\)?|\bm/f\b|\bw/m\b|\(f/h\)|\(h/f\)", "", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


JOB_ID_MAP_PATH = os.path.join(DATA, "job_id_map.json")


def _load_job_id_map():
    try:
        return json.load(open(JOB_ID_MAP_PATH, encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_job_id_map(m):
    os.makedirs(DATA, exist_ok=True)
    with open(JOB_ID_MAP_PATH, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=0, sort_keys=True)


def _ats_job_id(id_map, source_ats, company, title, url):
    """Stable id for an ATS-sourced job -> the offer's URL slug is a hash of
    this, so it MUST stay constant for "the same job" across builds, or every
    previously published link (newsletter, Google index, sitemap) 404s
    instead of hitting the tombstone redirect.

    Keyed on (company, normalized title) — the same pair dedupe() matches on
    — and cached in id_map (persisted across builds): a repost that gets a
    fresh URL at the ATS, or a dedupe winner flipping between two records for
    the same role, must not change the id. `id_map` is mutated in place with
    any newly minted id."""
    company_slug = _slug(company)
    norm_title = _norm_title(title)
    if company_slug and norm_title:
        key = company_slug + "|" + norm_title
        cached = id_map.get(key)
        if cached:
            return cached
        h = hashlib.sha1(key.encode()).hexdigest()[:10]
        new_id = "ats:%s:%s" % (source_ats, h)
        id_map[key] = new_id
        return new_id
    # no stable key to hash on -> fall back to the old url+title hash so
    # these rows don't all collide onto the same id (not cached: nothing
    # stable to key the cache on)
    h = hashlib.sha1(((url or "") + (title or "")).encode()).hexdigest()[:10]
    return "ats:%s:%s" % (source_ats, h)


def _page_slugify(s):
    """dash-slug for URLs — MUST stay in sync with render_pages.slugify."""
    s = str(s or "").lower()
    for a, b in (("c++", "cpp"), ("c#", "csharp"), (".net", "dotnet"), ("f#", "fsharp"),
                 ("node.js", "nodejs"), ("next.js", "nextjs")):
        s = s.replace(a, b)
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return re.sub(r"-{2,}", "-", s)


def job_slug(j):
    """Stable per-offer slug -> site/offre/<slug>.html.
    MUST stay in sync with render_pages.job_slug (the SPA links to these files)."""
    base = _page_slugify("%s-%s" % (j.get("company", ""), j.get("title", "")))[:70].strip("-")
    h = hashlib.sha1(j["id"].encode()).hexdigest()[:6]
    return "%s-%s" % (base, h) if base else h


# postal codes that show up as a bare "city" (France Travail / ATS location
# fields); only the ones seen in the feed, extend as they appear
CITY_POSTCODE = {"83190": "Ollioules"}

# folded key (ascii, lowercase, spaces) -> canonical name. Typos, all-caps,
# hyphen/case variants, hamlets and sites folded into their commune
# (Montfavet = Avignon, La Vigie = La Ciotat, CEA Cadarache = Saint-Paul-lès-
# Durance), and region-level labels collapsed to a single spelling.
CITY_TABLE = {
    "aix en provence": "Aix-en-Provence", "aix": "Aix-en-Provence",
    "ais en provence": "Aix-en-Provence", "aix en provcence": "Aix-en-Provence",
    "sophia antipolis": "Sophia Antipolis", "biot sophia antipolis": "Sophia Antipolis",
    "valbonne crete": "Valbonne", "valbonne sophia antipolis": "Valbonne",
    "marseille area": "Marseille",
    "la ciotat la vigie": "La Ciotat",
    "avignon montfavet": "Avignon", "montfavet": "Avignon",
    "cadarache": "Saint-Paul-lès-Durance",
    "saint paul lez durance": "Saint-Paul-lès-Durance",
    "saint paul les durance": "Saint-Paul-lès-Durance",
    "st paul les durance": "Saint-Paul-lès-Durance",
    "gemenos": "Gémenos", "berre l etang": "Berre-l'Étang",
    "penne sur huveaune": "La Penne-sur-Huveaune",
    "la penne sur huveaune": "La Penne-sur-Huveaune",
    "six fours les plages": "Six-Fours-les-Plages",
    "la seyne sur mer": "La Seyne-sur-Mer", "cagnes sur mer": "Cagnes-sur-Mer",
    "saint laurent du var": "Saint-Laurent-du-Var",
    "mandelieu la napoule": "Mandelieu-la-Napoule",
    "salon de provence": "Salon-de-Provence", "l isle sur la sorgue": "L'Isle-sur-la-Sorgue",
    "les pennes mirabeau": "Les Pennes-Mirabeau", "aubagne": "Aubagne",
    "provence alpes cote d azur": "Provence-Alpes-Côte d'Azur",
    "provence alpes cote dazur": "Provence-Alpes-Côte d'Azur",
}
# "Marseille 15E Arrondissement", "Marseille 8e", "Marseille 13008" -> Marseille
_ARRDT_RX = re.compile(r"^(marseille|paris|lyon)\s+(\d{1,2}\s*(e|er|eme)?|13\d{3})"
                       r"(\s+arrondissement)?$")


def canon_city(c):
    if not c:
        return None
    c = re.sub(r"\s+", " ", str(c)).strip(" ,-")
    if c in CITY_POSTCODE:
        return CITY_POSTCODE[c]
    low = unicodedata.normalize("NFKD", c.replace("\u2019", "'")).encode(
        "ascii", "ignore").decode().lower()
    low = re.sub(r"[\s'-]+", " ", low).strip()
    if low in CITY_TABLE:
        return CITY_TABLE[low]
    m = _ARRDT_RX.match(low)
    if m:
        return m.group(1).capitalize()
    if c.isupper():           # "AVIGNON" -> "Avignon", "LA GARDE" -> "La Garde"
        c = re.sub(r"[A-Za-zÀ-ÿ]+", lambda w: w.group(0).capitalize(), c)
    return c[:1].upper() + c[1:]


# raw contract strings are a mess across the three sources: "FullTime",
# "Permanent Contract", "fulltime_permanent", "CDD - 7 Mois", English vs French,
# and — worst — stages / alternances mis-tagged "CDI" / "Full-time" by the ATS.
# Fold everything to a small closed set. The title wins when it explicitly names
# a stage / alternance / VIE, because that is exactly where the source lies.
_CONTRACT_TITLE_RX = [
    ("Stage",      re.compile(r"\b(?:stage|stagiaire|internship|intern)\b", re.I)),
    ("Alternance", re.compile(r"\b(?:alternance|alternant\w*|apprenti\w*|"
                              r"contrat\s+pro\w*|work[ -]?study)\b", re.I)),
    ("VIE",        re.compile(r"\bVIE\b|\bV\.I\.E\.?\b|[Vv]olontariat [Ii]nternational")),
]
_CONTRACT_MAP = {
    "cdi": "CDI", "fulltime": "CDI", "full time": "CDI", "full-time": "CDI",
    "permanent": "CDI", "permanent contract": "CDI", "fulltime_permanent": "CDI",
    "permanent full time employee": "CDI", "regular": "CDI",
    "cdd": "CDD", "temporary": "CDD", "temporary contract": "CDD",
    "contract": "CDD", "fixed-term": "CDD", "fulltime_fixed_term": "CDD",
    "stage": "Stage", "stagiaire": "Stage", "intern": "Stage", "internship": "Stage",
    "alternance": "Alternance", "apprentissage": "Alternance",
    "apprenticeship": "Alternance", "contrat de professionnalisation": "Alternance",
    "vie": "VIE", "v.i.e": "VIE", "volontariat international": "VIE",
    "freelance": "Freelance", "contractor": "Freelance", "independant": "Freelance",
    "interim": "Intérim", "temp": "Intérim",
    "parttime": "Temps partiel", "part time": "Temps partiel",
    "part-time": "Temps partiel",
}
_CONTRACT_FRAGS = [
    ("stagiaire", "Stage"), ("stage", "Stage"), ("internship", "Stage"),
    ("intern", "Stage"), ("alternance", "Alternance"), ("apprenti", "Alternance"),
    ("fixed", "CDD"), ("cdd", "CDD"), ("temporary", "CDD"),
    ("cdi", "CDI"), ("permanent", "CDI"), ("full", "CDI"),
    ("freelance", "Freelance"), ("interim", "Intérim"), ("vie", "VIE"),
]


def canon_contract(raw, title=None):
    for label, rx in _CONTRACT_TITLE_RX:
        if title and rx.search(title):
            return label
    if not raw:
        return None
    key = unicodedata.normalize("NFKD", str(raw)).encode("ascii", "ignore").decode().lower()
    key = re.sub(r"\s+", " ", key).strip(" .")
    key = re.sub(r"\s*[-–—/]\s*\d+\s*(?:mois|month|months|an|ans|year|years|"
                 r"semaines?|weeks?|jours?|days?)\b.*$", "", key).strip()
    if key in _CONTRACT_MAP:
        return _CONTRACT_MAP[key]
    for frag, label in _CONTRACT_FRAGS:
        if frag in key:
            return label
    return raw  # unknown value: keep it rather than hide the job from the facet


def _is_paca(*fields):
    hay = " ".join(str(f or "") for f in fields)
    return bool(PACA_RX.search(hay))


def load_wttj():
    p = os.path.join(DATA, "wttj_paca.json")
    if not os.path.exists(p):
        return []
    rows = json.load(open(p, encoding="utf-8"))
    for r in rows:
        r.setdefault("source", "wttj")
        # always trust the current classifier (it has the same title + profession
        # + persisted stack that wttj_enrich used): keeps pre-tagged rows in sync
        # with rule changes without a re-scrape — e.g. "Business Developer" -> None
        # (dropped), "Business Analyst" -> data. None rows are filtered in main().
        r["category"] = classify(r.get("title"), r.get("profession"), stack=r.get("stack"))
    return rows + load_wttj_remote_fr({r.get("id") for r in rows})


def load_wttj_remote_fr(paca_ids):
    """Full-remote France postings (sources/wttj.py --remote-fr): open to
    someone living in Marseille even when the office is in Paris. Shown as
    city "Remote" and tagged `scope: remote-fr` so the PACA market stats
    (history.py ledger, barometer) can leave them out. Core tech only — the
    adjacent bucket (growth, CSM, SEO consulting) is mostly noise here."""
    p = os.path.join(DATA, "wttj_remote_fr.json")
    if not os.path.exists(p):
        return []
    out = []
    for r in json.load(open(p, encoding="utf-8")):
        if r.get("id") in paca_ids:          # already listed with its PACA office
            continue
        if _slug(r.get("company")) in REMOTE_FR_SKIP_COMPANIES:
            continue
        if _is_foreign(r.get("title")):      # "Freelance – Québec", "Remote - UK"
            continue
        r.setdefault("source", "wttj")
        r["category"] = classify(r.get("title"), r.get("profession"), stack=r.get("stack"))
        if r["category"] not in CORE:
            continue
        r.update(city="Remote", cities=[], department=None, region=None, remote="full remote",
                 scope="remote-fr")
        out.append(r)
    return out


def load_ft():
    """Layer 1c — France Travail. Rows are already normalized + tech-filtered
    by sources/francetravail.py; re-run the classifier to stay in sync with
    rule changes, and keep only PACA-located ones."""
    p = os.path.join(DATA, "francetravail_paca.json")
    if not os.path.exists(p):
        return []
    rows = json.load(open(p, encoding="utf-8"))
    out = []
    for r in rows:
        r.setdefault("source", "francetravail")
        r["category"] = classify(r.get("title"), r.get("profession"))
        if not r.get("category"):
            continue
        if not (_is_paca(r.get("city"), r.get("department"), r.get("region"))
                or REMOTE_RX.search(str(r.get("remote") or ""))):
            continue
        out.append(r)
    return out


def _excerpt(txt, n=340):
    txt = re.sub(r"\s+", " ", (txt or "")).strip()
    if not txt:
        return None
    return (txt[:n].rsplit(" ", 1)[0] + "…") if len(txt) > n else txt


_SENT_SPLIT = re.compile(r"(?<=[.!?…])\s+|\n+")
_HEADING = re.compile(r"^[^.!?]{0,60}:$")


def _words(s):
    s = unicodedata.normalize("NFKD", s.lower()).encode("ascii", "ignore").decode()
    return re.findall(r"[a-z0-9]+", s)


def _shingles(words, n=5):
    return {" ".join(words[i:i + n]) for i in range(max(1, len(words) - n + 1))}


def strip_company_boilerplate(jobs):
    """Large employers prepend the same employer-brand intro to every posting
    (Airbus: "Envie de déployer vos ailes ?…"), so every card showed the same
    excerpt. Rebuild the card excerpt without the boilerplate; the full
    description on the offer page is untouched.

    Matching is on 5-word shingles, not whole sentences: the same intro comes
    back with small edits (nbsp, a line break merging two sentences, one
    reworded clause). A shingle seen in 2+ of a company's distinct postings is
    shared text (intros are often per team or per site, not company-wide),
    and a sentence that is at least half shared text is boilerplate. Near-identical
    postings (one role posted per city: "Développeur JAVA - VITROLLES /
    AVIGNON / …") count once, or their whole body would look shared."""
    by_co = {}
    for j in jobs:
        if j.get("description"):
            by_co.setdefault(j.get("company_slug") or _slug(j.get("company")), []).append(j)
    for group in by_co.values():
        split = []
        families = []   # shingle set of the first posting of each distinct body
        for j in group:
            sents = [s.strip() for s in _SENT_SPLIT.split(j["description"]) if s.strip()]
            sh = [_shingles(_words(s)) for s in sents]
            split.append((sents, sh))
            body = set().union(*sh)
            for fam in families:
                if len(body & fam) >= 0.8 * max(len(body), len(fam)):
                    break
            else:
                families.append(set(body))
        if len(families) < 2:
            continue
        counts = {}
        for fam in families:
            for k in fam:
                counts[k] = counts.get(k, 0) + 1
        for j, (sents, sh) in zip(group, split):
            kept = [s for s, ks in zip(sents, sh)
                    if sum(counts.get(k, 0) >= 2 for k in ks) < 0.5 * len(ks)]
            # drop orphan section labels ("Job Description:", "Votre mission :")
            while kept and _HEADING.match(kept[0]):
                kept.pop(0)
            if kept and len(kept) < len(sents):
                j["description_excerpt"] = _excerpt(" ".join(kept))


# Workday ships metro labels ("Marseille Area") for sites that are really in
# Marignane / Vitrolles / Les Milles; the description names the actual site
_AREA_RX = re.compile(r"\bArea\b", re.I)
_SITE_RX = re.compile(
    r"(?:\bsite (?:de |d['’]\s*)|\bbas[ée]e?s? (?:à|a) |\bLieu\s*:\s*|"
    r"\bimplant[ée]e?s? (?:à|a) |\bin )"
    r"(Aix[- ]les[- ]Milles|Aix[- ]en[- ]Provence|Marignane|Vitrolles|Marseille|"
    r"Istres|Gémenos|La Ciotat|Toulon|Ollioules|Nice|Sophia[- ]Antipolis|Cannes|"
    r"Valbonne|Rousset|Aubagne|Martigues)\b", re.I)


def _site_from_description(desc):
    m = _SITE_RX.search(desc or "")
    if not m:
        return None
    site = m.group(1)
    if re.match(r"aix[- ]les[- ]milles", site, re.I):   # Les Milles is part of Aix
        return "Aix-en-Provence"
    return canon_city(site)


def load_ats():
    p = os.path.join(DATA, "ats_jobs.json")
    if not os.path.exists(p):
        return []
    raw = json.load(open(p, encoding="utf-8"))
    id_map = _load_job_id_map()
    out = []
    for j in raw:
        loc = j.get("location") or ""
        remote = str(j.get("remote") or "")
        # a foreign office (or "Remote - US") is a hard no, whatever else matches
        if _is_foreign(loc):
            continue
        # "hybrid" / "none" are not remote; only an explicit remote marker counts.
        # NB: department is a free-text category (Aircall ships "13009 - Onboarding")
        # -> never feed it to the PACA postal-code regex.
        is_remote = bool(REMOTE_RX.search(loc)) or remote.lower() in ("remote", "fully", "true", "yes")
        # PACA only: a "Remote" / "France" posting is not a PACA job (Rennes,
        # Toulouse... are flagged remote by some ATS) -> the location must name PACA
        if not _is_paca(loc):
            if not (_slug(j.get("company")) in FULL_REMOTE_COMPANIES
                    and is_remote and _remote_ok_from_france(loc)):
                continue
        cat = classify(j.get("title"), j.get("department"))
        if cat is None:
            continue
        city = None
        # ";" also separates multi-office postings ("Paris, France; Marseille, France")
        # — without it the PACA filter below keeps the whole "France; Marseille" chunk
        m = re.split(r"[,/(|;]", loc)
        # multi-site postings ("Blagnac, Aix-en-Provence, Toulouse"): show the PACA site
        m = [x for x in m if _is_paca(x)] or m
        if m and m[0].strip():
            city = m[0].strip()
        if _AREA_RX.search(loc):
            city = _site_from_description(j.get("description")) or city
        out.append({
            "id": _ats_job_id(id_map, j.get("source_ats"), j.get("company"),
                              j.get("title"), j.get("url")),
            "title": (j.get("title") or "").strip(),
            "company": j.get("company"),
            "company_slug": _slug(j.get("company")),
            "city": city if (city and _is_paca(city)) else ("Remote" if is_remote else city),
            "cities": [city] if city else [],
            "department": j.get("department"),
            "region": "Provence-Alpes-Côte d'Azur" if _is_paca(loc) else None,
            "contract": j.get("contract"),
            "remote": "remote" if is_remote else None,
            "category": cat,
            "profession": None,
            "salary": None,
            "experience_min_years": None,
            "published_at": j.get("published_at"),
            "url": j.get("url"),
            "source": j.get("source_ats") or "ats",
            "careers_url": j.get("careers_url"),
            "description": j.get("description") or None,
            "description_excerpt": _excerpt(j.get("description")),
        })
    _save_job_id_map(id_map)
    return out


# link-quality rank when the same (company, title) shows up in several sources:
# a direct ATS link beats a WTTJ link beats a France Travail aggregator link.
SOURCE_RANK = {"francetravail": 0, "wttj": 1}   # anything else (direct ATS) = 2


def dedupe(rows):
    best = {}
    for r in rows:
        key = (_slug(r.get("company")), _norm_title(r.get("title")))
        if not key[0] or not key[1]:
            key = (r.get("id"),)
        cur = best.get(key)
        if cur is None:
            best[key] = r
            continue
        # prefer the best link source, then the one with a salary, then newest
        def score(x):
            return (
                SOURCE_RANK.get(x.get("source"), 2),
                1 if x.get("salary") else 0,
                x.get("published_at") or "",
            )
        best[key] = max((cur, r), key=score)
    return list(best.values())


LINK_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
# more than this share of dead links = our network is broken, not the offers
MAX_DEAD_SHARE = 0.25


def _link_dead(url):
    """True only when the posting is certainly gone: 404 / 410, or a host
    that doesn't resolve. 403s (Cloudflare on SmartRecruiters / WTTJ),
    timeouts, TLS quirks and 5xx are kept — we can't tell from here."""
    if not url:
        return False
    req = urllib.request.Request(url, headers={"User-Agent": LINK_UA, "Accept": "text/html"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read(1024)
        return False
    except urllib.error.HTTPError as e:
        return e.code in (404, 410)
    except urllib.error.URLError as e:
        return isinstance(e.reason, socket.gaierror)
    except Exception:  # noqa: BLE001 - network layer, keep the job on doubt
        return False


def drop_dead_links(jobs):
    """Expired postings linger in source feeds (France Travail keeps pointing at
    410'd join.com offers, WTTJ at a removed apply page): check every outbound
    link once per build. A dead `apply_url` falls back to `url` (the WTTJ page);
    a dead `url` with nothing else to point at drops the job. LINKCHECK=0 skips."""
    urls = sorted({u for j in jobs for u in (j.get("url"), j.get("apply_url")) if u})
    with ThreadPoolExecutor(24) as ex:
        dead = {u for u, d in zip(urls, ex.map(_link_dead, urls)) if d}
    print("  link check : %d/%d dead" % (len(dead), len(urls)), file=sys.stderr)
    if urls and len(dead) > MAX_DEAD_SHARE * len(urls):
        print("  link check : too many dead links — network issue? keeping all", file=sys.stderr)
        return jobs
    out, total, dropped = [], {}, {}
    for j in jobs:
        src = j.get("source")
        total[src] = total.get(src, 0) + 1
        if j.get("apply_url") in dead:
            j["apply_url"] = None
        if j.get("url") in dead and not j.get("apply_url"):
            dropped[src] = dropped.get(src, 0) + 1
            print("    drop %s  %s" % (src, j.get("url")), file=sys.stderr)
            continue
        out.append(j)
    # a source losing most of its links at once = a broken URL builder in the
    # adapter (Workday, Nov 2026: 93/93 links 404'd), not mass expiry -> make
    # it show up as a warning on the GitHub Actions run
    for src, n in sorted(dropped.items()):
        if n >= 3 and n > 0.3 * total[src]:
            print("::warning title=Dead links::%s: %d/%d job links 404 — check the "
                  "adapter's URL format" % (src, n, total[src]))
    return out


SEEN_PATH = os.path.join(DATA, "seen.json")
NEW_WINDOW_DAYS = 10


def stamp_first_seen(jobs, now_iso):
    """Persist id -> first date we ever saw it; stamp first_seen / is_new on each
    job so the daily cron can surface genuinely new postings (WTTJ published_at
    is unreliable — often a re-publication date)."""
    try:
        seen = json.load(open(SEEN_PATH, encoding="utf-8"))
    except (OSError, ValueError):
        seen = {}
    cutoff = (datetime.now(timezone.utc) - timedelta(days=NEW_WINDOW_DAYS)).isoformat()
    for j in jobs:
        jid = j.get("id")
        if not jid:
            continue
        first = seen.get(jid)
        if not first:
            first = seen[jid] = now_iso
        j["first_seen"] = first
        j["is_new"] = first >= cutoff
    # prune ids that fell out of the feed long ago -> keep the file bounded
    live = {j.get("id") for j in jobs}
    for jid in list(seen):
        if jid not in live and seen[jid] < cutoff:
            del seen[jid]
    os.makedirs(DATA, exist_ok=True)
    with open(SEEN_PATH, "w", encoding="utf-8") as f:
        json.dump(seen, f, ensure_ascii=False, indent=0, sort_keys=True)
    return seen


def main():
    wttj = load_wttj()
    ft = load_ft()
    ats = load_ats()
    print("  wttj rows : %d" % len(wttj), file=sys.stderr)
    print("  ft   rows : %d (PACA+tech)" % len(ft), file=sys.stderr)
    print("  ats  rows : %d (PACA+tech)" % len(ats), file=sys.stderr)

    lead_contract = re.compile(
        r"^\s*(cdi|cdd|stage|stagiaire|alternance|apprentissage|freelance|vie|"
        r"internship|apprenticeship|contract|full[ -]?time|part[ -]?time|interim)\b"
        r"[\s:_/–-]*", re.I)
    for r in wttj + ft + ats:
        t = (r.get("title") or "").strip()
        # fold the contract to the closed set, letting the *raw* title (before we
        # strip its "Stage -" / "Alternance :" prefix below) override a source
        # that mis-tagged a work-study role as CDI / Full-time
        r["contract"] = canon_contract(r.get("contract"), t)
        stripped = lead_contract.sub("", t).strip(" :–-—/")
        if len(stripped) > 6:
            r["title"] = stripped
        if r.get("city") not in (None, "Remote"):
            r["city"] = canon_city(r["city"])
        r["cities"] = sorted({canon_city(c) for c in (r.get("cities") or []) if c})

    merged = dedupe(wttj + ft + ats)
    # keep core + adjacent; expose the split to the UI via `category`
    merged = [m for m in merged if m.get("category")]
    merged = [m for m in merged if not _is_test_posting(m.get("title"))]
    strip_company_boilerplate(merged)

    if os.environ.get("LINKCHECK", "1") != "0":
        merged = drop_dead_links(merged)

    # CI guard: if a source API silently changes shape we can end up with an
    # almost-empty feed. Fail loudly instead of deploying it. Override locally
    # with ALLOW_SMALL_FEED=1 (e.g. when testing on a partial dataset).
    min_jobs = int(os.environ.get("MIN_JOBS", "150"))
    if len(merged) < min_jobs and not os.environ.get("ALLOW_SMALL_FEED"):
        sys.exit("ERROR: only %d jobs after merge (< %d) — refusing to write a "
                 "near-empty feed. Set ALLOW_SMALL_FEED=1 to override."
                 % (len(merged), min_jobs))

    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    seen = stamp_first_seen(merged, now_iso)
    merged.sort(key=lambda j: (j.get("first_seen") or "", j.get("published_at") or ""),
                reverse=True)

    for m in merged:
        m["slug"] = job_slug(m)   # link target for the SPA -> site/offre/<slug>.html

    by_cat, by_src, by_city = {}, {}, {}
    for m in merged:
        by_cat[m["category"]] = by_cat.get(m["category"], 0) + 1
        by_src[m["source"]] = by_src.get(m["source"], 0) + 1
        c = m.get("city") or "?"
        by_city[c] = by_city.get(c, 0) + 1

    new_count = sum(1 for m in merged if m.get("is_new"))
    feed = {
        "generated_at": now_iso,
        "region": "Provence-Alpes-Côte d'Azur",
        "count": len(merged),
        "companies": len({m["company"] for m in merged}),
        "new_count": new_count,
        "by_category": by_cat,
        "by_source": by_src,
        "jobs": merged,
    }
    print("  new since last run : %d  (seen db: %d ids)" % (new_count, len(seen)), file=sys.stderr)

    os.makedirs(SITE, exist_ok=True)
    for path in (os.path.join(SITE, "jobs.json"), os.path.join(DATA, "jobs.json")):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(feed, f, ensure_ascii=False, indent=2)

    print("\n  merged (deduped)   : %d jobs / %d companies"
          % (feed["count"], feed["companies"]), file=sys.stderr)
    print("  by category        : %s" % by_cat, file=sys.stderr)
    print("  by source          : %s" % by_src, file=sys.stderr)
    print("  top cities         : %s" % ", ".join(
        "%s(%d)" % (k, v) for k, v in sorted(by_city.items(), key=lambda x: -x[1])[:10]),
        file=sys.stderr)
    print("\nwrote jobboard/site/jobs.json + jobboard/data/jobs.json", file=sys.stderr)


if __name__ == "__main__":
    main()
