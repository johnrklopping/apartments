#!/usr/bin/env python3
"""
Apartment Mapper
Scrape rental listings, geocode them, and build a filterable Google Map.

Usage:
  export GOOGLE_MAPS_API_KEY=your_key
  python scrape.py                 # scrape + build map
  python scrape.py --build-only    # rebuild map from saved data, no scraping
  python scrape.py --limit 20      # quick test run
"""
import argparse
import hashlib
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode, urljoin

import requests
from bs4 import BeautifulSoup

HERE = Path(__file__).resolve().parent
DATA_DIR = HERE / "data"
LISTINGS_FILE = DATA_DIR / "listings.json"
GEOCODE_CACHE = DATA_DIR / "geocode_cache.json"
TEMPLATE = HERE / "map_template.html"
OUTPUT = HERE / "apartments_map.html"

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

# Phrases that usually mean breed or weight limits on dogs.
RESTRICTION_RE = re.compile(
    r"breed restrict|restricted breed|breed limit|aggressive breed|"
    r"weight (limit|restriction)|"
    r"(under|max(imum)?|up to|less than|no more than)\s*\d{2,3}\s*(lb|lbs|pound)|"
    r"\d{2,3}\s*(lb|lbs|pound)s?\s*(limit|max|or less|and under)|"
    r"no (pit|large dogs|big dogs)|small dogs only|small pets only",
    re.I,
)
# Phrases that say the opposite ("no breed restrictions"), removed before matching.
NO_RESTRICTION_RE = re.compile(
    r"\b(no|without|zero|free of)\s+(dog\s+)?(breed|weight|size)\s*(or\s+(breed|weight|size)\s*)?"
    r"(restrictions?|limits?|limitations?)",
    re.I,
)


# Vintage / character detection: (pattern, weight, label)
CHARACTER_SIGNALS = [
    (r"\bvintage\b", 2, "Vintage"),
    (r"\bhistoric(al)?\b(?! site)", 2, "Historic"),
    (r"\bpre-?war\b", 2, "Pre-war"),
    (r"\bcraftsman\b", 2, "Craftsman"),
    (r"\bbungalow\b", 2, "Bungalow"),
    (r"\bvictorian\b", 2, "Victorian"),
    (r"\btudor\b", 2, "Tudor"),
    (r"\bart deco\b", 2, "Art deco"),
    (r"\bmid-?century\b", 2, "Mid-century"),
    (r"\bexposed brick\b|\bbrick walls?\b", 2, "Exposed brick"),
    (r"\bclaw-?foot\b", 2, "Clawfoot tub"),
    (r"\bstained glass\b", 2, "Stained glass"),
    (r"\bcarriage house\b|\bmansion\b|\bbrownstone\b", 2, "Old house"),
    (r"\b(original|old-growth|refinished) (hard)?wood\b", 2, "Original wood floors"),
    (r"\bconverted\b|\bconversion\b", 1, "Conversion"),
    (r"\blofts?\b", 1, "Loft"),
    (r"\bhardwood floors?\b(?!\*)", 0.5, "Hardwood"),
    (r"\bhigh ceilings?\b|\btall ceilings?\b", 0.5, "High ceilings"),
    (r"\bcrown mo(u)?lding\b|\bwainscot", 1, "Moldings"),
    (r"\bbuilt-?ins?\b", 1, "Built-ins"),
    (r"\bwood[- ]burning fireplace\b", 1, "Wood fireplace"),
    (r"\bradiators?\b", 1, "Radiators"),
    (r"\bcharm(ing)?\b|\bcharacter\b", 0.5, "Charm"),
    (r"\bquirky\b|\bone[- ]of[- ]a[- ]kind\b", 1, "Unique"),
    (r"\bavenues\b", 1, "Avenues"),
]
NEGATIVE_SIGNALS = r"brand[- ]new (build|construction|community|apartments)|new construction|newly built|opened just|luxury apartment homes"
YEAR_RE = re.compile(r"(?:built(?: in)?|circa|c\.|est\.?|constructed(?: in)?)\s*(1[89]\d\d)", re.I)


def character_info(text):
    """Score how 'vintage / character' a listing reads. Returns (is_vintage, year_built, labels)."""
    text = text or ""
    score, labels = 0, []
    m = YEAR_RE.search(text)
    year = int(m.group(1)) if m else None
    if year and year < 1960:
        score += 3
        labels.append(f"Built {year}")
    for pat, w, label in CHARACTER_SIGNALS:
        if re.search(pat, text, re.I) and label not in labels:
            score += w
            labels.append(label)
    if re.search(NEGATIVE_SIGNALS, text, re.I):
        score -= 2
    return score >= 2, year, labels[:6]


