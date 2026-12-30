import re

from app.core.github_client import DiffTooLarge
from app.schemas.review import AgentFinding, AgentOutput
from app.services.llm import Usage


class FakeAuth:
    async def get_installation(self, installation_id):
        return {
            "id": installation_id,
            "account": {"id": 1, "login": "acme", "type": "Organization"},
        }


class FakeGitHub:
    """Holds one pull request. diffs maps (base, head) to a diff."""

    def __init__(self, diffs, head="h1", base="b0"):
        self.github_app_auth = FakeAuth()
        self.diffs, self.head, self.base = diffs, head, base
        self.base_ref, self.state, self.status = "main", "open", "ahead"
        self.reviews, self.comments = [], []
        self.fail_after_post = False

    async def get_pull_request(self, *_):
        return {
            "id": 1234, "number": 5, "title": "Change", "body": None, "state": self.state,
            "html_url": "https://github.com/acme/shop/pull/5",
            "base": {"ref": self.base_ref, "sha": self.base},
            "head": {"ref": "feature", "sha": self.head},
        }  # fmt: skip

    async def compare(self, _i, _o, _r, base, head):
        return {"status": self.status, "files": []}

    async def compare_diff(self, _i, _o, _r, base, head):
        diff = self.diffs[base, head]
        if diff is None:
            raise DiffTooLarge()
        return diff

    async def get_pull_request_reviews(self, *_):
        return self.reviews

    async def get_pull_request_review_comments(self, *_):
        return self.comments

    async def create_pull_request_review(self, *_, commit_sha, body, comments):
        self.reviews.append({"body": body, "commit_id": commit_sha, "comments": comments})
        self.comments.extend(comments)
        if self.fail_after_post:
            self.fail_after_post = False
            raise TimeoutError("GitHub did not answer in time")
        return {"id": len(self.reviews)}


class FakeLLM:
    """Reports every added line that contains "BUG" through the bugs agent."""

    def __init__(self, fail=()):
        self.prompts, self.fail = [], set(fail)

    async def review(self, agent, system, prompt):
        self.prompts.append((agent, prompt))
        if agent in self.fail:
            raise RuntimeError("model down")
        findings = []
        path = None
        for line in prompt.split("\n"):
            if line.startswith("--- "):
                path = line[4:].split("  (")[0]
            match = re.match(r"\s*(\d+) \+ (.*BUG (\w+).*)", line)
            if match and agent == "bugs":
                findings.append(
                    AgentFinding(
                        file=path, line=int(match[1]), evidence=match[2], severity="high",
                        message=f"The {match[3]} value breaks here", confidence=0.9,
                    )  # fmt: skip
                )
        return AgentOutput(findings=findings), Usage(100, 10, 0.5)
