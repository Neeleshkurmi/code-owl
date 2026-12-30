import asyncio
import logging
import operator
from collections import Counter
from dataclasses import dataclass, field
from typing import Annotated, Protocol, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from app.core import metrics
from app.core.config import settings
from app.schemas.review import Finding
from app.services.diff_parser import Hunk
from app.services.findings import filter_findings
from app.services.llm import LLM, Usage
from app.services.prompts import (
    Batch,
    estimate_tokens,
    make_batches,
    system_prompt,
    user_prompt,
)

logger = logging.getLogger(__name__)


class ContextSource(Protocol):
    async def context_for(self, hunks: list[Hunk], budget: int) -> str: ...


class AllAgentsFailed(Exception):
    pass


@dataclass
class PipelineResult:
    findings: list[Finding]
    usage: Usage
    dropped: Counter = field(default_factory=Counter)
    skipped: list[Hunk] = field(default_factory=list)
    failed_agents: list[str] = field(default_factory=list)
    estimated_prompt_tokens: int = 0


class State(TypedDict, total=False):
    hunks: list[Hunk]
    comments: list[dict]
    batches: list[Batch]
    skipped: list[Hunk]
    prompts: list[str]
    # Written by agents running side by side, so these are appended, not replaced.
    raw: Annotated[list[Finding], operator.add]
    usage: Annotated[list[Usage], operator.add]
    failed: Annotated[list[str], operator.add]
    findings: list[Finding]
    dropped: Counter


class ReviewPipeline:
    def __init__(
        self,
        llm: LLM,
        agents: tuple[str, ...] | None = None,
        context: ContextSource | None = None,
        strict: bool = True,
    ):
        self.llm = llm
        self.agents = agents or tuple(
            name.strip() for name in settings.review_agents.split(",") if name.strip()
        )
        self.systems = {agent: system_prompt(agent) for agent in self.agents}
        self.context = context
        self.strict = strict
        self.graph = self._build()

    def _build(self):
        graph = StateGraph(State)
        graph.add_node("batch", self._batch)
        graph.add_node("add_context", self._add_context)
        graph.add_node("agent", self._agent)
        graph.add_node("merge", self._merge)
        graph.add_edge(START, "batch")
        graph.add_edge("batch", "add_context")
        graph.add_conditional_edges("add_context", self._fan_out, ["agent", "merge"])
        graph.add_edge("agent", "merge")
        graph.add_edge("merge", END)
        return graph.compile()

    @property
    def _context_budget(self) -> int:
        return settings.context_token_budget if self.context else 0

    def _batch(self, state: State) -> dict:
        overhead = max(estimate_tokens(text) for text in self.systems.values()) + 60
        budget = settings.prompt_token_budget - overhead - self._context_budget
        batches, skipped = make_batches(state["hunks"], budget, settings.max_batches)
        return {"batches": batches, "skipped": skipped}

    async def _add_context(self, state: State) -> dict:
        async def one(batch: Batch) -> str:
            if self.context is None:
                return user_prompt(batch, "")
            try:
                context = await self.context.context_for(batch.hunks, self._context_budget)
            except Exception:
                # A review without context beats no review.
                logger.exception("Codebase context failed")
                metrics.rag_failures.inc()
                context = ""
            return user_prompt(batch, context)

        return {"prompts": await asyncio.gather(*(one(b) for b in state["batches"]))}

    def _fan_out(self, state: State):
        sends = [
            Send("agent", {"agent": agent, "prompt": prompt})
            for prompt in state["prompts"]
            for agent in self.agents
        ]
        return sends or "merge"

    async def _agent(self, task: dict) -> dict:
        agent = task["agent"]
        # LangGraph throws away a whole parallel step if one branch raises, so a
        # failing agent has to be handled here.
        try:
            output, usage = await self.llm.review(agent, self.systems[agent], task["prompt"])
        except Exception:
            logger.exception("%s agent failed", agent)
            return {"failed": [agent]}
        return {
            "raw": [
                Finding(**finding.model_dump(), category=agent)
                for finding in output.findings
            ],
            "usage": [usage],
        }

    def _merge(self, state: State) -> dict:
        reviewed = [hunk for batch in state["batches"] for hunk in batch.hunks]
        findings, dropped = filter_findings(
            state.get("raw", []), reviewed, state["comments"], self.strict
        )
        return {"findings": findings, "dropped": dropped}

    async def run(self, hunks: list[Hunk], comments: list[dict]) -> PipelineResult:
        state = await self.graph.ainvoke({"hunks": hunks, "comments": comments})
        calls = len(state["prompts"]) * len(self.agents)
        failed = state.get("failed", [])
        if calls and len(failed) == calls:
            raise AllAgentsFailed("Every model call failed")
        return PipelineResult(
            findings=state["findings"],
            usage=sum(state.get("usage", []), Usage()),
            dropped=state["dropped"],
            skipped=state["skipped"],
            failed_agents=sorted(set(failed)),
            estimated_prompt_tokens=sum(
                estimate_tokens(prompt) + estimate_tokens(system)
                for prompt in state["prompts"]
                for system in self.systems.values()
            ),
        )
