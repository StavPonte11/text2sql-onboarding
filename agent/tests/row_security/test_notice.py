"""What the user is told about the permissions that shaped their answer, and the stop on a repeated refusal."""

import pytest

from agent.row_security import acting_as, denied_table, notice
from agent.utils.query_result import run_query

from .test_live_enforcement import E, U, policies, rows  # noqa: F401  (fixtures and helpers)

SECRET = "memory.default.secret"


def test_no_notice_outside_a_request_or_without_enforcement():
    assert notice() is None
    with acting_as("alice"):
        assert notice() is None  # nothing has run yet


def test_notice_names_the_tables_that_were_filtered(policies):
    with acting_as("alice"):
        assert run_query(f"SELECT count(*) FROM {E}").success
        text = notice()
        assert (
            E in text and "see" in text.lower() and "אפשר" not in text
        )  # English and Hebrew sentences
        assert "שמותר לך לראות" in text
    assert notice() is None  # the request is over


def test_notice_is_absent_when_nothing_was_restricted(policies):
    with acting_as("alice"):
        assert run_query(f"SELECT count(*) FROM {U}").success  # no filter on units
        assert notice() is None


def test_notice_names_refused_tables_and_still_filtered_ones(policies):
    with acting_as("alice"):
        assert not run_query(f"SELECT * FROM {SECRET}").success
        assert run_query(f"SELECT count(*) FROM {E}").success
        text = notice()
        assert SECRET in text and E in text


def test_each_request_starts_clean(policies):
    with acting_as("alice"):
        run_query(f"SELECT count(*) FROM {E}")
    with acting_as("alice"):
        assert notice() is None


def test_the_notice_gives_no_row_counts_or_values(policies):
    with acting_as("alice"):
        run_query(f"SELECT id FROM {E}")
        text = notice()
    assert "SECRET" not in text and "south" not in text.lower()


@pytest.mark.parametrize(
    ("error", "table"),
    [
        (
            "ROW_SECURITY_REFUSED: no access to memory.default.secret. Rewording...",
            SECRET,
        ),
        (
            'TrinoUserError(type=USER_ERROR, name=ROW_SECURITY_REFUSED, message="no access to memory.demo.all_incidents", query_id=None)',
            "memory.demo.all_incidents",
        ),
        ("Table 'x' does not exist", None),
        ("write tables as catalog.schema.table (got 'events')", None),
        (None, None),
    ],
)
def test_denied_table_reads_only_a_refusal(error, table):
    assert denied_table(error) == table
