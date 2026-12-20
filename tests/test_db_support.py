import pytest

from db_support import UnsafeTestDatabaseError, load_test_database_url


def test_accepts_a_database_ending_in_test() -> None:
    url = "postgresql://u:p@db.invalid:5432/app_test"

    assert load_test_database_url({"TEST_DATABASE_URL": url}).reveal() == url


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:p@db.invalid/app_development",
        "postgresql://u:p@db.invalid/app_test_copy",
        # No database in the path: libpq falls back to PGDATABASE or the user.
        "postgresql://u:p@db.invalid",
        "postgresql://u:p@db.invalid/app_test?dbname=app_development",
    ],
)
def test_refuses_databases_that_may_hold_real_data(url: str) -> None:
    with pytest.raises(UnsafeTestDatabaseError):
        load_test_database_url({"TEST_DATABASE_URL": url})


def test_refuses_a_missing_url() -> None:
    with pytest.raises(UnsafeTestDatabaseError, match="not set"):
        load_test_database_url({})


def test_error_does_not_echo_the_url() -> None:
    url = "postgresql://u:s3cr3t-pw@db.invalid/app_development"

    with pytest.raises(UnsafeTestDatabaseError) as error:
        load_test_database_url({"TEST_DATABASE_URL": url})

    assert "s3cr3t-pw" not in str(error.value)
