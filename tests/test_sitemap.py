import asyncio

import httpx

from vinci_scraper.client import make_client
from vinci_scraper.config import Config
from vinci_scraper.fetch import Fetcher
from vinci_scraper.sitemap import seed_urls

HOST = "www.polimi.it"
SITEMAP = f"https://{HOST}/sitemap.xml"
CONFIG = Config.model_validate(
    {
        "crawler": {"contact": "vinci@example.org"},
        "hosts": {HOST: {"sitemaps": [SITEMAP], "allow": [{"path": "/studenti"}]}},
    }
)


def urlset(*locs):
    entries = "".join(f"<url><loc>{loc}</loc></url>" for loc in locs)
    return f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</urlset>'


def index(*locs):
    entries = "".join(f"<sitemap><loc>{loc}</loc></sitemap>" for loc in locs)
    return f'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</sitemapindex>'


def seed(pages):
    """seed_urls() for HOST, with `pages` mapping each URL to its body (or a status code)."""
    requested = []

    def handler(request):
        url = str(request.url)
        requested.append(url)
        answer = pages.get(url, 404)
        return (
            httpx.Response(answer) if isinstance(answer, int) else httpx.Response(200, text=answer)
        )

    async def main():
        client = make_client(CONFIG, transport=httpx.MockTransport(handler))
        async with Fetcher(CONFIG, client, interval=0) as fetcher:
            return await seed_urls(fetcher, HOST)

    return asyncio.run(main()), requested


def test_keeps_in_scope_urls_canonical_and_once():
    xml = urlset(
        f"https://{HOST}/studenti/tasse",
        f"https://{HOST}/studenti/tasse?utm_source=x",  # same page once tracking is dropped
        f"https://{HOST}/ricerca",  # outside the allowed prefixes
        f"https://{HOST}/studenti/esami",
    )
    urls, _ = seed({SITEMAP: xml})
    assert urls == [f"https://{HOST}/studenti/tasse", f"https://{HOST}/studenti/esami"]


def test_follows_child_sitemaps_on_the_same_host():
    child_a = f"https://{HOST}/sitemap-type/pages/sitemap.xml"
    child_b = f"https://{HOST}/sitemap-type/pages/sitemap.xml?page=1&amp;cHash=abc"
    elsewhere = "https://example.org/sitemap.xml"
    urls, requested = seed(
        {
            SITEMAP: index(child_a, child_b, elsewhere),
            child_a: urlset(f"https://{HOST}/studenti/a"),
            child_b.replace("&amp;", "&"): urlset(f"https://{HOST}/studenti/b"),
        }
    )
    assert urls == [f"https://{HOST}/studenti/a", f"https://{HOST}/studenti/b"]
    assert elsewhere not in requested


def test_a_broken_sitemap_is_skipped_with_a_warning(capsys):
    missing = f"https://{HOST}/sitemap-type/missing/sitemap.xml"
    broken = f"https://{HOST}/sitemap-type/broken/sitemap.xml"
    good = f"https://{HOST}/sitemap-type/pages/sitemap.xml"
    urls, _ = seed(
        {
            SITEMAP: index(missing, broken, good),
            broken: "<urlset><url>",
            good: urlset(f"https://{HOST}/studenti/a"),
        }
    )
    assert urls == [f"https://{HOST}/studenti/a"]
    out = capsys.readouterr().out
    assert f"warning: sitemap {missing} skipped" in out
    assert f"warning: sitemap {broken} skipped" in out