# "Like The Swallow": small historic building in the central neighborhoods, original details, dog friendly.
SW_DETAILS = [(r"\bhardwood", "hardwood"), (r"wood ?trim|woodwork|crown mo", "wood trim"), (r"\bfireplace", "fireplace"),
              (r"\bbalcon", "balcony"), (r"high ceilings?|tall ceilings?", "high ceilings"), (r"built-?ins?\b", "built-ins"),
              (r"\bbrick\b", "brick"), (r"claw-?foot", "clawfoot tub"), (r"\bradiators?\b", "radiators"),
              (r"\boriginal\b", "original details"), (r"\bporch\b", "porch"), (r"bay window", "bay window")]
SW_BIG = r"\b(swimming pool|heated pool|pool|clubhouse|fitness center|resort[- ]style|business center|sports? court|tennis court|dog park|rooftop|elevator|parking garage|luxury)\b"
SW_NEW = r"brand[- ]new|new construction|newly built|opened (just|in 20)"


def swallow_info(l):
    txt = " ".join([l.get("title") or "", l.get("description") or "", l.get("address") or ""])
    vintage, yb, _ = character_info(txt)
    score, why = 0, []
    if yb and yb < 1950:
        score += 3; why.append(f"built {yb}")
    elif vintage:
        score += 3; why.append("vintage")
    if re.search(r"\bhistoric", txt, re.I) and not re.search(r"historic(al)? site", txt, re.I):
        score += 1; why.append("historic")
    det = [n for p, n in SW_DETAILS if re.search(p, txt, re.I)][:4]
    score += len(det); why += det
    lat, lng = l.get("lat"), l.get("lng")
    if lat and 40.735 <= lat <= 40.785 and -111.895 <= lng <= -111.83:
        score += 2; why.append("central neighborhood")
    elif lat and 40.715 <= lat <= 40.735 and -111.885 <= lng <= -111.835:
        score += 1
    addr = l.get("address") or ""
    if ("," in addr and not re.match(r"^\d", addr.split(",")[0])) or re.search(
            r"\b(apartments?|manor|arms|court|hall|terrace)\b", l.get("title") or "", re.I):
        score += 1; why.append("named building")
    if l.get("dogs") is True:
        score += 1
    elif l.get("dogs") is False:
        score -= 2
    if re.search(SW_BIG, txt, re.I):
        score -= 3
    if re.search(SW_NEW, txt, re.I):
        score -= 3
    return score >= 6, why


def amenities_info(text):
    """carpet (bool), ac ('central' / 'other' / None), dishwasher (True / False / None) from listing text."""
    t = (text or "").lower()
    carpet = bool(re.search(r"\bcarpet(s|ed|ing)?\b", t)) and not re.search(r"\b(no|without|zero) carpet|carpet[- ]free", t)
    if re.search(r"central (air|a/?c|cooling|heat(ing)? (and|&) air)|\bcentral ac\b|forced air (heat(ing)? )?(and|&) (a/?c|air)|ducted a/?c|\bhvac\b", t):
        ac = "central"
    elif re.search(r"window (a/?c|unit|air|cooler)s?|wall[- ](mounted )?(a/?c|unit|air)|swamp cooler|evaporative cool|portable a/?c|"
                   r"no (a/?c|air conditioning|central air)|mini[- ]?split|ductless", t):
        ac = "other"
    else:
        ac = None
    if re.search(r"\b(no|without (a )?)dish ?washer", t):
        dw = False
    elif re.search(r"dish ?washer", t):
        dw = True
    else:
        dw = None
    return carpet, ac, dw


def has_pet_restriction(text):
    return bool(RESTRICTION_RE.search(NO_RESTRICTION_RE.sub(" ", text or "")))


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- http

class Fetcher:
    def __init__(self, delay_range):
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": UA,
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        })
        self.delay = delay_range

    def get(self, url, params=None):
        time.sleep(random.uniform(*self.delay))
        for attempt in range(3):
            try:
                r = self.s.get(url, params=params, timeout=25)
                if r.status_code in (429, 503):
                    wait = 10 * (attempt + 1)
                    log(f"  rate limited ({r.status_code}), waiting {wait}s")
                    time.sleep(wait)
                    continue
                r.raise_for_status()
                return r.text
            except requests.RequestException as e:
                log(f"  fetch failed ({e}), attempt {attempt + 1}/3")
                time.sleep(3)
        return None


