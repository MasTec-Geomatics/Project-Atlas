"""Tables in the ``public`` schema: sources and load bookkeeping (ADR 0018)."""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from src.core.database import ReferenceBase


class Source(ReferenceBase):
    """Where a layer comes from and how to read it.

    A source with no ``state`` is federal and covers every state. A source with a
    ``state`` covers only that state. A layer can have several sources for one state,
    such as one per county. A load uses the layer's sources for the state if it has any,
    otherwise its federal sources. A federal-only load uses only the federal sources.

    A ``share`` source is a GoAnywhere share page. Its ``file_name`` picks the files to
    load, such as ``pipeline{county}.zip``, and its ``source_layer`` names the layer in
    each, such as ``pipe{county}l``.
    """

    __tablename__ = "sources"
    __table_args__ = (
        Index(None, "layer", "state"),
        CheckConstraint("access_type IN ('file', 'service', 'share')", name="access_type"),
        {"schema": "public"},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    layer: Mapped[str]
    state: Mapped[str | None]
    download_url: Mapped[str]
    access_type: Mapped[str]
    format: Mapped[str]
    source_layer: Mapped[str | None]
    file_name: Mapped[str | None]
    keep: Mapped[dict[str, list[str]] | None] = mapped_column(JSONB)
    clip_to_state: Mapped[bool] = mapped_column(server_default="false")
    license: Mapped[str | None]
    attribution: Mapped[str | None]
    is_enabled: Mapped[bool] = mapped_column(server_default="true")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class LoadRun(ReferenceBase):
    """One row per load of a layer for a state.

    A load is ``queued`` from the moment it's asked for until it has room to start, then
    ``running``, then ``succeeded``, ``failed``, or ``canceled``.

    While a load is running, ``stage`` is ``downloading``, ``unzipping``, ``copying`` (into
    staging), or ``swapping`` (into the final table). ``progress_done`` and
    ``progress_total`` say how far along the stage is: bytes while downloading or
    unzipping, percent while copying, and nothing while swapping. ``progress_total`` is
    also empty while downloading when the source doesn't say the file's size. The stage and
    its progress are cleared when the load ends.

    ``federal_only`` says whether the load left out the state's own sources, so a change
    check compares ``source_version`` with the same sources.
    """

    __tablename__ = "load_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed', 'canceled')", name="status"
        ),
        CheckConstraint(
            "stage IN ('downloading', 'unzipping', 'copying', 'swapping')", name="stage"
        ),
        Index("load_runs_layer_state_started_idx", "layer", "state", "started_at"),
        {"schema": "public"},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    layer: Mapped[str]
    state: Mapped[str]
    federal_only: Mapped[bool] = mapped_column(server_default="false")
    status: Mapped[str]
    stage: Mapped[str | None]
    progress_done: Mapped[int | None] = mapped_column(BigInteger)
    progress_total: Mapped[int | None] = mapped_column(BigInteger)
    source_version: Mapped[str | None]
    rows_loaded: Mapped[int | None]
    error: Mapped[str | None]
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SourceCheck(ReferenceBase):
    """One row per change check of a layer's source for a state.

    ``load_run_id`` is the load whose version was checked. The result says nothing about
    any later load. It's empty when the result no longer counts: the check is from before
    this was recorded, or a later check found the load has no file source anymore.
    """

    __tablename__ = "source_checks"
    __table_args__ = (
        Index(None, "layer", "state", "checked_at"),
        Index(None, "load_run_id"),
        {"schema": "public"},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    layer: Mapped[str]
    state: Mapped[str]
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    source_version: Mapped[str | None]
    update_available: Mapped[bool]
    error: Mapped[str | None]
    load_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("public.load_runs.id", ondelete="CASCADE")
    )
