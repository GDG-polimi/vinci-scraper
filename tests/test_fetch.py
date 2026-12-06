import asyncio
import hashlib
from collections import Counter
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from itertools import pairwise

import httpx
import pytest

from vinci_scraper import db
from vinci_scraper.client import make_client
from vinci_scraper.config import Config
from vinci_scraper.fetch import (
    BACKOFF,
    MAX_ATTEMPTS,
    MAX_REDIRECTS,
    DisallowedURLError,
    Fetcher,
    RobotsDisallowedError,
)

CONFIG = Config.model_validate(
    {
        "crawler": {"contact": "vinci@example.org"},
        "hosts": {
            "www.polimi.it": {"allow": [{"path": "/"}]},
            "www.sport.polimi.it": {"allow": [{"path": "/"}]},
        },
    }
)
URL = "https://www.polimi.it/studenti"
ROBOTS = "https://www.polimi.it/robots.txt"  # requested before every first page


def run(handler, *urls, interval=0.0, robots=404, **kwargs):
    """Fetch `urls` concurrently through a mock transport and return the responses.

    /robots.txt is answered with `robots` (a status, the file's text or a handler) and never
    reaches `handler`.
    """

    def transport(request):
        if request.url.path != "/robots.txt":
            return handler(request)
        if callable(robots):
            return robots(request)
        if isinstance(robots, str):
            return httpx.Response(200, text=robots)
        return httpx.Response(robots)

    async def main():
        # The production client (it follows redirects by default), on a mock transport.
        client = make_client(CONFIG, transport=httpx.MockTransport(transport))
        async with Fetcher(CONFIG, client, interval=interval, **kwargs) as fetcher:
            return await asyncio.gather(*(fetcher.fetch(url) for url in urls))

    return asyncio.run(main())


def replay(*answers):
    """A handler answering with `answers` in order: status codes, responses or exceptions."""
    answers = list(answers)

    def handler(request):
        handler.requests.append(request)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer) if isinstance(answer, int) else answer

    handler.requests = []
    return handler


@pytest.fixture
def sleeps(monkeypatch):
    """Record the waits instead of sleeping, so retry tests take no time."""
    waits = []

    async def fake_sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return waits


@pytest.fixture
def conn():
    """In-memory database with the schema applied."""
    conn = db.connect(":memory:")
    db.migrate(conn)
    yield conn
    conn.close()


def test_5xx_is_retried_after_backoff(sleeps):
    handler = replay(503, 200)
    (response,) = run(handler, URL)
    assert response.status_code == 200
    assert len(handler.requests) == 2
    assert BACKOFF <= sleeps[0] < BACKOFF + 1  # base delay + jitter


def test_gives_up_after_max_attempts_with_exponential_backoff(sleeps):
    handler = replay(*[500] * MAX_ATTEMPTS)
    (response,) = run(handler, URL)
    assert response.status_code == 500
    assert len(handler.requests) == MAX_ATTEMPTS
    assert [int(s) for s in sleeps] == [2, 4, 8]


@pytest.mark.parametrize("status", [200, 403, 404])
def test_other_statuses_are_not_retried(sleeps, status):
    handler = replay(status)
    (response,) = run(handler, URL)
    assert response.status_code == status
    assert len(handler.requests) == 1


def test_transport_errors_are_retried_then_raised(sleeps):
    handler = replay(*[httpx.ConnectTimeout("timed out")] * MAX_ATTEMPTS)
    with pytest.raises(httpx.ConnectTimeout):
        run(handler, URL)
    assert len(handler.requests) == MAX_ATTEMPTS


@pytest.mark.parametrize("as_date", [False, True], ids=["seconds", "http-date"])
def test_retry_after_is_honored(sleeps, as_date):
    later = datetime.now(UTC) + timedelta(seconds=8)
    value = format_datetime(later, usegmt=True) if as_date else "7"
    handler = replay(httpx.Response(429, headers={"Retry-After": value}), 200)
    (response,) = run(handler, URL)
    assert response.status_code == 200
    assert len(sleeps) == 1  # the host's turn is pushed back: no backoff on top
    assert 6 < sleeps[0] <= 8