# ---------------------------------------------------------------- parsing helpers

def money(text):
    if text is None:
        return None
    m = re.search(r"\$?\s*([\d,]{3,})", str(text))
    if not m:
        return None
    try:
        v = int(m.group(1).replace(",", ""))
        return v if 100 <= v <= 50000 else None
    except ValueError:
        return None


def num(text):
    if text is None:
        return None
    m = re.search(r"[\d.]+", str(text))
    try:
        return float(m.group(0)) if m else None
    except ValueError:
        return None


def listing_id(source, url):
    return source + ":" + hashlib.md5(url.encode()).hexdigest()[:12]


def blank_listing(source, url):
    return {
        "id": listing_id(source, url),
        "source": source,
        "url": url,
        "title": "",
        "price": None,
        "beds": None,
        "baths": None,
        "sqft": None,
        "address": "",
        "neighborhood": "",
        "lat": None,
        "lng": None,
        "dogs": None,
        "cats": None,
        "pet_restriction": False,
        "images": [],
        "posted": None,
        "description": "",
    }


# ---------------------------------------------------------------- source: Craigslist

class Craigslist:
    name = "craigslist"

    def __init__(self, cfg, fetcher, limit=None):
        self.cfg = cfg
        self.f = fetcher
        self.limit = limit or cfg.get("max_listings", 150)

    def search_urls(self):
        base = f"https://{self.cfg['site']}.craigslist.org/search/apa"
        for q in self.cfg.get("queries") or [""]:
            p = {}
            if self.cfg.get("min_price"):
                p["min_price"] = self.cfg["min_price"]
            if self.cfg.get("max_price"):
                p["max_price"] = self.cfg["max_price"]
            if self.cfg.get("min_bedrooms"):
                p["min_bedrooms"] = self.cfg["min_bedrooms"]
            if self.cfg.get("require_dogs"):
                p["pets_dog"] = 1
            if self.cfg.get("postal") and self.cfg.get("search_distance"):
                p["postal"] = self.cfg["postal"]
                p["search_distance"] = self.cfg["search_distance"]
            if q:
                p["query"] = q
            yield base + ("?" + urlencode(p) if p else "")

    @staticmethod
    def parse_search(html, base_url):
        soup = BeautifulSoup(html, "html.parser")
        out = []
        # Server-rendered (no-JS) results.
        for li in soup.select("li.cl-static-search-result"):
            a = li.find("a", href=True)
            if not a:
                continue
            out.append({
                "url": urljoin(base_url, a["href"]),
                "title": (li.select_one(".title") or a).get_text(" ", strip=True),
                "price": money(li.select_one(".price").get_text() if li.select_one(".price") else None),
                "neighborhood": li.select_one(".location").get_text(" ", strip=True) if li.select_one(".location") else "",
            })
        # Fallback for other layouts.
        if not out:
            for a in soup.select("a.posting-title, a.result-title, a.cl-app-anchor"):
                href = a.get("href")
                if href and "/apa/" in href:
                    out.append({"url": urljoin(base_url, href),
                                "title": a.get_text(" ", strip=True),
                                "price": None, "neighborhood": ""})
        return out

    @staticmethod
    def parse_detail(html, item):
        soup = BeautifulSoup(html, "html.parser")
        L = blank_listing("craigslist", item["url"])
        L["title"] = item.get("title", "")
        L["price"] = item.get("price")
        L["neighborhood"] = (item.get("neighborhood") or "").strip("() ")

        t = soup.select_one("#titletextonly")
        if t:
            L["title"] = t.get_text(" ", strip=True)
        p = soup.select_one(".price")
        if p and money(p.get_text()):
            L["price"] = money(p.get_text())
        hood = soup.select_one(".postingtitletext small")
        if hood and not L["neighborhood"]:
            L["neighborhood"] = hood.get_text(" ", strip=True).strip("() ")

        mp = soup.select_one("#map")
        if mp and mp.get("data-latitude"):
            try:
                L["lat"] = float(mp["data-latitude"])
                L["lng"] = float(mp["data-longitude"])
            except (TypeError, ValueError):
                pass
        addr = soup.select_one(".mapaddress")
        if addr:
            L["address"] = addr.get_text(" ", strip=True)

        attrs = " | ".join(x.get_text(" ", strip=True) for x in soup.select(".attrgroup"))
        housing = soup.select_one(".housing")
        if housing:
            attrs += " | " + housing.get_text(" ", strip=True)
        m = re.search(r"(\d+)\s*BR", attrs, re.I)
        if m:
            L["beds"] = int(m.group(1))
        elif re.search(r"studio", attrs + L["title"], re.I):
            L["beds"] = 0
        m = re.search(r"([\d.]+)\s*Ba", attrs, re.I)
        if m:
            L["baths"] = num(m.group(1))
        m = re.search(r"(\d{3,5})\s*ft", attrs, re.I)
        if m:
            L["sqft"] = int(m.group(1))
        low = attrs.lower()
        L["dogs"] = True if "dogs are ok" in low else None
        L["cats"] = True if "cats are ok" in low else None

        body = soup.select_one("#postingbody")
        if body:
            for junk in body.select(".print-information, .print-qrcode-container"):
                junk.decompose()
            txt = body.get_text(" ", strip=True).replace("QR Code Link to This Post", "").strip()
            L["description"] = txt[:1500]

        imgs = [a["href"] for a in soup.select("#thumbs a[href]")]
        if not imgs:
            imgs = [i["src"] for i in soup.select(".gallery img[src], .swipe img[src]")]
        if not imgs:
            imgs = re.findall(r'"url":"(https://images\.craigslist\.org/[^"]+)"', html)
        seen = []
        for u in imgs:
            if u not in seen:
                seen.append(u)
        L["images"] = seen[:6]

        tm = soup.select_one("time.date.timeago, time[datetime]")
        if tm and tm.get("datetime"):
            L["posted"] = tm["datetime"]
        return L

    def run(self):
        items, seen = [], set()
        for url in self.search_urls():
            log(f"[craigslist] search {url}")
            html = self.f.get(url)
            if not html:
                continue
            for it in self.parse_search(html, url):
                if it["url"] not in seen:
                    seen.add(it["url"])
                    items.append(it)
        items = items[: self.limit]
        log(f"[craigslist] {len(items)} listings, fetching details")
        out = []
        for i, it in enumerate(items, 1):
            html = self.f.get(it["url"])
            if not html:
                continue
            try:
                out.append(self.parse_detail(html, it))
            except Exception as e:  # keep going on odd pages
                log(f"  parse error on {it['url']}: {e}")
            if i % 10 == 0:
                log(f"  {i}/{len(items)}")
        return out


