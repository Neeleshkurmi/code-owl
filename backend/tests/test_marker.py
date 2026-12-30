from app.services.github_review_service import run_marker
from tests.test_findings import finding


def test_two_databases_with_the_same_run_id_do_not_collide():
    here, there = [finding()], [finding(message="Something else")]
    assert run_marker(1, "h1", here) == run_marker(1, "h1", list(here))
    assert run_marker(1, "h1", here) != run_marker(1, "h1", there)
