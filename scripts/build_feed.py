#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Collecte des flux RSS + interrogation d'Altmetric, cote serveur.

Lance par GitHub Actions plusieurs fois par jour. Ecrit data/feed.json,
que la page index.html lit ensuite directement (meme origine, aucun proxy).

Le fichier est CUMULATIF : les articles deja vus sont conserves meme
lorsqu'ils disparaissent du flux RSS d'origine.
"""

import datetime as dt
import difflib
import html
import json
import pathlib
import re
import sys
import time

import feedparser
import requests

ROOT = pathlib.Path(__file__).resolve().parent.parent
SOURCES_FILE = ROOT / "sources.json"
OUT_FILE = ROOT / "data" / "feed.json"

RETENTION_DAYS = 120        # on oublie les articles plus vieux que ca
MAX_ITEMS = 4000            # plafond de securite sur la taille du fichier
ALT_RECHECK_HOURS = 24      # delai minimal avant de re-interroger Altmetric
ALT_FRESH_DAYS = 45         # au-dela, on ne re-interroge plus (couverture figee)
ALT_PAUSE = 1.1             # secondes entre deux appels Altmetric (politesse)
ALT_MAX_CALLS = 250         # plafond d'appels Altmetric par execution
ABS_PAUSE = 0.4             # secondes entre deux appels Crossref (politesse)
ABS_MAX_CALLS = 120         # plafond d'appels Crossref par execution
ABS_MIN_LEN = 120           # en deca, un resume est juge inutilisable
DOI_MAX_CALLS = 80          # plafond de recherches de DOI par execution
DOI_MIN_RATIO = 0.90        # ressemblance minimale entre les deux titres
PAGE_TITLE_MAX = 150        # au-dela, le titre d'une page est coupe
CROSSREF_MAIL = ""          # facultatif : une adresse pour le "polite pool"

UA = "Mozilla/5.0 (compatible; VeilleScientifique/1.0; +https://github.com/ovoiz/Ma-veille-scientifique)"
DOI_RE = re.compile(r"10\.\d{4,9}/[^\s\"'<>&\]\)]+")
WEAK_ABS_RE = re.compile(r"^(publication date|source\s*:)", re.I)
ABS_LEAD_RE = re.compile(r"^(abstract|r[ée]sum[ée]|highlights?)\s*[:.]?\s*", re.I)
HEAD_RE = re.compile(r"<h[1-6][^>]*>(.*?)</h[1-6]>", re.I | re.S)
BLOC_RE = re.compile(r"</(?:h[1-6]|p|div|span|strong|b|em)>|<br\s*/?>", re.I)
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


def now_iso():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def parse_iso(s):
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def clean_text(raw):
    """Retire le HTML, normalise les espaces, coupe si trop long."""
    if not raw:
        return ""
    txt = WS_RE.sub(" ", html.unescape(TAG_RE.sub(" ", raw))).strip()
    if len(txt) < 40 or txt.lower().startswith("http"):
        return ""
    return txt[:1200] + ("\u2026" if len(txt) > 1200 else "")


def extract_doi(*chunks):
    for chunk in chunks:
        if not chunk:
            continue
        m = DOI_RE.search(chunk)
        if m:
            return m.group(0).rstrip(".,;:)>]")
    return None


def entry_date(entry):
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        tm = entry.get(key)
        if tm:
            try:
                return dt.datetime(*tm[:6], tzinfo=dt.timezone.utc).isoformat()
            except (TypeError, ValueError):
                pass
    return None


def fetch_feed(name, url, kind):
    """Recupere un flux et renvoie une liste d'items normalises."""
    try:
        resp = requests.get(url, timeout=25, headers={"User-Agent": UA})
        resp.raise_for_status()
    except Exception as exc:                      # noqa: BLE001
        print(f"  !! {name} : {type(exc).__name__} {exc}", file=sys.stderr)
        return []

    parsed = feedparser.parse(resp.content)
    if not parsed.entries:
        print(f"  !! {name} : flux vide ou illisible", file=sys.stderr)
        return []

    items = []
    for entry in parsed.entries:
        link = (entry.get("link") or entry.get("id") or "").strip()
        if not link:
            continue

        summary = entry.get("summary", "")
        if entry.get("content"):
            summary = summary + " " + entry["content"][0].get("value", "")

        items.append({
            "title": WS_RE.sub(
                " ", html.unescape(TAG_RE.sub(" ", entry.get("title", "(sans titre)")))
            ).strip(),
            "link": link,
            "date": entry_date(entry),
            "source": name,
            "kind": kind,
            "abstract": clean_text(summary),
            "doi": extract_doi(link, summary, entry.get("dc_identifier", "")),
        })

    print(f"  {name} : {len(items)} items")
    return items


