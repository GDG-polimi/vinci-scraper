import pytest

from vinci_scraper import db
from vinci_scraper.versions import Outcome, content_hash, normalize, record_version

DAY1 = "2026-12-09T03:00:00Z"
DAY2 = "2026-12-10T03:00:00Z"
DAY3 = "2026-12-11T03:00:00Z"

TEXT_10 = "Bando Erasmus 2027\nScadenza: 10 gennaio"
TEXT_20 = "Bando Erasmus 2027\nScadenza: 20 gennaio"


@pytest.fixture
def conn():
    conn = db.connect(":memory:")
    db.migrate(conn)
    yield conn
    conn.close()


@pytest.fixture
def doc(conn):
    url = "https://www.polimi.it/erasmus"
    cur = conn.execute(
        "INSERT INTO documents (url, host, lang, doc_group, first_seen, last_seen)"
        " VALUES (?, 'www.polimi.it', 'it', ?, ?, ?)",
        (url, url, DAY1, DAY1),
    )
    return cur.lastrowid


def versions(conn, doc):
    rows = conn.execute(
        "SELECT text, fetched_at, is_current FROM versions WHERE document_id = ? ORDER BY id",
        (doc,),
    )
    return [tuple(row) for row in rows]


def last_seen(conn, doc):
    return conn.execute("SELECT last_seen FROM documents WHERE id = ?", (doc,)).fetchone()[0]


def test_normalize_ignores_case_spaces_and_noise_lines():
    a = "Scadenza:  10 Gennaio\nPagina generata il 08/12/2026 alle 03:12"
    b = "scadenza: 10 gennaio\n\nPagina generata il 09/12/2026 alle 03:10"
    assert normalize(a) == normalize(b) == "scadenza: 10 gennaio"
    assert content_hash(a) == content_hash(b)


def test_a_real_edit_changes_the_hash():
    assert content_hash(TEXT_10) != content_hash(TEXT_20)


def test_first_check_is_new(conn, doc):
    assert record_version(conn, doc, TEXT_10, now=DAY1) is Outcome.NEW
    assert versions(conn, doc) == [(TEXT_10, DAY1, 1)]


def test_same_text_only_updates_last_seen(conn, doc):
    record_version(conn, doc, TEXT_10, now=DAY1)
    noisy = TEXT_10.upper() + "\nPagina generata il 10/12/2026"
    assert record_version(conn, doc, noisy, now=DAY2) is Outcome.UNCHANGED
    assert versions(conn, doc) == [(TEXT_10, DAY1, 1)]
    assert last_seen(conn, doc) == DAY2


def test_changed_text_adds_a_version_and_keeps_the_old_one(conn, doc):
    record_version(conn, doc, TEXT_10, now=DAY1)
    assert record_version(conn, doc, TEXT_20, now=DAY2) is Outcome.CHANGED
    assert versions(conn, doc) == [(TEXT_10, DAY1, 0), (TEXT_20, DAY2, 1)]


def test_going_back_to_an_old_text_makes_that_version_current_again(conn, doc):
    record_version(conn, doc, TEXT_10, now=DAY1)
    record_version(conn, doc, TEXT_20, now=DAY2)
    assert record_version(conn, doc, TEXT_10, now=DAY3) is Outcome.CHANGED
    assert versions(conn, doc) == [(TEXT_10, DAY1, 1), (TEXT_20, DAY2, 0)]
    assert last_seen(conn, doc) == DAY3
