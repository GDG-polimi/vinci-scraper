import asyncio
from contextlib import closing

import httpx
import pytest

from vinci_scraper import __version__, db, fetch
from vinci_scraper.cli import main


def test_no_command_prints_help(capsys):
    assert main([]) == 0
    assert "usage: vinci" in capsys.readouterr().out


def test_version(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out


SITEMAP = "https://www.polimi.it/sitemap.xml"
PAGES = [f"https://www.polimi.it/studenti/{name}" for name in ("a", "b", "c")]
CRAWL_CONFIG = f"""
crawler: {{contact: vinci@example.org}}
hosts:
  www.polimi.it:
    sitemaps: [{SITEMAP}]
    allow: [{{path: /studenti}}]
  www.sport.polimi.it:
    allow: [{{path: /}}]
"""


@pytest.fixture
def web(monkeypatch, tmp_path):
    """Fake polimi.it: a sitemap listing PAGES, each page answering 200. Records requests."""
    requested = []

    def handler(request):
        url = str(request.url)
        requested.append(url)
        if url == SITEMAP:
            locs = "".join(f"<url><loc>{page}</loc></url>" for page in PAGES)
            ns = "http://www.sitemaps.org/schemas/sitemap/0.9"
            return httpx.Response(200, text=f'<urlset xmlns="{ns}">{locs}</urlset>')
        return httpx.Response(200 if url in PAGES else 404, text="ok")

    real = fetch.make_client
    monkeypatch.setattr(
        fetch, "make_client", lambda config: real(config, transport=httpx.MockTransport(handler))
    )

    async def no_sleep(seconds):
        pass

    monkeypatch.setattr(asyncio, "sleep", no_sleep)  # politeness waits take no time
    (tmp_path / "hosts.yaml").write_text(CRAWL_CONFIG)
    return requested


def crawl(tmp_path, *args):
    return main(["crawl", "--config", str(tmp_path / "hosts.yaml"), *args])


def test_crawl_dry_run_lists_seed_urls_without_fetching_them(web, tmp_path, capsys):
    assert crawl(tmp_path, "--dry-run", "--max-pages", "2") == 0
    assert capsys.readouterr().out.split() == PAGES[:2]
    assert not set(PAGES) & set(web)
    assert not (tmp_path / "vinci.sqlite").exists()


def test_crawl_fetches_the_pages_and_logs_them(web, tmp_path, capsys):
    path = tmp_path / "vinci.sqlite"
    assert crawl(tmp_path, "--host", "www.polimi.it", "--db", str(path)) == 0
    assert capsys.readouterr().out.split("\n")[:-1] == [f"200 {page}" for page in PAGES]
    with closing(db.connect(path)) as conn:
        logged = {row["url"] for row in conn.execute("SELECT url FROM fetch_log")}
    assert set(PAGES) | {SITEMAP} <= logged


def test_crawl_rejects_an_unknown_host(web, tmp_path, capsys):
    assert crawl(tmp_path, "--host", "example.org", "--dry-run") == 1
    assert "unknown or disabled host: example.org" in capsys.readouterr().out
    assert web == []


def test_crawl_max_pages_must_be_positive(tmp_path):
    with pytest.raises(SystemExit):
        crawl(tmp_path, "--dry-run", "--max-pages", "0")
