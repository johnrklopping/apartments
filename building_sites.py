"""Reads apartment buildings' own websites.

1. Candidates: named buildings from OpenStreetMap (data/buildings.json), building
   names seen on Zillow, plus anything listed by hand in data/building_sites.json.
2. Discovery: buildings without a known website get likely domains tried
   (thehendreyslc.com, livethehendrey.com, ...). A domain counts only if the page
   mentions Salt Lake / Utah and the building's name. Results are cached.
3. Scrape: each site's home page plus its floor plan / availability pages are read for
   schema.org JSON-LD unit data (price, beds, baths, sq ft), the format most leasing
   site platforms publish. Floor plans with a price become listings.
A per-site report goes to data/building_sites_report.json so gaps can be fixed.
"""
import json
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

HERE = Path(__file__).resolve().parent
SITES_FILE = HERE / "data" / "building_sites.json"
REPORT_FILE = HERE / "data" / "building_sites_report.json"
DEBUG_DIR = HERE / "data" / "debug_sites"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# Sites that are not a single building's leasing site.
SKIP_HOSTS = re.compile(
    r"haslcutah|chsutah|housingconnect|unphc|realcapital|utahcfa|legacyretire|"
    r"zillow|apartments\.com|facebook|instagram|google|yelp|wikipedia|cityhomecollective|"
    r"summithousinggroup|deanzaproperties", re.I)

GENERIC_TITLES = re.compile(
    r"^(apartment|townhouse|house|condo|unit)s? for rent$|^for rent$|^\d|, ut\b|^building [a-z]$",
    re.I)
NAME_NOISE = re.compile(
    r"\b(the|apartments?|apartment homes|apts|townhomes?|town homes|residences|"
    r"condominiums?|condos?|lofts?|flats|homes|living|at|on|of|and|by)\b", re.I)
NOT_RENTAL = re.compile(r"condo|senior|retire|manor|high rise|villa apartments|plaza", re.I)

PLATFORM_SIGNS = {
    "rentcafe": r"rentcafe|securecafe|yardi",
    "entrata": r"entrata",
    "realpage": r"realpage|onesite|marketapts",
    "sightmap": r"sightmap\.com",
    "engrain": r"engrain",
    "g5": r"g5-cms|g5marketingcloud|g5search",
    "rentpress": r"rentpress|30lines",
    "appfolio": r"appfolio",
    "knock": r"knockcrm|knck\.io",
    "funnel": r"funnelleasing|nestio",
    "squarespace": r"squarespace",
    "wix": r"wix\.com|wixstatic",
    "wordpress": r"wp-content",
}
FLOORPLAN_LINK = re.compile(r"floor-?plans?|availab|/units|apartments/?$|pricing|plans", re.I)
UNIT_TYPES = {"apartment", "floorplan", "accommodation", "singlefamilyresidence",
              "house", "room", "suite", "residence"}


def now():
    return datetime.now(timezone.utc)


def log(m):
    print(m, flush=True)