def plain(raw):
    """HTML -> texte simple, entites comprises."""
    return WS_RE.sub(" ", html.unescape(TAG_RE.sub(" ", raw or ""))).strip()


def split_label(inner):
    """Separe le titre du chapo dans le contenu d'un lien d'article.

    Sur certaines pages (EurekAlert), le lien enveloppe a la fois le titre
    et le resume. On prend le titre dans la balise de titrage quand il y en
    a une, sinon on coupe au mot pres ; le reste devient le resume.
    """
    head = HEAD_RE.search(inner)
    if head:
        titre = plain(head.group(1))
        reste = plain(HEAD_RE.sub(" ", inner))
    else:
        # Pas de balise de titrage : on coupe a la premiere frontiere de bloc,
        # qui separe presque toujours le titre du chapo.
        titre, reste = plain(inner), ""
        coupe = BLOC_RE.search(inner)
        while coupe:
            t, r = plain(inner[:coupe.start()]), plain(inner[coupe.end():])
            if 20 <= len(t) <= PAGE_TITLE_MAX and r:
                titre, reste = t, r
                break
            coupe = BLOC_RE.search(inner, coupe.end())

    if len(titre) > PAGE_TITLE_MAX:
        coupe = titre.rfind(" ", 0, PAGE_TITLE_MAX)
        if coupe < 40:
            coupe = PAGE_TITLE_MAX
        reste = (titre[coupe:].strip() + " " + reste).strip()
        titre = titre[:coupe].rstrip(" .,;:—-") + "\u2026"
    return titre, clean_text(reste)


def fetch_page(name, url, kind, pattern):
    """Extrait les liens d'articles d'une page HTML (sources sans flux RSS)."""
    try:
        resp = requests.get(url, timeout=25, headers={"User-Agent": UA})
        resp.raise_for_status()
    except Exception as exc:                      # noqa: BLE001
        print(f"  !! {name} : {type(exc).__name__} {exc}", file=sys.stderr)
        return []

    try:
        link_re = re.compile(pattern, re.I | re.S)
    except re.error as exc:
        print(f"  !! {name} : motif invalide ({exc})", file=sys.stderr)
        return []

    origin = "/".join(url.split("/")[:3])
    items, seen = [], set()

    for m in link_re.finditer(resp.text):
        href = m.group(1).strip()
        label, chapo = split_label(m.group(2))
        if not href or len(label) < 15:
            continue
        link = href if href.startswith("http") else origin + href
        if link in seen:
            continue
        seen.add(link)
        items.append({
            "title": label,
            "link": link,
            "date": None,
            "source": name,
            "kind": kind,
            "abstract": chapo,
            "doi": None,
        })

    if not items:
        print(f"  !! {name} : aucun lien reconnu", file=sys.stderr)
    else:
        print(f"  {name} : {len(items)} items")
    return items


def ingest(store, items, stamp):
    """Fusionne des items dans l'historique. Renvoie le nombre de nouveautes."""
    new = 0
    for item in items:
        known = store.get(item["link"])
        if known:
            # On rafraichit les metadonnees, on garde alt/first_seen
            known.update({
                k: item[k] for k in
                ("title", "date", "source", "kind", "abstract")
                if item.get(k)
            })
            if item.get("doi") and not known.get("doi"):
                known["doi"] = item["doi"]
        else:
            item["first_seen"] = stamp
            item["alt"] = None
            store[item["link"]] = item
            new += 1
    return new


def norm_doi(doi):
    """Nettoie un DOI : minuscules, sans parametres ni ponctuation finale."""
    if not doi:
        return ""
    return re.split(r"[?#]", doi.strip().lower())[0].rstrip(".,;:)")


def weak_abstract(item):
    """Le resume de cet article est-il absent ou inutilisable ?"""
    a = (item.get("abstract") or "").strip()
    if not a or WEAK_ABS_RE.match(a):
        return True
    return len(a) < ABS_MIN_LEN


def _flat(s):
    """Titre reduit a l'essentiel, pour comparer deux libelles."""
    return WS_RE.sub(" ", re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower())).strip()