# ---------------------------------------------------------------- source: any page with schema.org JSON-LD

LD_TYPES = {
    "apartment", "apartmentcomplex", "residence", "singlefamilyresidence", "house",
    "accommodation", "realestatelisting", "lodgingbusiness", "place", "product", "offer",
}


class JsonLdPages:
    """Pulls listings from pages that publish schema.org JSON-LD.
    Works on many property-manager and building sites. Add URLs in config.json."""
    name = "web"

    def __init__(self, cfg, fetcher, limit=None):
        self.urls = cfg.get("urls", [])
        self.f = fetcher
        self.limit = limit

    @staticmethod
    def walk(node):
        if isinstance(node, list):
            for n in node:
                yield from JsonLdPages.walk(n)
        elif isinstance(node, dict):
            yield node
            for v in node.values():
                if isinstance(v, (dict, list)):
                    yield from JsonLdPages.walk(v)

    @staticmethod
    def types(node):
        t = node.get("@type", [])
        t = t if isinstance(t, list) else [t]
        return {str(x).lower() for x in t}

    @classmethod
    def parse(cls, html, page_url):
        soup = BeautifulSoup(html, "html.parser")
        out = []
        for s in soup.select('script[type="application/ld+json"]'):
            try:
                data = json.loads(s.string or s.get_text() or "")
            except json.JSONDecodeError:
                continue
            for n in cls.walk(data):
                if not (cls.types(n) & LD_TYPES):
                    continue
                addr = n.get("address") or {}
                geo = n.get("geo") or {}
                if isinstance(addr, str):
                    addr_s = addr
                elif isinstance(addr, dict):
                    addr_s = ", ".join(filter(None, [
                        addr.get("streetAddress"), addr.get("addressLocality"),
                        addr.get("addressRegion"), addr.get("postalCode")]))
                else:
                    addr_s = ""
                if not addr_s and not geo:
                    continue
                url = urljoin(page_url, n.get("url") or page_url)
                L = blank_listing("web", url)
                L["id"] = listing_id("web", url + "|" + str(n.get("name", "")) + "|" + addr_s)
                page_title = soup.title.get_text(strip=True) if soup.title else ""
                L["title"] = n.get("name") or page_title
                L["address"] = addr_s
                if isinstance(geo, dict) and geo.get("latitude"):
                    try:
                        L["lat"], L["lng"] = float(geo["latitude"]), float(geo["longitude"])
                    except (TypeError, ValueError):
                        pass
                offers = n.get("offers") or {}
                if isinstance(offers, list):
                    offers = offers[0] if offers else {}
                price = offers.get("price") or offers.get("lowPrice")
                if not price and isinstance(offers.get("priceSpecification"), dict):
                    price = offers["priceSpecification"].get("price") or offers["priceSpecification"].get("minPrice")
                L["price"] = money(price)
                L["beds"] = num(n.get("numberOfBedrooms") or n.get("numberOfRooms"))
                L["baths"] = num(n.get("numberOfBathroomsTotal") or n.get("numberOfFullBathrooms"))
                fs = n.get("floorSize")
                L["sqft"] = num(fs.get("value") if isinstance(fs, dict) else fs)
                pets = n.get("petsAllowed")
                if isinstance(pets, bool):
                    L["dogs"] = L["cats"] = pets
                img = n.get("image")
                if isinstance(img, str):
                    L["images"] = [img]
                elif isinstance(img, list):
                    L["images"] = [i if isinstance(i, str) else i.get("url", "") for i in img][:6]
                L["description"] = (n.get("description") or "")[:1500]
                if L["beds"] is not None:
                    L["beds"] = int(L["beds"])
                if L["sqft"] is not None:
                    L["sqft"] = int(L["sqft"])
                out.append(L)
        return out

    def run(self):
        out = []
        for u in self.urls[: self.limit or None]:
            log(f"[web] {u}")
            html = self.f.get(u)
            if html:
                found = self.parse(html, u)
                log(f"  {len(found)} listings found")
                out.extend(found)
        return out


