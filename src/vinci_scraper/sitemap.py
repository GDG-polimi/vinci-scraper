"""Seed URLs from each host's sitemaps (SCR-09).

`seed_urls()` reads the sitemaps listed for a host in config/hosts.yaml and returns its
in-scope page URLs, canonical and without duplicates.
"""

import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

import httpx

from vinci_scraper.canonical import canonical_url, dedup_key
from vinci_scraper.fetch import DisallowedURLError, Fetcher

_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"


# shortcut: .xml.gz sitemaps are not read (polimi.it serves plain XML); add if a host needs it.
async def seed_urls(fetcher: Fetcher, host: str) -> list[str]:
    """In-scope page URLs of `host`'s sitemaps, canonical, once each, in sitemap order."""
    config = fetcher.config
    urls: dict[str, str] = {}  # dedup_key -> canonical URL
    queue = [str(s) for s in config.hosts[host].sitemaps]
    seen = set(queue)  # an index listing itself must not loop
    while queue:
        sitemap = queue.pop(0)
        try:
            response = await fetcher.fetch(sitemap, any_path=True)
            response.raise_for_status()
            root = ET.fromstring(response.content)
        except (httpx.HTTPError, DisallowedURLError, ET.ParseError) as exc:
            print(f"warning: sitemap {sitemap} skipped: {exc}")  # the other sitemaps still count
            continue
        locs = [(loc.text or "").strip() for loc in root.iter(f"{_NS}loc")]
        if root.tag == f"{_NS}sitemapindex":
            # The sitemap protocol only lets an index point to sitemaps on its own host.
            children = [u for u in locs if urlsplit(u).hostname == host and u not in seen]
            seen.update(children)
            queue += children
            continue
        for url in map(canonical_url, locs):
            if config.is_allowed(url):
                urls.setdefault(dedup_key(url), url)
    return list(urls.values())