def crossref_doi_by_title(title, journal):
    """Retrouve le DOI d'un article a partir de son titre. None si doute.

    Les flux ScienceDirect ne portent aucun DOI : sans lui, ni lien DOI ni
    suivi Altmetric. Crossref sait le retrouver, a condition de verifier
    que le titre trouve est bien le meme — sinon on prefere ne rien mettre.
    """
    params = {"query.bibliographic": title, "rows": 5,
              "select": "DOI,title,container-title"}
    if CROSSREF_MAIL:
        params["mailto"] = CROSSREF_MAIL
    try:
        r = requests.get("https://api.crossref.org/works", timeout=20,
                         headers={"User-Agent": UA}, params=params)
    except Exception:                             # noqa: BLE001
        return None
    if r.status_code != 200:
        return None
    try:
        found = (r.json().get("message") or {}).get("items") or []
    except ValueError:
        return None

    want, want_j = _flat(title), _flat(journal)
    for it in found:
        got = _flat((it.get("title") or [""])[0])
        if not got:
            continue
        if difflib.SequenceMatcher(None, want, got).ratio() < DOI_MIN_RATIO:
            continue
        if want_j:
            revues = [_flat(c) for c in (it.get("container-title") or [])]
            if revues and not any(want_j in c or c in want_j for c in revues):
                continue
        return it.get("DOI")
    return None


def crossref_abstract(doi):
    """Va chercher le resume depose chez Crossref. None si absent."""
    url = "https://api.crossref.org/works/" + requests.utils.quote(doi, safe="")
    params = {"mailto": CROSSREF_MAIL} if CROSSREF_MAIL else None
    try:
        r = requests.get(url, timeout=20, headers={"User-Agent": UA}, params=params)
    except Exception:                             # noqa: BLE001
        return None
    if r.status_code != 200:
        return None
    try:
        raw = (r.json().get("message") or {}).get("abstract")
    except ValueError:
        return None
    if not raw:
        return None
    txt = ABS_LEAD_RE.sub("", clean_text(raw))
    return txt or None


def abstracts_from_reprises(items):
    """Pour une fiche de revue sans resume, reprendre celui d'un item media
    portant le meme DOI. Cout : zero appel reseau."""
    best = {}
    for it in items:
        if it.get("kind") != "media":
            continue
        doi = norm_doi(it.get("doi"))
        a = (it.get("abstract") or "").strip()
        if not doi or len(a) < ABS_MIN_LEN:
            continue
        if doi not in best or len(a) > len(best[doi][0]):
            best[doi] = (a, it.get("source") or "")

    filled = 0
    for it in items:
        if it.get("kind") != "journal" or not weak_abstract(it):
            continue
        hit = best.get(norm_doi(it.get("doi")))
        if not hit:
            continue
        it["abstract"] = hit[0]
        it["abs_src"] = "reprise : " + hit[1]
        filled += 1
    return filled


def altmetric(doi):
    """Interroge l'API Altmetric. None si absent ou en erreur."""
    try:
        r = requests.get(
            "https://api.altmetric.com/v1/doi/" + doi,
            timeout=20,
            headers={"User-Agent": UA},
        )
    except Exception:                             # noqa: BLE001
        return None
    if r.status_code != 200:
        return None
    try:
        d = r.json()
    except ValueError:
        return None

    outlets = []
    for story in (d.get("news_stories") or [])[:8]:
        label = story.get("outlet") or story.get("title")
        if label and label not in outlets:
            outlets.append(label)

    return {
        "score": round(float(d.get("score") or 0), 1),
        "outlets": outlets,
        "msm": int(d.get("cited_by_msm_count") or 0),
        "blogs": int(d.get("cited_by_blogs_count") or d.get("cited_by_blog_count") or 0),
        "tweets": int(d.get("cited_by_tweeters_count") or 0),
        "url": d.get("details_url") or "",
        "checked_at": now_iso(),
    }


def needs_altmetric(item, now):
    """Faut-il (re)interroger Altmetric pour cet article ?"""
    if not item.get("doi"):
        return False
    alt = item.get("alt")
    if alt is None:
        return True                               # jamais interroge

    checked = parse_iso(alt.get("checked_at"))
    if checked is None:
        return True
    if (now - checked).total_seconds() < ALT_RECHECK_HOURS * 3600:
        return False

    # On ne rafraichit que les articles encore recents : au-dela, la
    # couverture mediatique ne bouge quasiment plus.
    ref = parse_iso(item.get("date")) or parse_iso(item.get("first_seen"))
    if ref is None:
        return False
    return (now - ref).days <= ALT_FRESH_DAYS


