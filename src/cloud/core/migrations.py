"""Forward-only schema migrations from plain SQL files.

Each file `NNN_description.sql` runs once, in its own transaction, in version
order. Applied migrations are recorded with a SHA-256 checksum, so a file
changed after it ran is detected instead of silently diverging from the
database. Run with `make migrate`.
"""

import asyncio
import hashlib
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.config import ConfigError, load_database_url

FILE_NAME = re.compile(r"(?P<version>\d{3})_[a-z0-9_]+\.sql")
# Arbitrary fixed key: every runner takes this PostgreSQL advisory lock, so two
# deploys can never migrate at the same time.
LOCK_KEY = 727_001
# The newest migration this code was written for; the app refuses to start
# on any other (check_schema_version). A test keeps it equal to the newest
# file in migrations/, so a new migration cannot be forgotten here.
SCHEMA_VERSION = 17

CREATE_HISTORY = b"""
CREATE TABLE IF NOT EXISTS schema_migrations (
    id integer PRIMARY KEY,  -- the migration's version number
    name text NOT NULL,
    checksum text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
)
"""


class MigrationError(Exception):
    """The migration files or the recorded history are inconsistent."""


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    sql: bytes
    checksum: str


def discover(directory: Path) -> list[Migration]:
    if not directory.is_dir():
        raise MigrationError(f"{directory} is not a directory")
    migrations = [_read(path) for path in directory.iterdir()]
    migrations.sort(key=lambda m: m.version)
    for expected, migration in enumerate(migrations, start=1):
        if migration.version != expected:
            # Catches both duplicates and gaps: versions must be 1, 2, 3, ...
            raise MigrationError(
                f"expected migration {expected:03d}, found {migration.name}"
            )
    return migrations


def _read(path: Path) -> Migration:
    # Symlinks are refused so a migration can never come from outside the
    # directory.
    match = FILE_NAME.fullmatch(path.name)
    if match is None or path.is_symlink() or not path.is_file():
        raise MigrationError(f"unexpected file in migrations directory: {path.name}")
    sql = path.read_bytes()
    return Migration(
        version=int(match["version"]),
        name=path.stem,
        sql=sql,
        checksum=hashlib.sha256(sql).hexdigest(),
    )


async def migrate(
    conn: AsyncConnection[TupleRow], migrations: Sequence[Migration]
) -> list[Migration]:
    """Apply the pending migrations; return the ones applied."""
    if not conn.autocommit:
        raise MigrationError("migrate needs an autocommit connection")
    await conn.execute("SELECT pg_advisory_lock(%s)", [LOCK_KEY])
    try:
        await conn.execute(CREATE_HISTORY)
        pending = await _pending(conn, migrations)
        for migration in pending:
            async with conn.transaction():
                await conn.execute(migration.sql)
                await conn.execute(
                    "INSERT INTO schema_migrations (id, name, checksum)"
                    " VALUES (%s, %s, %s)",
                    [migration.version, migration.name, migration.checksum],
                )
        return pending
    finally:
        await conn.execute("SELECT pg_advisory_unlock(%s)", [LOCK_KEY])


async def _pending(
    conn: AsyncConnection[TupleRow], migrations: Sequence[Migration]
) -> list[Migration]:
    """Check the recorded history against the files; return what is left to run."""
    cursor = await conn.execute("SELECT id, name, checksum FROM schema_migrations")
    by_version = {m.version: m for m in migrations}
    applied: set[int] = set()
    for version, name, checksum in await cursor.fetchall():
        migration = by_version.get(version)
        if migration is None:
            raise MigrationError(f"applied migration {name} has no file")
        if migration.checksum != checksum:
            raise MigrationError(f"migration {name} was changed after it was applied")
        applied.add(version)
    return [m for m in migrations if m.version not in applied]


async def check_schema_version(conn: AsyncConnection[TupleRow], expected: int) -> None:
    """Refuse a database at any other version than `expected`.

    Behind: code would meet tables or checks that are not there yet. Ahead:
    older code would miss rules that the newer schema relies on.
    """
    cursor = await conn.execute("SELECT to_regclass('schema_migrations') IS NOT NULL")
    row = await cursor.fetchone()
    found = 0
    if row is not None and row[0]:
        cursor = await conn.execute(
            "SELECT coalesce(max(id), 0) FROM schema_migrations"
        )
        latest = await cursor.fetchone()
        found = 0 if latest is None else int(latest[0])
    if found != expected:
        raise MigrationError(
            f"the database is at migration {found:03d}, this code needs"
            f" {expected:03d}: run make migrate (with this code's migrations)"
        )


def main(directory: Path, environ: Mapping[str, str]) -> int:
    # Errors are reported as one line: tracebacks may show local values, and
    # the operator needs the reason, not the stack.
    try:
        database_url = load_database_url(environ)
        migrations = discover(directory)
        applied = asyncio.run(_run(database_url.reveal(), migrations))
    except (ConfigError, MigrationError, psycopg.Error) as error:
        print(f"migrate: {error}", file=sys.stderr)
        return 1
    for migration in applied:
        print(f"applied {migration.name}")
    print(f"up to date ({len(migrations)} migrations)")
    return 0


async def _run(url: str, migrations: Sequence[Migration]) -> list[Migration]:
    async with await AsyncConnection.connect(url, autocommit=True) as conn:
        return await migrate(conn, migrations)


if __name__ == "__main__":
    sys.exit(main(Path("migrations"), os.environ))