# ---------------------------------------------------------------- source: property managers on AppFolio

def _distance_mi(a, b, c, d):
    import math
    r = math.radians
    h = math.sin(r(c - a) / 2) ** 2 + math.cos(r(a)) * math.cos(r(c)) * math.sin(r(d - b) / 2) ** 2
    return 7917.6 * math.asin(math.sqrt(h))


def _json_array_after(text, key):
    """Find `key` in text and return the JSON array that follows it."""
    i = text.find(key)
    if i < 0:
        return []
    start = text.find("[", i)
    depth = 0
    for end in range(start, len(text)):
        ch = text[end]
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:end + 1])
                except json.JSONDecodeError:
                    return []
    return []


class AppFolio:
    """Property managers' own listing pages (https://<company>.appfolio.com/listings).
    Many buildings post vacancies here and nowhere else."""

    def __init__(self, cfg, anchor, fetcher):
        self.companies = cfg.get("companies", {})
        self.radius = cfg.get("radius_miles")
        self.max_price = cfg.get("max_price")
        self.anchor = anchor
        self.f = fetcher

    @staticmethod
    def parse(html, sub):
        soup = BeautifulSoup(html, "html.parser")
        markers = {str(m.get("listing_id")): m for m in _json_array_after(html, "markers:")}
        out = []
        for item in soup.select(".listing-item"):
            lid = (item.get("id") or "").replace("listing_", "")
            m = markers.get(lid, {})
            def txt(sel):
                el = item.select_one(sel)
                return el.get_text(" ", strip=True) if el else ""
            link = item.select_one("a.js-link-to-detail, a[href*='/listings/detail']")
            href = link.get("href") if link else m.get("detail_page_url", "")
            url = urljoin(f"https://{sub}.appfolio.com", href or "/listings")
            L = blank_listing(f"appfolio_{sub}", url)
            L["title"] = txt(".js-listing-title") or "Apartment"
            L["address"] = txt(".js-listing-address") or m.get("address", "")
            L["price"] = money(txt(".js-listing-blurb-rent") or m.get("rent_range"))
            bb = txt(".js-listing-blurb-bed-bath") or m.get("unit_specs", "")
            mb = re.search(r"(\d+)\s*bd", bb)
            if mb:
                L["beds"] = int(mb.group(1))
            elif re.search(r"studio", bb, re.I):
                L["beds"] = 0
            mb = re.search(r"([\d.]+)\s*ba", bb)
            if mb:
                L["baths"] = float(mb.group(1))
            ms = re.search(r"([\d,]{3,6})", txt(".js-listing-square-feet"))
            if ms:
                L["sqft"] = int(ms.group(1).replace(",", ""))
            if m.get("latitude"):
                L["lat"], L["lng"] = float(m["latitude"]), float(m["longitude"])
            pet = txt(".js-listing-pet-policy").lower()
            if "dogs allowed" in pet and "not" not in pet.split("dogs allowed")[0][-5:]:
                L["dogs"] = True
            if "dogs not allowed" in pet or "no pets" in pet:
                L["dogs"] = False
            if "cats allowed" in pet:
                L["cats"] = True
            if "cats not allowed" in pet:
                L["cats"] = False
            extra = " ".join(p.get_text(" ", strip=True) for p in item.select(".listing-item__body p")
                             if re.search(r"Amenities|Appliances|Utilities", p.get_text()))
            desc = (txt(".js-listing-description") + " " + extra).strip()
            avail = txt(".js-listing-available")
            L["description"] = ((f"Available: {avail}. " if avail else "") + desc)[:1500]
            out.append(L)
        return out

    def run(self):
        out = []
        for sub in self.companies:
            url = f"https://{sub}.appfolio.com/listings"
            log(f"[appfolio] {sub}")
            html = self.f.get(url)
            if not html:
                continue
            got = self.parse(html, sub)
            kept = []
            for L in got:
                if self.max_price and L["price"] and L["price"] > self.max_price:
                    continue
                if self.radius and self.anchor and L["lat"]:
                    if _distance_mi(self.anchor["lat"], self.anchor["lng"], L["lat"], L["lng"]) > self.radius:
                        continue
                kept.append(L)
            log(f"  {len(got)} listings, {len(kept)} in range")
            out += kept
        return out


