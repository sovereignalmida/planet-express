"""planet_express/core/one_shot.py: done is not down, and unknown is not done."""

import pytest

from planet_express.core.one_shot import awaited_for_completion, is_finished_one_shot


@pytest.mark.parametrize("state, exit_code, policy, awaited, expected", [
    ("exited", 0, "no", True, True),
    ("exited", "0", "", True, True),
    ("exited", "0", "on-failure", True, True),
    ("exited", " 0 ", "NO", True, True),
    # restart "no" alone is not a one-shot: casa_boot-started hosts run most services that way
    ("exited", 0, "no", False, False),
    ("exited", 0, "unless-stopped", True, False),
    ("exited", 0, "always", True, False),
    ("exited", 1, "no", True, False),
    ("exited", 137, "no", True, False),
    ("exited", None, "no", True, False),
    ("exited", 0, None, True, False),
    ("running", 0, "no", True, False),
    ("created", 0, "no", True, False),
    ("dead", 0, "no", True, False),
    (None, 0, "no", True, False),
])
def test_is_finished_one_shot(state, exit_code, policy, awaited, expected):
    assert is_finished_one_shot(
        state=state, exit_code=exit_code, restart_policy=policy, awaited=awaited,
    ) is expected


def test_awaited_for_completion_reads_compose_depends_on_labels():
    """The label as Compose wrote it on CASA_BONDERY_API (2026-11-30)."""
    api = ("bondery-buckets:service_completed_successfully:false,bondery-db:service_healthy:false,"
           "bondery-redis:service_healthy:false,bondery-mail:service_started:false,"
           "bondery-migrate:service_completed_successfully:false")
    assert awaited_for_completion([api, "bondery-db:service_healthy:false", "-", "", "<no value>", None,
                                   ":service_completed_successfully:false", "garbage"]) == {
        "bondery-buckets", "bondery-migrate"}
