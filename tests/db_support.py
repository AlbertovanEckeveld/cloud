"""Picks the test database, refusing anything that could be real data.

Tests empty and rebuild the database they run on; pointing them at the
development or production database would destroy it.
"""

from collections.abc import Mapping
from urllib.parse import parse_qs, urlsplit

from cloud.core.config import Secret

TEST_DATABASE_SUFFIX = "_test"


class UnsafeTestDatabaseError(Exception):
    """TEST_DATABASE_URL is missing or does not name a throwaway database."""


def load_test_database_url(environ: Mapping[str, str]) -> Secret:
    url = environ.get("TEST_DATABASE_URL", "")
    if not url:
        raise UnsafeTestDatabaseError("TEST_DATABASE_URL is not set (see .env.example)")
    parts = urlsplit(url)
    # libpq lets ?dbname= override the path, which would bypass the name check.
    if "dbname" in parse_qs(parts.query):
        raise UnsafeTestDatabaseError("TEST_DATABASE_URL must not set ?dbname=")
    if not parts.path.lstrip("/").endswith(TEST_DATABASE_SUFFIX):
        raise UnsafeTestDatabaseError(
            f"TEST_DATABASE_URL must name a database ending in {TEST_DATABASE_SUFFIX}"
        )
    return Secret(url)
