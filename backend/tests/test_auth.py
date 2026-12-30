import httpx
import pytest

from app.api.dependencies import get_github
from app.api.routes.auth import _make_access_token
from app.core.metrics import start_metrics_server
from app.main import app
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository
from app.models.user import User

# How a user logs in, and the webhook, which checks GitHub's signature.
OPEN = {
    ("GET", "/api/v1/auth/github/login"),
    ("GET", "/api/v1/auth/github/callback"),
    ("POST", "/api/v1/auth/token"),
}


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def routes(found, prefix=""):
    """Every (method, path), also inside routers that FastAPI keeps nested."""
    for route in found:
        inner = getattr(route, "original_router", None) or getattr(route, "router", None)
        if getattr(route, "methods", None):
            for method in route.methods - {"HEAD", "OPTIONS"}:
                yield method, prefix + route.path
        elif inner is not None:
            yield from routes(inner.routes, prefix)
        else:
            raise AssertionError(f"Unknown route type {route!r}")


async def test_every_endpoint_refuses_strangers(db):
    checked = set()
    async with client() as http:
        for method, path in set(routes(app.routes)) - OPEN:
            for headers in ({}, {"Authorization": "Bearer nonsense"}):
                reply = await http.request(
                    method, path.replace("{repository_id}", "1"), headers=headers, json={}
                )
                assert reply.status_code == 401, (method, path, reply.status_code)
            checked.add(path)
        assert (await http.get("/docs")).status_code == 404
        assert (await http.get("/openapi.json")).status_code == 404
    assert checked >= {
        "/", "/health", "/metrics", "/api/v1/webhooks/github", "/api/v1/auth/me",
        "/api/v1/repositories", "/api/v1/repositories/{repository_id}",
        "/api/v1/installations", "/api/v1/billing", "/api/v1/billing/orders",
        "/api/v1/billing/webhook",
    }  # fmt: skip


@pytest.fixture
async def users(db):
    """Two people, each with one repository."""
    made = []
    for number in (1, 2):
        user = User(github_user_id=number, github_login=f"user{number}")
        installation = GitHubInstallation(
            github_installation_id=number, account_id=number,
            account_login=f"user{number}", account_type="User",
        )  # fmt: skip
        db.add_all([user, installation])
        await db.flush()
        repository = Repository(
            github_repo_id=number, installation_id=installation.id, name=f"r{number}",
            full_name=f"user{number}/r{number}", owner=f"user{number}", url="u",
        )  # fmt: skip
        db.add(repository)
        await db.commit()
        made.append((repository.id, {"Authorization": f"Bearer {_make_access_token(user)}"}))
    return made


class GitHub:
    async def list_installation_repositories(self, installation_id):
        raise httpx.ConnectError("GitHub is down")


async def test_users_see_only_their_own_repositories(users):
    (mine, headers), (theirs, _) = users
    app.dependency_overrides[get_github] = GitHub
    async with client() as http:
        listed = (await http.get("/api/v1/repositories", headers=headers)).json()
        assert [r["full_name"] for r in listed] == ["user1/r1"]
        assert (await http.get(f"/api/v1/repositories/{mine}", headers=headers)).status_code == 200
        assert (await http.get(f"/api/v1/repositories/{theirs}", headers=headers)).status_code == 404
        for part in ("pull-requests", "reviews"):
            url = f"/api/v1/repositories/{theirs}/{part}"
            assert (await http.get(url, headers=headers)).status_code == 404
        assert (await http.get("/health", headers=headers)).json()["status"] == "ok"


@pytest.fixture(autouse=True)
def _overrides():
    yield
    app.dependency_overrides.clear()


async def test_metrics_token(db):
    good = {"Authorization": "Bearer metrics-secret"}
    async with client() as http:
        assert "codeowl_reviews" in (await http.get("/metrics", headers=good)).text
    server = start_metrics_server(0)
    url = f"http://127.0.0.1:{server.server_port}/metrics"
    async with httpx.AsyncClient() as http:
        assert (await http.get(url)).status_code == 401
        assert (await http.get(url, headers=good)).status_code == 200
    server.shutdown()
