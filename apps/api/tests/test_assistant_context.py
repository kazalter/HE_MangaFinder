import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.base import Base
from app.db.models import (
    Author,
    AuthorWork,
    CatalogEvent,
    Work,
    WorkGroup,
    WorkGroupMember,
    WorkSource,
)
from app.modules.assistant import router
from app.modules.assistant.schemas import AssistantChatRequest, AssistantProposalOutput
from app.modules.assistant.service import _make_proposal, confirm_proposal


@pytest.fixture
def engine(tmp_path):
    db = create_engine(f"sqlite:///{tmp_path / 'library.db'}")
    Base.metadata.create_all(db)
    with Session(db) as s:
        s.add(Author(id=1, name="Demo artist"))
        for i in range(1, 21):
            group = WorkGroup(id=i, title=f"Demo volume {i}")
            work = Work(id=i, title=f"Edition {i}", cover_url=f"https://test/{i}.png")
            group.members.append(WorkGroupMember(work=work))
            work.sources.append(
                WorkSource(provider="local", external_id=str(i), source_url=f"https://test/{i}")
            )
            s.add(group)
            s.add(AuthorWork(author_id=1, work_id=i))
            s.add(
                CatalogEvent(
                    author_id=1,
                    work_id=i,
                    group_id=i,
                    provider="local",
                    external_id=str(i),
                    title=work.title,
                    event_type="work_discovered",
                )
            )
        s.commit()
    try:
        yield db
    finally:
        db.dispose()


@pytest.mark.parametrize("field", ["cover_work_id", "preferred_work_id"])
def test_detached_context_and_revision_check(engine, field):
    queries = []
    event.listen(engine, "before_cursor_execute", lambda *args: queries.append(args[2]))
    context = router._load_context(engine, "Demo artist")
    assert len(queries) <= 18
    assert len(context.data["catalog_works"]) == 20
    assert context.data["catalog_works"][0]["authors"] == ["Demo artist"]
    discovery = context.data["catalog_discoveries"][0]
    assert discovery["catalog_title"].startswith("Demo volume")
    assert context.citations[discovery["citation_index"]]["url"].startswith("https://test/")
    raw = AssistantProposalOutput(
        kind="update_work_metadata", target_id=1, patch={field: 1}, reason="Test"
    )
    proposal = _make_proposal(raw, context, 1)
    assert proposal and "Edition 1" in proposal.changes[0].after
    with Session(engine) as s:
        confirm_proposal(s, 1, proposal.id)
    with Session(engine) as s:
        assert s.get(WorkGroup, 1).manual_metadata[field] == 1
    with Session(engine) as s, pytest.raises(HTTPException) as exc:
        stale = _make_proposal(raw, context, 1)
        confirm_proposal(s, 1, stale.id)
    assert exc.value.status_code == 409


async def test_chat_releases_connections_and_bounds_inference(engine, monkeypatch):
    connections = []

    async def slow(*args, **kwargs):
        connections.append(engine.pool.checkedout())
        await asyncio.sleep(5)

    monkeypatch.setattr(router, "_CHAT_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(router, "answer_question", slow)
    payload = AssistantChatRequest(messages=[{"role": "user", "content": "Demo artist"}])
    with Session(engine) as s, pytest.raises(HTTPException) as exc:
        s.get(Author, 1)
        await router.chat(payload, s, Settings(), SimpleNamespace(id=222))
    assert exc.value.status_code == 504
    assert connections == [0]
