import httpx
import pytest
from sqlalchemy import select

from app.api.dependencies import get_github
from app.api.routes import auth
from app.main import app
from app.models.github_installation import GitHubInstallation
from app.models.user import User
from app.services.credits import grant
from tests.fakes import FakeLLM
from tests.test_processor import github as pull_request_hub
from tests.test_queue import send
from worker.review_processor import ReviewProcessor


def installation(number, account, login, kind="User"):
    return {"id": number, "account": {"id": account, "login": login, "type": kind}}


def repo(number, name):
    owner = name.split("/")[0]
    return {"id": number, "name": name.split("/")[1], "full_name": name,
            "owner": {"login": owner}, "html_url": f"https://github.com/{name}"}  # fmt: skip


class Hub:
    def __init__(self):
        self.installed = {
            ("me", "users"): installation(10, 1, "me"),
            ("org", "orgs"): installation(20, 2, "org", "Organization"),
        }
        self.repositories = {
            10: [repo(1, "me/a"), repo(2, "me/b")],
            20: [repo(3, "org/c")],
        }

    async def find_installation(self, account, kind="users"):
        return self.installed.get((account, kind))

    async def list_installation_repositories(self, installation_id):
        return self.repositories[installation_id]


@pytest.fixture
def hub(monkeypatch):
    hub = Hub()
    hub.roles = {"org": "admin", "other": "member"}
    app.dependency_overrides[get_github] = lambda: hub

    def github(request):
        path = request.url.path
        if path == "/login/oauth/access_token":
            return httpx.Response(200, json={"access_token": "t"})
        if path == "/user":
            return httpx.Response(200, json={"id": 1, "login": "me", "email": "me@test"})
        assert path == "/user/memberships/orgs"
        return httpx.Response(200, json=[
            {"role": role, "organization": {"login": name}} for name, role in hub.roles.items()
        ])  # fmt: skip

    real = httpx.AsyncClient
    monkeypatch.setattr(
        auth.httpx, "AsyncClient",
        lambda **kw: real(**kw) if "transport" in kw else real(transport=httpx.MockTransport(github)),
    )  # fmt: skip
    yield hub
    app.dependency_overrides.clear()


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test")


async def login(http):
    """The whole way: GitHub, the callback, and the one-time code."""
    start = await http.get("/api/v1/auth/github/login")
    asked = httpx.URL(start.headers["location"]).params
    assert "read:org" in asked["scope"]
    back = await http.get(
        "/api/v1/auth/github/callback", params={"code": "x", "state": asked["state"]}
    )
    assert back.status_code == 302, back.text
    code = httpx.URL(back.headers["location"]).params["code"]
    token = await http.post("/api/v1/auth/token", json={"code": code})
    again = await http.post("/api/v1/auth/token", json={"code": code})
    assert again.status_code == 401
    return {"Authorization": f"Bearer {token.json()['access_token']}"}


async def names(http, headers):
    reply = await http.get("/api/v1/repositories", headers=headers)
    return [item["full_name"] for item in reply.json()]


async def test_login_shows_repositories_where_the_app_is_installed(db, hub):
    async with client() as http:
        headers = await login(http)
        found = (await http.get("/api/v1/installations", headers=headers)).json()
        assert [i["account_login"] for i in found["installations"]] == ["me", "org"]
        assert await names(http, headers) == ["me/a", "me/b", "org/c"]
        hub.repositories[10].pop()  # The user removed a repository from the App.
        assert await names(http, headers) == ["me/a", "org/c"]


async def test_a_former_admin_loses_the_organisation(db, hub):
    async with client() as http:
        await login(http)
        hub.roles["org"] = "member"
        assert await names(http, await login(http)) == ["me/a", "me/b"]


async def test_an_organisation_without_credits_stays_closed(db, hub):
    hub.installed["org", "orgs"]["account"]["id"] = 77
    async with client() as http:
        headers = await login(http)
        assert await names(http, headers) == ["me/a", "me/b"]
        await grant(db, 77, 1)
        assert await names(http, headers) == ["me/a", "me/b", "org/c"]


async def test_installing_and_removing_the_app(db, redis, hub):
    hub.installed.clear()
    async with client() as http:
        headers = await login(http)
        assert await names(http, headers) == []
        event = {"action": "created", "installation": installation(20, 2, "org", "Organization"),
                 "sender": {"id": 1}}  # fmt: skip
        for _ in range(2):
            assert (await send(event, name="installation")).status_code == 200
        assert await names(http, headers) == ["org/c"]
        await send({**event, "action": "deleted"}, name="installation")
        assert await names(http, headers) == []
    assert (await db.scalar(select(GitHubInstallation))).is_active is False


async def test_reviews_of_a_repository(db, job, hub):
    # The pull request belongs to repository 99 of account 1.
    await ReviewProcessor(pull_request_hub(), FakeLLM()).process(db, job)
    db.add(User(github_user_id=1, github_login="me"))
    await db.commit()
    hub.installed = {("me", "users"): installation(7, 1, "acme")}
    hub.repositories = {7: [repo(99, "acme/shop")]}
    async with client() as http:
        headers = await login(http)
        found = (await http.get("/api/v1/repositories", headers=headers)).json()[0]
        base = f"/api/v1/repositories/{found['id']}"
        pull = (await http.get(f"{base}/pull-requests", headers=headers)).json()[0]
        assert (pull["number"], pull["last_review_status"], pull["findings"]) == (5, "COMPLETED", 1)
        review = (await http.get(f"{base}/reviews?pull_request=5", headers=headers)).json()[0]
        assert review["findings"][0]["line"] == 11 and review["commit_sha"] == "h1"
        assert (await http.get(f"{base}/reviews?pull_request=6", headers=headers)).json() == []