def test_too_long_retry_after_gives_up(sleeps):
    handler = replay(httpx.Response(503, headers={"Retry-After": "300"}))
    (response,) = run(handler, URL)
    assert response.status_code == 503
    assert len(handler.requests) == 1
    assert sleeps == []


def test_per_host_concurrency_limit_with_hosts_in_parallel():
    active, peak = Counter(), Counter()

    async def handler(request):
        host = request.url.host
        active[host] += 1
        peak[host] = max(peak[host], active[host])
        peak["total"] = max(peak["total"], active.total())
        await asyncio.sleep(0.02)
        active[host] -= 1
        return httpx.Response(200)

    hosts = ["www.polimi.it", "www.sport.polimi.it"]
    run(handler, *(f"https://{host}/{i}" for host in hosts for i in range(5)))
    assert peak == {"www.polimi.it": 2, "www.sport.polimi.it": 2, "total": 4}


def test_request_starts_are_spaced_per_host():
    starts = []

    def handler(request):
        starts.append(asyncio.get_running_loop().time())
        return httpx.Response(200)

    run(handler, *(f"{URL}/{i}" for i in range(4)), interval=0.05)
    gaps = [b - a for a, b in pairwise(starts)]
    assert len(gaps) == 3
    assert all(gap >= 0.045 for gap in gaps)  # small margin for timer resolution


def test_redirects_are_followed_inside_the_allowlist():
    def handler(request):
        if request.url.path == "/old":
            return httpx.Response(301, headers={"Location": "/new"})
        return httpx.Response(200)

    (response,) = run(handler, "https://www.polimi.it/old")
    assert response.status_code == 200
    assert response.url == "https://www.polimi.it/new"


def test_redirect_outside_the_allowlist_is_never_requested():
    target = "https://www.careerservice.polimi.it/jobs"
    handler = replay(httpx.Response(302, headers={"Location": target}))
    with pytest.raises(DisallowedURLError):
        run(handler, URL)
    assert [str(request.url) for request in handler.requests] == [URL]


def test_disallowed_url_is_never_requested():
    handler = replay()
    with pytest.raises(DisallowedURLError):
        run(handler, "https://example.org/")
    assert handler.requests == []


def test_any_path_fetches_outside_the_prefixes_but_not_other_hosts():
    config = Config.model_validate(
        {"crawler": {"contact": "x"}, "hosts": {"www.polimi.it": {"allow": [{"path": "/a"}]}}}
    )
    sitemap = "https://www.polimi.it/sitemap.xml"

    async def main():
        client = make_client(config, transport=httpx.MockTransport(lambda r: httpx.Response(200)))
        async with Fetcher(config, client, interval=0) as fetcher:
            with pytest.raises(DisallowedURLError):
                await fetcher.fetch(sitemap)
            with pytest.raises(DisallowedURLError):
                await fetcher.fetch("https://example.org/sitemap.xml", any_path=True)
            return await fetcher.fetch(sitemap, any_path=True)

    assert asyncio.run(main()).status_code == 200


def test_redirect_loop_stops():
    loop = httpx.Response(302, headers={"Location": "/loop"})
    handler = replay(*[loop] * (MAX_REDIRECTS + 1))
    with pytest.raises(httpx.TooManyRedirects):
        run(handler, URL)
    assert len(handler.requests) == MAX_REDIRECTS + 1


