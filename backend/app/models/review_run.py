from datetime import datetime

from sqlalchemy import DateTime, Float, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.database import Base


class ReviewRun(Base) :
    __tablename__ = "review_runs"

    __table_args__ = (
        UniqueConstraint(
            "pull_request_id",
            "commit_sha",
            name= "uq_review_runs_pull_request_commit",
        ),
    )

    id : Mapped[int] = mapped_column(
        primary_key=True,
        autoincrement=True,
    )

    pull_request_id : Mapped[int] = mapped_column(
        ForeignKey("pull_requests.id"),
        nullable=False,
    )

    status : Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="PENDING",
    )

    commit_sha : Mapped[str] = mapped_column(
        String(100),
        nullable=False,
    )

    started_at : Mapped[datetime | None] = mapped_column(
        DateTime,
        nullable=True,
    )

    completed_at : Mapped[datetime | None] = mapped_column(
        DateTime,
        nullable=True,
    )

    error_message : Mapped[str | None] = mapped_column(
        String(2000),
        nullable=True,
    )

    # Together with commit_sha these say exactly which diff was reviewed.
    base_sha: Mapped[str | None] = mapped_column(String(100), nullable=True)
    base_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # "full" or "incremental"
    mode: Mapped[str | None] = mapped_column(String(20), nullable=True)

    prompt_tokens: Mapped[int | None] = mapped_column(nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(nullable=True)
    llm_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)

    # Credits held for this run. Back to 0 when it is refunded.
    credits_charged: Mapped[int] = mapped_column(default=0, server_default="0")

    pull_request : Mapped["PullRequest"] = relationship(
        back_populates="review_runs",
    )

    reviews : Mapped[list["Review"]] = relationship(
        back_populates="review_run",
        cascade="all, delete-orphan",
    )