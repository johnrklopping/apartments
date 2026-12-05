# Apartment Mapper

Scrapes rental listings, puts them on a map, and lets you filter them.

## Put it online with GitHub (free, runs itself daily)

1. On github.com: **New repository**. Name it `apartments`, set it to **Public**, create it.
2. Unzip the download. On the new repo page click **uploading an existing file**, select **all** the
   unzipped files, and commit. Don't upload the .zip itself; GitHub won't unpack it.
3. Check the repo has the folder `.github/workflows/update-map.yml`. Some computers hide folders
   that start with a dot and skip them. If it's missing: **Add file > Create new file**, type
   `.github/workflows/update-map.yml` as the name, paste in the contents of `update-map.yml`
   from the zip, and commit.
4. **Settings > Pages > Source: GitHub Actions.**
5. **Actions** tab > **Update apartment map** > **Run workflow.** Takes about 5 to 8 minutes.
6. Your map: `https://YOUR-GITHUB-NAME.github.io/apartments/`

It re-scrapes every morning around 6am Mountain. Without a key the map uses OpenStreetMap.
For Google Maps, add your key: **Settings > Secrets and variables > Actions > New repository
secret**, name `GOOGLE_MAPS_API_KEY`. Then run the workflow again.

If the run finishes but the map says "No listings yet," Craigslist blocked GitHub's servers.
Run it on your own computer instead (below).

---

## Run on your own computer instead

1. Install Python 3.9+, then:
   ```
   pip install -r requirements.txt
   ```
2. Get a Google Maps API key: console.cloud.google.com > APIs & Services.
   Enable **Maps JavaScript API** and **Geocoding API**, then create a key.
   Normal personal use stays inside Google's free monthly usage.
3. Set the key:
   ```
   export GOOGLE_MAPS_API_KEY=your_key_here
   ```

## Run

```
python scrape.py              # scrape, geocode, build the map
python scrape.py --limit 15   # quick test run
python scrape.py --build-only # rebuild the map from saved data
```

Open `apartments_map.html` in your browser.

If the map is blank and your key has "HTTP referrer" limits, either remove those limits
or serve the folder locally and add `http://localhost:8000/*` to the key's allowed referrers:
```
python -m http.server 8000   # then open http://localhost:8000/apartments_map.html
```

Run it again every day or two. Each run keeps a history, so the map can flag listings that
are **NEW** since the last run and drop ones that came down ("Include gone" brings them back).

## Settings (config.json)

| Setting | What it does |
|---|---|
| `craigslist.site` | Craigslist city subdomain (`saltlakecity`, `chicago`, `denver`...) |
| `craigslist.max_price` / `min_price` / `min_bedrooms` | Filters applied at scrape time |
| `craigslist.require_dogs` | Only pull listings marked dogs OK |
| `craigslist.queries` | Extra searches, e.g. `["sugar house", "9th and 9th"]`. `""` = everything |
| `craigslist.max_listings` | Cap per run. Each listing is one page load, ~2.5s each |
| `jsonld_pages.urls` | Any property-manager or building pages that publish schema.org data (see below) |
| `anchor` | The point for the "Near" radius filter and distance sort |
| `ui_defaults` | Filter settings the map opens with |

## Map filters

Rent range, beds, baths, min sq ft, dogs OK, cats OK, hide listings that mention breed or weight
limits, radius from the anchor point, keyword search (use `-word` to exclude, e.g. `-basement`),
new since last run, and source. Sort by price, newest, distance, or price per sq ft.
Filter settings are remembered in your browser.

The breed/weight flag reads the listing text for phrases like "under 40 lbs" or "breed
restrictions apply." It catches most, not all. Confirm with the landlord.

## Sources

**Craigslist**: built in. Reliable, has exact pin locations for most posts.

**Property manager / building websites**: add URLs to `jsonld_pages.urls` and set
`enabled: true`. Many management company sites publish structured listing data that this reads
automatically. If a site gives 0 results, it doesn't publish that data.

**Zillow, Apartments.com, Rent.com, Hotpads**: not included. They run heavy bot blocking and
their terms forbid scraping, so a plain scraper gets blocked fast. If you want them, the
practical routes are their official/partner APIs or a paid scraping service.

## Files

- `scrape.py`: scraper, geocoder, map builder
- `map_template.html`: the map page
- `config.json`: your settings
- `data/listings.json`: saved listings and history (created on first run)
- `data/geocode_cache.json`: saved address lookups so you don't pay for them twice