def test_responses_are_logged(conn):
    run(replay(httpx.Response(200, content=b"ciao")), URL, log_db=conn, run_id="r1")
    row = conn.execute("SELECT * FROM fetch_log WHERE url != ?", (ROBOTS,)).fetchone()
    assert (row["run_id"], row["url"], row["status"], row["bytes"]) == ("r1", URL, 200, 4)
    fetched_at = datetime.strptime(row["fetched_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    assert abs(datetime.now(UTC) - fetched_at) < timedelta(minutes=1)


def test_retries_and_redirects_are_logged(sleeps, conn):
    moved = httpx.Response(301, headers={"Location": "/new"})
    run(replay(503, moved, 200), URL, log_db=conn)
    rows = conn.execute(
        "SELECT url, status FROM fetch_log WHERE url != ? ORDER BY id", (ROBOTS,)
    ).fetchall()
    assert [(row["url"], row["status"]) for row in rows] == [
        (URL, 503),
        (URL, 301),
        ("https://www.polimi.it/new", 200),
    ]


def test_failed_requests_are_logged_then_raised(sleeps, conn):
    handler = replay(*[httpx.ConnectTimeout("timed out")] * MAX_ATTEMPTS)
    with pytest.raises(httpx.ConnectTimeout):
        run(handler, URL, log_db=conn)
    rows = conn.execute("SELECT status, error FROM fetch_log WHERE url != ?", (ROBOTS,)).fetchall()
    assert [tuple(row) for row in rows] == [(None, "ConnectTimeout: timed out")] * MAX_ATTEMPTS


def test_elapsed_time_is_logged(conn):
    async def slow(request):
        await asyncio.sleep(0.05)
        return httpx.Response(200)

    run(slow, URL, log_db=conn)
    (elapsed_ms,) = conn.execute(
        "SELECT elapsed_ms FROM fetch_log WHERE url != ?", (ROBOTS,)
    ).fetchone()
    assert 45 <= elapsed_ms < 1000  # small margin for timer resolution


def test_etag_last_modified_and_hash_are_logged(conn):
    body = b"<html>studenti</html>"
    headers = {"ETag": '"v1"', "Last-Modified": "Wed, 18 Nov 2026 09:30:00 GMT"}
    run(replay(httpx.Response(200, content=body, headers=headers)), URL, log_db=conn)
    row = conn.execute(
        "SELECT etag, last_modified, content_hash FROM fetch_log WHERE url != ?", (ROBOTS,)
    ).fetchone()
    assert tuple(row) == ('"v1"', "Wed, 18 Nov 2026 09:30:00 GMT", hashlib.sha256(body).hexdigest())


def test_url_disallowed_by_robots_is_never_requested():
    handler = replay(200)
    robots = "User-agent: *\nDisallow: /studenti/private\n"
    with pytest.raises(RobotsDisallowedError):
        run(handler, f"{URL}/private/x", robots=robots)
    run(handler, URL, robots=robots)
    assert [str(request.url) for request in handler.requests] == [URL]


def test_robots_is_read_once_per_host():
    requests = []

    async def robots(request):
        requests.append(str(request.url))
        await asyncio.sleep(0.01)  # the other first requests arrive while it is being read
        return httpx.Response(404)

    hosts = ["www.polimi.it", "www.sport.polimi.it"]
    run(
        lambda request: httpx.Response(200),
        *(f"https://{h}/{i}" for h in hosts for i in range(3)),
        robots=robots,
    )
    assert sorted(requests) == [f"https://{h}/robots.txt" for h in sorted(hosts)]


def test_crawl_delay_spaces_requests():
    starts = []

    def handler(request):
        starts.append(asyncio.get_running_loop().time())
        return httpx.Response(200)

    robots = "User-agent: *\nCrawl-delay: 0.05\n"
    run(handler, *(f"{URL}/{i}" for i in range(3)), robots=robots)
    assert all(b - a >= 0.045 for a, b in pairwise(starts))  # margin for timer resolution


@pytest.mark.parametrize(
    ("robots", "allowed"),
    [(404, True), (403, True), (503, False), (httpx.ConnectTimeout("timed out"), False)],
)
def test_missing_robots_allows_all_unreachable_disallows_all(sleeps, robots, allowed):
    handler = replay(200)
    with nullcontext() if allowed else pytest.raises(RobotsDisallowedError):
        run(handler, URL, robots=replay(*[robots] * MAX_ATTEMPTS))
    assert len(handler.requests) == allowed
