"""Command-line entry point (`vinci`).

Each feature adds its own subcommand here.
"""

import argparse
import asyncio
import sqlite3
from collections.abc import Sequence
from contextlib import closing

import yaml
from pydantic import ValidationError

from vinci_scraper import __version__, db
from vinci_scraper.client import MissingContactError, resolve_contact, user_agent
from vinci_scraper.config import DEFAULT_CONFIG, Config, load_config
from vinci_scraper.fetch import Fetcher
from vinci_scraper.sitemap import seed_urls

DEFAULT_DB = "data/vinci.sqlite"


def cmd_config_check(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        print(f"invalid config {args.config}:\n{exc}")
        return 1
    try:
        print(f"user-agent: {user_agent(resolve_contact(config))}")
    except MissingContactError as exc:
        print(f"warning: {exc}")
    for name, host in config.hosts.items():
        state = "enabled" if host.enabled else "disabled"
        print(f"{name}: {state}, {len(host.allow)} allowed / {len(host.deny)} denied prefixes")
    for url in args.urls:
        frequency = config.frequency_for(url)
        print(
            f"{'ALLOW' if frequency else 'DENY '} {url}" + (f" ({frequency})" if frequency else "")
        )
    return 0


def cmd_db_migrate(args: argparse.Namespace) -> int:
    with closing(db.connect(args.db)) as conn:
        applied = db.migrate(conn)
        version = db.schema_version(conn)
    if applied:
        print(f"applied migrations: {', '.join(map(str, applied))} (schema version {version})")
    else:
        print(f"already up to date (schema version {version})")
    return 0


def _positive_int(value: str) -> int:
    if not value.isdigit() or int(value) < 1:
        raise argparse.ArgumentTypeError(f"must be a positive integer: {value!r}")
    return int(value)


def cmd_crawl(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    hosts = [args.host] if args.host else [n for n, h in config.hosts.items() if h.enabled]
    for host in hosts:
        if host not in config.hosts or not config.hosts[host].enabled:
            print(f"unknown or disabled host: {host}")
            return 1
    try:
        resolve_contact(config)
    except MissingContactError as exc:
        print(exc)
        return 1
    if args.dry_run:
        asyncio.run(_crawl(config, hosts, args.max_pages, None))
        return 0
    with closing(db.connect(args.db)) as conn:
        db.migrate(conn)
        asyncio.run(_crawl(config, hosts, args.max_pages, conn))
        conn.commit()
    return 0


async def _crawl(
    config: Config, hosts: list[str], max_pages: int | None, conn: sqlite3.Connection | None
) -> None:
    """Seed from the sitemaps, then fetch the pages (logged to fetch_log), or only list them."""
    async with Fetcher(config, log_db=conn) as fetcher:
        urls = [url for host in hosts for url in await seed_urls(fetcher, host)][:max_pages]
        if conn is None:  # dry run
            print("\n".join(urls))
            return
        # shortcut: pages are fetched but not stored yet; storing them is SCR-20/SCR-28.
        results = await asyncio.gather(*map(fetcher.fetch, urls), return_exceptions=True)
        for url, result in zip(urls, results, strict=True):
            if isinstance(result, Exception):  # one failed page must not stop the run
                print(f"error {url}: {type(result).__name__}: {result}")
            else:
                print(f"{result.status_code} {url}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vinci", description=__doc__.splitlines()[0])
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")

    db_parser = commands.add_parser("db", help="manage the SQLite database")
    db_commands = db_parser.add_subparsers(dest="db_command", metavar="COMMAND", required=True)
    migrate = db_commands.add_parser("migrate", help="create or upgrade the schema")
    migrate.add_argument("--db", default=DEFAULT_DB, help=f"database path (default: {DEFAULT_DB})")
    migrate.set_defaults(handler=cmd_db_migrate)

    config_parser = commands.add_parser("config", help="inspect the host configuration")
    config_commands = config_parser.add_subparsers(
        dest="config_command", metavar="COMMAND", required=True
    )
    check = config_commands.add_parser(
        "check", help="validate the config; optionally test whether URLs are allowed"
    )
    check.add_argument("urls", nargs="*", metavar="URL", help="URLs to test against the allowlist")
    check.add_argument(
        "--config", default=DEFAULT_CONFIG, help=f"config path (default: {DEFAULT_CONFIG})"
    )
    check.set_defaults(handler=cmd_config_check)

    crawl = commands.add_parser("crawl", help="seed from the sitemaps and fetch the pages")
    crawl.add_argument("--host", help="crawl only this host (default: every enabled host)")
    crawl.add_argument("--max-pages", type=_positive_int, metavar="N", help="stop after N pages")
    crawl.add_argument("--dry-run", action="store_true", help="list the URLs, fetch no page")
    crawl.add_argument(
        "--config", default=DEFAULT_CONFIG, help=f"config path (default: {DEFAULT_CONFIG})"
    )
    crawl.add_argument("--db", default=DEFAULT_DB, help=f"database path (default: {DEFAULT_DB})")
    crawl.set_defaults(handler=cmd_crawl)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    return args.handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
