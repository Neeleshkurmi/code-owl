import json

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


BROWSER = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
CALLBACK = "/api/v1/auth/github/callback"


@pytest.fixture
def github_login(monkeypatch):
    """GitHub's side of the login. A code works once, as on GitHub."""
    codes = {"good"}

    def answer(request):
        if request.url.path == "/login/oauth/access_token":
            code = json.loads(request.content)["code"]
            if code not in codes:
                return httpx.Response(200, json={"error": "bad_verification_code"})
            codes.remove(code)
            return httpx.Response(200, json={"access_token": "t"})
        if request.url.path == "/user":
            return httpx.Response(200, json={"id": 7, "login": "octo", "email": "o@x.test"})
        return httpx.Response(200, json=[])

    class FakeGitHub:
        async def find_installation(self, name, kind="users"):
            return {"id": 70, "account": {"id": 7, "login": "octo", "type": "User"}}

    real = httpx.AsyncClient
    monkeypatch.setattr(
        "app.api.routes.auth.httpx.AsyncClient",
        lambda **options: real(transport=httpx.MockTransport(answer), **options),
    )
    app.dependency_overrides[get_github] = FakeGitHub
    return lambda: real(
        transport=httpx.ASGITransport(app=app), base_url="https://test", headers=BROWSER
    )


async def test_login_from_start_to_dashboard(db, github_login):
    async with github_login() as http:
        start = await http.get("/api/v1/auth/github/login")
        state = httpx.URL(start.headers["location"]).params["state"]
        back = await http.get(CALLBACK, params={"code": "good", "state": state})
        target = httpx.URL(back.headers["location"])
        assert (target.host, target.path) == ("localhost", "/auth/callback")

        code = {"code": target.params["code"]}
        token = (await http.post("/api/v1/auth/token", json=code)).json()["access_token"]
        me = await http.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert me.json()["github_login"] == "octo"
        assert (await http.post("/api/v1/auth/token", json=code)).status_code == 401


async def test_failed_login_goes_to_the_dashboard(db, github_login):
    async with github_login() as http:
        start = await http.get("/api/v1/auth/github/login")
        state = httpx.URL(start.headers["location"]).params["state"]
        for params in ({"code": "used", "state": state}, {"code": "good", "state": "wrong"}):
            reply = await http.get(CALLBACK, params=params)
            assert reply.status_code == 302
            assert reply.headers["location"] == "http://localhost/auth/callback"


async def test_browsers_without_a_login_go_to_the_dashboard(db):
    async with client() as http:
        for path in ("/", "/health", "/api/v1/repositories"):
            reply = await http.get(path, headers=BROWSER)
            assert (reply.status_code, reply.headers["location"]) == (302, "http://localhost/login")
            assert not reply.content
        assert (await http.get("/", headers={"Accept": "*/*"})).status_code == 401
        assert (await http.post("/api/v1/billing/orders", headers=BROWSER, json={})).status_code == 401