# ---------------------------------------------------------------- every apartment building nearby (OpenStreetMap)

OVERPASS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
]
BUILDINGS_FILE = DATA_DIR / "buildings.json"


def fetch_buildings(anchor, radius_mi, max_age_days=7):
    """All mapped apartment buildings within radius. Refreshes weekly; keeps the last good copy if the service is down."""
    saved = load_buildings_file()
    if saved["items"] and saved["fetched"]:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(saved["fetched"])
        if age.days < max_age_days:
            log(f"[buildings] using saved list ({len(saved['items'])}, {age.days}d old), refreshed weekly")
            return saved["items"]
    meters = int(radius_mi * 1609.34)
    around = f"(around:{meters},{anchor['lat']},{anchor['lng']})"
    q = (f'[out:json][timeout:150];(nwr["building"="apartments"]{around};'
         f'nwr["residential"="apartments"]{around};);out center tags;')
    attempts = [(ep, wait) for wait in (0, 30, 90) for ep in OVERPASS]
    for ep, wait in attempts:
        if wait:
            time.sleep(wait)
        try:
            log(f"[buildings] {ep}")
            r = requests.post(ep, data={"data": q}, timeout=200, headers={"User-Agent": "apartment-mapper"})
            if not r.text.lstrip().startswith("{"):
                log(f"  not JSON ({r.status_code})")
                continue
            els = r.json().get("elements", [])
            out = []
            for e in els:
                t = e.get("tags", {})
                lat = e.get("lat") or (e.get("center") or {}).get("lat")
                lng = e.get("lon") or (e.get("center") or {}).get("lon")
                if not lat:
                    continue
                addr = " ".join(filter(None, [t.get("addr:housenumber"), t.get("addr:street")]))
                out.append({
                    "id": f"osm:{e['type'][0]}{e['id']}",
                    "name": t.get("name", ""),
                    "address": addr,
                    "lat": round(lat, 6), "lng": round(lng, 6),
                    "website": t.get("website") or t.get("contact:website") or "",
                    "levels": t.get("building:levels", ""),
                    "built": t.get("start_date", ""),
                    "units": t.get("building:flats", ""),
                })
            if not out:
                log("  empty result")
                continue
            log(f"  {len(out)} buildings")
            BUILDINGS_FILE.write_text(json.dumps({"fetched": now_iso(), "items": out}, separators=(",", ":")))
            return out
        except (requests.RequestException, ValueError) as e:
            log(f"  failed: {e}")
    log("[buildings] all servers failed, keeping last saved copy")
    return saved["items"]