def main():
    now = dt.datetime.now(dt.timezone.utc)
    stamp = now_iso()

    sources = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))

    # --- 1. Charger l'historique existant -----------------------------
    store = {}
    if OUT_FILE.exists():
        try:
            previous = json.loads(OUT_FILE.read_text(encoding="utf-8"))
            for item in previous.get("items", []):
                store[item["link"]] = item
        except (ValueError, KeyError):
            print("!! feed.json illisible, on repart de zero", file=sys.stderr)
    print(f"Historique existant : {len(store)} articles")

    # --- 2. Relever tous les flux -------------------------------------
    added = 0
    for kind in ("journal", "media"):
        print(f"\n[{kind}]")
        for src in sources.get(kind, []):
            added += ingest(store, fetch_feed(src["name"], src["url"], kind), stamp)
            time.sleep(0.3)

    # Sources sans flux RSS, lues directement sur leur page HTML
    if sources.get("page"):
        print("\n[page]")
        for src in sources["page"]:
            added += ingest(store, fetch_page(
                src["name"], src["url"],
                src.get("kind", "media"), src["link_pattern"]), stamp)
            time.sleep(0.3)
    print(f"\nNouveaux articles : {added}")

    # --- 3. Elaguer ----------------------------------------------------
    cutoff = now - dt.timedelta(days=RETENTION_DAYS)

    def sort_key(item):
        ref = parse_iso(item.get("date")) or parse_iso(item.get("first_seen"))
        return ref or dt.datetime.min.replace(tzinfo=dt.timezone.utc)

    items = [
        it for it in store.values()
        if (parse_iso(it.get("date")) or parse_iso(it.get("first_seen")) or now) >= cutoff
    ]
    items.sort(key=sort_key, reverse=True)
    items = items[:MAX_ITEMS]
    print(f"Apres elagage : {len(items)} articles")

    # --- 4. DOI manquants (flux ScienceDirect) ---------------------------
    doi_calls, doi_found = 0, 0
    for item in items:
        if doi_calls >= DOI_MAX_CALLS:
            break
        if item.get("kind") != "journal" or item.get("doi") or item.get("doi_tried"):
            continue
        if len(item.get("title") or "") < 25:
            continue
        doi = crossref_doi_by_title(item["title"], item.get("source"))
        item["doi_tried"] = True
        doi_calls += 1
        if doi:
            item["doi"] = doi
            doi_found += 1
        time.sleep(ABS_PAUSE)
    print(f"DOI retrouves : {doi_found} / {doi_calls} recherches")

    # --- 5. Resumes manquants -------------------------------------------
    filled = abstracts_from_reprises(items)
    cr_calls = 0
    for item in items:
        if cr_calls >= ABS_MAX_CALLS:
            break
        if item.get("kind") != "journal" or item.get("abs_tried"):
            continue
        if not item.get("doi") or not weak_abstract(item):
            continue
        txt = crossref_abstract(norm_doi(item["doi"]))
        item["abs_tried"] = True
        cr_calls += 1
        if txt:
            item["abstract"] = txt
            item["abs_src"] = "Crossref"
            filled += 1
        time.sleep(ABS_PAUSE)
    print(f"Resumes recuperes : {filled} (dont {cr_calls} interrogations Crossref)")

    # --- 6. Altmetric ---------------------------------------------------
    calls = 0
    for item in items:
        if calls >= ALT_MAX_CALLS:
            break
        if not needs_altmetric(item, now):
            continue
        data = altmetric(item["doi"])
        calls += 1
        if data:
            item["alt"] = data
        elif item.get("alt") is None:
            # Marquer comme verifie pour ne pas reinterroger en boucle
            item["alt"] = {"score": 0, "outlets": [], "msm": 0, "blogs": 0,
                           "tweets": 0, "url": "", "checked_at": stamp}
        time.sleep(ALT_PAUSE)
    print(f"Appels Altmetric : {calls}")

    # --- 7. Ecrire -------------------------------------------------------
    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": stamp,
        "counts": {
            "total": len(items),
            "journal": sum(1 for i in items if i["kind"] == "journal"),
            "media": sum(1 for i in items if i["kind"] == "media"),
            "new_this_run": added,
        },
        "items": items,
    }
    OUT_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    print(f"Ecrit : {OUT_FILE} ({OUT_FILE.stat().st_size // 1024} Ko)")


if __name__ == "__main__":
    main()