def slugify(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def core_name(name):
    c = NAME_NOISE.sub(" ", name.replace("&", " and ").replace("@", " "))
    return re.sub(r"\s+", " ", c).strip()


def candidate_domains(name):
    c = slugify(core_name(name))
    full = slugify(name.replace("&", "and"))
    if len(c) < 3:
        return []
    bases = {c, full}
    out = []
    for b in bases:
        for pat in ("the{b}slc.com", "{b}slc.com", "{b}saltlake.com", "the{b}saltlake.com",
                    "{b}apartments.com", "{b}apts.com", "liveat{b}.com", "liveatthe{b}.com",
                    "live{b}.com", "livethe{b}.com", "{b}isyourhome.com", "{b}utah.com",
                    "the{b}.com", "{b}.com"):
            d = pat.format(b=b)
            if "thethe" in d:
                continue
            out.append("https://www." + d + "/")
    return list(dict.fromkeys(out))


def dist_mi(a, b, c, d):
    return math.hypot((a - c) * 69.0, (b - d) * 69.0 * math.cos(math.radians(a)))


class Site:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9",
                               "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})

    def get(self, url, timeout=15):
        try:
            r = self.s.get(url, timeout=timeout, allow_redirects=True)
            if r.status_code >= 400 or "html" not in r.headers.get("content-type", "html"):
                return None, None
            return r.text, r.url
        except requests.RequestException:
            return None, None


# ------------------------------------------------------------------ candidates

def load_sites():
    if SITES_FILE.exists():
        return json.loads(SITES_FILE.read_text())
    return {"sites": {}}


def save_sites(db):
    SITES_FILE.write_text(json.dumps(db, indent=1, sort_keys=True))


def gather_candidates(db, buildings, listings, anchor, radius):
    """Add every named building within radius to the site db (keyed by slug)."""
    sites = db.setdefault("sites", {})
    a_lat, a_lng = anchor["lat"], anchor["lng"]

    def add(name, lat, lng, url=None, origin=""):
        if not name or GENERIC_TITLES.search(name.strip()):
            return
        if lat is None or dist_mi(a_lat, a_lng, lat, lng) > radius:
            return
        key = slugify(name)
        if len(key) < 3:
            return
        s = sites.setdefault(key, {"name": name, "lat": lat, "lng": lng, "origins": []})
        if origin and origin not in s["origins"]:
            s["origins"].append(origin)
        if url and not s.get("url") and not s.get("manual_url"):
            if not url.startswith("http"):
                url = "https://" + url
            if not SKIP_HOSTS.search(url):
                s["url"] = url
                s["url_from"] = origin

    for b in buildings:
        add(b.get("name"), b.get("lat"), b.get("lng"), b.get("website"), "osm")
    for l in listings:
        if l.get("source") == "zillow" and l.get("active", True):
            add(l.get("title"), l.get("lat"), l.get("lng"), None, "zillow")
    return sites


def page_matches(html, name):
    if not html:
        return False
    text = BeautifulSoup(html[:400000], "html.parser").get_text(" ").lower()
    if not re.search(r"salt lake|\bslc\b|utah|\but\b 84", text):
        return False
    core = core_name(name).lower()
    words = [w for w in re.findall(r"[a-z0-9]+", core) if len(w) > 1]
    if not words:
        return False
    flat = re.sub(r"[^a-z0-9]", "", text)
    return all(w in text or w in flat for w in words)


def discover(db, max_names=400, recheck_days=30):
    """Try likely domains for buildings with no known website."""
    sites = db["sites"]
    cutoff = (now() - timedelta(days=recheck_days)).isoformat()
    todo = [k for k, s in sites.items()
            if not s.get("url") and not s.get("manual_url") and not NOT_RENTAL.search(s["name"])
            and (s.get("discover_checked") or "") < cutoff][:max_names]
    if not todo:
        return
    log(f"[sites] discovering websites for {len(todo)} buildings")
    w = Site()

    def probe(key):
        name = sites[key]["name"]
        for url in candidate_domains(name):
            html, final = w.get(url, timeout=8)
            if html and page_matches(html, name) and not SKIP_HOSTS.search(final or ""):
                return key, final
        return key, None

    with ThreadPoolExecutor(max_workers=24) as ex:
        for key, url in ex.map(probe, todo):
            sites[key]["discover_checked"] = now().isoformat()
            if url:
                sites[key]["url"] = url
                sites[key]["url_from"] = "guess"
                log(f"  found {sites[key]['name']}: {url}")


# ------------------------------------------------------------------ scraping

def walk(node):
    if isinstance(node, list):
        for n in node:
            yield from walk(n)
    elif isinstance(node, dict):
        yield node
        for v in node.values():
            if isinstance(v, (dict, list)):
                yield from walk(v)


def types(n):
    t = n.get("@type", [])
    t = t if isinstance(t, list) else [t]
    return {str(x).lower() for x in t}


def to_num(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, dict):
        return to_num(v.get("value"))
    m = re.search(r"\d[\d,]*\.?\d*", str(v))
    return float(m.group(0).replace(",", "")) if m else None


def offer_price(o):
    if isinstance(o, list):
        ps = [offer_price(x) for x in o]
        ps = [p for p in ps if p]
        return min(ps) if ps else None
    if not isinstance(o, dict):
        return None
    p = to_num(o.get("price")) or to_num(o.get("lowPrice"))
    if p is None and isinstance(o.get("priceSpecification"), dict):
        p = to_num(o["priceSpecification"].get("price")) or to_num(o["priceSpecification"].get("minPrice"))
    return p if p and 300 <= p <= 20000 else None


def parse_jsonld(html):
    """Return (building_info, units). units: dicts with name, price, beds, baths, sqft, url."""
    soup = BeautifulSoup(html, "html.parser")
    info, units = {}, []
    for s in soup.select('script[type="application/ld+json"]'):
        raw = s.string or s.get_text() or ""
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            try:
                data = json.loads(re.sub(r"[\x00-\x1f]", " ", raw))
            except json.JSONDecodeError:
                continue
        for n in walk(data):
            geo = n.get("geo")
            if isinstance(geo, dict) and geo.get("latitude") and "lat" not in info:
                try:
                    info["lat"], info["lng"] = float(geo["latitude"]), float(geo["longitude"])
                except (TypeError, ValueError):
                    pass
            addr = n.get("address")
            if isinstance(addr, dict) and addr.get("streetAddress") and "address" not in info:
                info["address"] = ", ".join(filter(None, [addr.get("streetAddress"),
                                                          addr.get("addressLocality"),
                                                          addr.get("addressRegion"),
                                                          addr.get("postalCode")]))
            if "petsAllowed" in n and "pets" not in info:
                info["pets"] = str(n.get("petsAllowed"))
            if not (types(n) & UNIT_TYPES):
                continue
            price = offer_price(n.get("offers"))
            if not price:
                continue
            beds = to_num(n.get("numberOfBedrooms"))
            if beds is None:
                rooms = to_num(n.get("numberOfRooms"))
                beds = rooms
            units.append({
                "name": str(n.get("name") or "").strip(),
                "price": price,
                "beds": beds,
                "baths": to_num(n.get("numberOfBathroomsTotal")) or to_num(n.get("numberOfFullBathrooms")),
                "sqft": to_num(n.get("floorSize")),
                "url": n.get("url") if isinstance(n.get("url"), str) else None,
                "avail": str((n.get("offers") or {}).get("availability", "")) if isinstance(n.get("offers"), dict) else "",
            })
    return info, units


def platforms(html):
    return sorted(k for k, pat in PLATFORM_SIGNS.items() if re.search(pat, html, re.I))


def floorplan_links(html, base):
    soup = BeautifulSoup(html, "html.parser")
    host = urlparse(base).netloc.replace("www.", "")
    out = []
    for a in soup.select("a[href]"):
        href = urljoin(base, a["href"].strip())
        p = urlparse(href)
        if p.scheme not in ("http", "https") or p.netloc.replace("www.", "") != host:
            continue
        label = a.get_text(" ", strip=True)
        if FLOORPLAN_LINK.search(p.path) or re.search(r"floor ?plans?|availab|pricing", label, re.I):
            u = href.split("#")[0]
            if u not in out and u.rstrip("/") != base.rstrip("/"):
                out.append(u)
    return out[:4]


SECRET_RE = re.compile(r"\b(?:pk|sk|tk)\.[A-Za-z0-9._-]{20,}|AIza[0-9A-Za-z_-]{30,}|[A-Za-z0-9_-]{32,}")


def page_clues(url, html):
    """Small, scrubbed summary of a page with no unit data, used to add new readers."""
    soup = BeautifulSoup(html, "html.parser")
    strip = lambda u: SECRET_RE.sub("…", (u or "").split("?")[0])[:160]
    text = re.sub(r"\s+", " ", soup.get_text(" "))
    prices = re.findall(r"[^$]{0,60}\$\s?\d,?\d{3}[^$]{0,40}", text)[:8]
    return {
        "url": strip(url),
        "iframes": [strip(f.get("src")) for f in soup.select("iframe[src]")][:8],
        "scripts": sorted({strip(x.get("src")) for x in soup.select("script[src]")})[:25],
        "jsonld_types": sorted({str(t) for sc in soup.select('script[type="application/ld+json"]')
                                for t in re.findall(r'"@type"\s*:\s*"([^"]+)"', sc.get_text())})[:15],
        "price_snippets": [SECRET_RE.sub("…", p) for p in prices],
    }


def scrape_site(w, key, s, debug=False):
    rep = {"name": s["name"], "url": s.get("manual_url") or s.get("url"), "units": 0, "pages": []}
    url = rep["url"]
    html, final = w.get(url)
    if not html:
        rep["error"] = "unreachable"
        return rep, []
    pages = [(final, html)]
    for link in floorplan_links(html, final):
        h, f2 = w.get(link)
        if h:
            pages.append((f2, h))
        time.sleep(0.5)
    info, units, plats = {}, [], set()
    for purl, h in pages:
        i, u = parse_jsonld(h)
        for k, v in i.items():
            info.setdefault(k, v)
        for x in u:
            x.setdefault("page", purl)
        units += u
        plats.update(platforms(h))
        rep["pages"].append(purl)
    rep["platforms"] = sorted(plats)
    # one entry per floor plan (dedupe across pages)
    seen, uniq = set(), []
    for u in units:
        k = (u["name"].lower(), u["price"], u["beds"])
        if k not in seen:
            seen.add(k)
            uniq.append(u)
    rep["units"] = len(uniq)
    if debug and not uniq:
        rep["clues"] = [page_clues(purl, h) for purl, h in pages[:3]]
    s["platforms"] = rep["platforms"]
    s["last_scraped"] = now().isoformat()
    s["last_units"] = len(uniq)
    return rep, [(info, u) for u in uniq]


def run(cfg, anchor, buildings, listings, blank_listing, listing_id):
    db = load_sites()
    radius = cfg.get("radius_miles", 3.5)
    max_price = cfg.get("max_price", 100000)
    gather_candidates(db, buildings, listings, anchor, radius)
    for key, extra in (cfg.get("manual") or {}).items():
        db["sites"].setdefault(key, {"name": extra.get("name", key), "origins": ["manual"]})
        db["sites"][key].update({k: v for k, v in extra.items() if k != "name"})
    if cfg.get("discover", True):
        discover(db, cfg.get("discover_per_run", 400))
    save_sites(db)

    w = Site()
    todo = [(k, s) for k, s in db["sites"].items() if (s.get("manual_url") or s.get("url"))]
    log(f"[sites] reading {len(todo)} building websites")
    report, out = [], []

    def job(ks):
        return scrape_site(w, ks[0], ks[1], cfg.get("debug", False))

    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(job, todo))
    for (key, s), (rep, units) in zip(todo, results):
        report.append(rep)
        for info, u in units:
            lat = info.get("lat") or s.get("lat")
            lng = info.get("lng") or s.get("lng")
            if lat is None or dist_mi(anchor["lat"], anchor["lng"], lat, lng) > radius + 0.5:
                continue
            if u["price"] > max_price:
                continue
            page = u.get("url") or u.get("page") or rep["url"]
            if page and not page.startswith("http"):
                page = urljoin(u.get("page") or rep["url"], page)
            L = blank_listing("site", page)
            L["id"] = listing_id("site", f"{key}|{u['name']}|{u['beds']}|{u['sqft']}")
            plan = u["name"] or (f"{int(u['beds'])} bed" if u["beds"] else "Studio")
            L["title"] = f"{s['name']} · {plan}"
            L["building"] = s["name"]
            L["price"] = u["price"]
            L["beds"] = u["beds"]
            L["baths"] = u["baths"]
            L["sqft"] = u["sqft"]
            L["address"] = info.get("address", "")
            L["lat"], L["lng"] = lat, lng
            pets = info.get("pets", "")
            if re.search(r"dog", pets, re.I):
                L["dogs"] = True
            L["description"] = (f"From the building's own website ({urlparse(rep['url']).netloc}). "
                                f"Floor plan {plan}. " + re.sub(r"<[^>]+>", " ", pets)).strip()
            out.append(L)
    report.sort(key=lambda r: (-r["units"], r["name"]))
    REPORT_FILE.write_text(json.dumps({"run": now().isoformat(), "sites": report}, indent=1))
    save_sites(db)
    log(f"[sites] {sum(1 for r in report if r['units'])} sites with unit data, {len(out)} listings")
    return out