def load_buildings_file():
    try:
        d = json.loads(BUILDINGS_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return {"fetched": None, "items": []}
    if isinstance(d, list):
        return {"fetched": None, "items": d}
    return {"fetched": d.get("fetched"), "items": d.get("items", [])}


# ---------------------------------------------------------------- saved snapshots from other sites

MANUAL_DIR = DATA_DIR / "manual"


def load_manual():
    """Listings saved from sites that can't be scraped automatically (Facebook, Zillow...).
    Each file in data/manual/ is a JSON list of listings in the same shape as blank_listing()."""
    out = []
    if not MANUAL_DIR.exists():
        return out
    for f in sorted(MANUAL_DIR.glob("*.json")):
        try:
            items = json.loads(f.read_text())
        except json.JSONDecodeError as e:
            log(f"[manual] skipping {f.name}: {e}")
            continue
        for it in items:
            L = blank_listing(it.get("source", f.stem), it["url"])
            L.update({k: v for k, v in it.items() if k in L or k in ("snapshot_date", "approx_location")})
            if "id" in it:
                L["id"] = it["id"]
            out.append(L)
        log(f"[manual] {f.name}: {len(items)} listings")
    return out


# ---------------------------------------------------------------- geocoding

class Geocoder:
    def __init__(self, key, city_hint):
        self.key = key
        self.hint = city_hint
        self.cache = json.loads(GEOCODE_CACHE.read_text()) if GEOCODE_CACHE.exists() else {}

    def lookup(self, query):
        if not query:
            return None
        q = query if self.hint.lower() in query.lower() else f"{query}, {self.hint}"
        if q in self.cache:
            return self.cache[q]
        if not self.key:
            return None
        try:
            r = requests.get(
                "https://maps.googleapis.com/maps/api/geocode/json",
                params={"address": q, "key": self.key}, timeout=15,
            ).json()
        except requests.RequestException as e:
            log(f"  geocode failed: {e}")
            return None
        if r.get("status") != "OK":
            if r.get("status") not in ("ZERO_RESULTS",):
                log(f"  geocode {r.get('status')}: {r.get('error_message', '')}")
            self.cache[q] = None
            return None
        loc = r["results"][0]["geometry"]["location"]
        self.cache[q] = [loc["lat"], loc["lng"]]
        return self.cache[q]

    def save(self):
        GEOCODE_CACHE.write_text(json.dumps(self.cache, indent=1))


# ---------------------------------------------------------------- pipeline

def merge(fresh, previous):
    """Keep a running history so the map can flag new and gone listings."""
    prev = {l["id"]: l for l in previous}
    now = now_iso()
    out = {}
    for l in fresh:
        old = prev.get(l["id"])
        l["first_seen"] = old.get("first_seen", now) if old else now
        l["last_seen"] = now
        l["active"] = True
        out[l["id"]] = l
    for lid, old in prev.items():
        if lid not in out:
            old["active"] = False
            out[lid] = old
    return list(out.values())


def dedupe(listings):
    seen, out = set(), []
    for l in listings:
        key = (re.sub(r"\W+", "", (l["title"] or "").lower())[:40], l["price"],
               round(l["lat"], 3) if l["lat"] else None)
        if key in seen:
            continue
        seen.add(key)
        out.append(l)
    return out


def build_map(cfg, listings, key, run_time, out=OUTPUT, buildings=None):
    tpl = TEMPLATE.read_text()
    if buildings is None:
        buildings = load_buildings_file()["items"]
    payload = {
        "listings": listings,
        "buildings": buildings,
        "config": {
            "city_label": cfg.get("city_label", ""),
            "center": cfg.get("map_center"),
            "zoom": cfg.get("map_zoom", 12),
            "anchor": cfg.get("anchor"),
            "defaults": cfg.get("ui_defaults", {}),
            "source_labels": cfg.get("source_labels", {}),
            "buildings_radius": cfg.get("buildings", {}).get("radius_miles"),
            "last_run": run_time,
        },
    }
    data = json.dumps(payload, separators=(",", ":")).replace("</", "<\\/")
    html = tpl.replace("__API_KEY__", key or "").replace("__DATA__", data)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html)
    return out


