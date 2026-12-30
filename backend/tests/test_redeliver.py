import httpx

from app.core import github_client
from app.core.github_client import GitHubClient
from worker.redeliver import redeliver_failed


def delivery(number, guid, status, at="2999-01-01T00:00:00Z"):
    return {"id": number, "guid": guid, "status_code": status, "delivered_at": at}


async def test_resends_only_what_never_succeeded(monkeypatch):
    pages = {
        None: [delivery(9, "fixed", 200), delivery(8, "failed", 503), delivery(7, "fixed", 502)],
        "2": [delivery(n, "hopeless", 401) for n in (6, 5, 4, 3)]
        + [delivery(1, "old", 500, "2000-01-01T00:00:00Z")],
    }
    resent = []

    def answer(request):
        if request.method == "POST":
            resent.append(request.url.path)
            return httpx.Response(202, json={})
        page = request.url.params.get("cursor")
        link = {"link": '<http://github.test/app/hook/deliveries?cursor=2>; rel="next"'}
        return httpx.Response(200, json=pages[page], headers={} if page else link)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        github_client.httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(answer), **kw),
    )  # fmt: skip

    class Auth:
        def generate_jwt(self):
            return "jwt"

    assert await redeliver_failed(GitHubClient(Auth())) == 1
    assert resent == ["/app/hook/deliveries/8/attempts"]