def main():
    ap = argparse.ArgumentParser(description="Scrape apartments and build a filterable Google Map.")
    ap.add_argument("--config", default=str(HERE / "config.json"))
    ap.add_argument("--key", default=os.environ.get("GOOGLE_MAPS_API_KEY", ""),
                    help="Google Maps API key (or set GOOGLE_MAPS_API_KEY)")
    ap.add_argument("--limit", type=int, help="max listings per source (for quick tests)")
    ap.add_argument("--out", default=str(OUTPUT), help="where to write the map page")
    ap.add_argument("--build-only", action="store_true", help="skip scraping, rebuild map from saved data")
    args = ap.parse_args()

    cfg = json.loads(Path(args.config).read_text())
    DATA_DIR.mkdir(exist_ok=True)
    previous = json.loads(LISTINGS_FILE.read_text()) if LISTINGS_FILE.exists() else []

    if not args.key:
        log("! No GOOGLE_MAPS_API_KEY set. The map will use OpenStreetMap, and listings "
            "without coordinates can't be geocoded.")

    if args.build_only:
        listings = previous
        run_time = max((l.get("last_seen", "") for l in listings), default=now_iso())
    else:
        f = Fetcher(cfg.get("request_delay_seconds", [1.5, 3.5]))
        fresh = []
        if cfg.get("craigslist", {}).get("enabled"):
            fresh += Craigslist(cfg["craigslist"], f, args.limit).run()
        if cfg.get("jsonld_pages", {}).get("enabled"):
            fresh += JsonLdPages(cfg["jsonld_pages"], f, args.limit).run()
        if cfg.get("appfolio", {}).get("enabled"):
            fresh += AppFolio(cfg["appfolio"], cfg.get("anchor"), f).run()
        site_listings = []
        if cfg.get("building_sites", {}).get("enabled") and cfg.get("anchor"):
            import building_sites
            try:
                site_listings = building_sites.run(cfg["building_sites"], cfg["anchor"],
                                                   load_buildings_file()["items"], previous,
                                                   blank_listing, listing_id)
            except Exception as e:  # never let one source sink the run
                log(f"[sites] failed: {e!r}")
        fresh += site_listings
        manual = load_manual()
        # Prefer the building's own site over a Zillow copy of the same building.
        def _core(n):
            from building_sites import core_name, slugify
            return slugify(core_name(n or ""))
        have = {_core(l["building"]) for l in site_listings}
        if have:
            before = len(manual)
            manual = [l for l in manual if not (l.get("source") == "zillow" and
                      _core(l.get("title")) in have)]
            log(f"[sites] dropped {before - len(manual)} Zillow copies of buildings read directly")
        fresh += manual

        geo = Geocoder(args.key, cfg.get("city_label", ""))
        missing = [l for l in fresh if l["lat"] is None]
        if missing:
            log(f"[geocode] {len(missing)} listings need coordinates")
        for l in missing:
            hit = geo.lookup(l["address"]) or geo.lookup(l["neighborhood"])
            if hit:
                l["lat"], l["lng"] = hit
                l["approx_location"] = not l["address"]
        geo.save()

        for l in fresh:
            l["pet_restriction"] = bool(l.get("pet_restriction")) or has_pet_restriction(l["title"] + " " + l["description"])
            l["vintage"], yb, l["character"] = character_info(l["title"] + " " + l["description"])
            if yb and not l.get("year_built"):
                l["year_built"] = yb
            l["swallow"], l["swallow_why"] = swallow_info(l)
            l["carpet"], l["ac"], l["dishwasher"] = amenities_info(l["title"] + " " + l["description"])

        if cfg.get("buildings", {}).get("enabled") and cfg.get("anchor"):
            fetch_buildings(cfg["anchor"], cfg["buildings"].get("radius_miles", 3))
        fresh = dedupe(fresh)
        listings = merge(fresh, previous)
        run_time = now_iso()
        LISTINGS_FILE.write_text(json.dumps(listings, indent=1))
        log(f"Saved {len(fresh)} current listings ({len(listings)} incl. history) to {LISTINGS_FILE}")

    out = build_map(cfg, listings, args.key, run_time, args.out)
    mapped = sum(1 for l in listings if l.get("lat") and l.get("active", True))
    log(f"Map built: {out}  ({mapped} active listings on the map)")


if __name__ == "__main__":
    main()
