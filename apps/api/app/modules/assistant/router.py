import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.models import AdminAccount
from app.db.session import get_session
from app.modules.assistant.repository import AssistantContext, AssistantRepository
from app.modules.assistant.schemas import (
    AssistantChatRequest,
    AssistantChatResponse,
    AssistantConfirmResponse,
)
from app.modules.assistant.service import (
    answer_question,
    confirm_proposal,
    enforce_chat_rate_limit,
)
from app.modules.system_config.security import require_admin

router = APIRouter(prefix="/assistant", tags=["assistant"])
SessionDep = Annotated[Session, Depends(get_session)]
AdminDep = Annotated[AdminAccount, Depends(require_admin)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


# One wall-clock budget spans all model calls, fallbacks and read-only SQL steps.
_CHAT_TIMEOUT_SECONDS = 150


def _load_context(engine: Engine, question: str) -> AssistantContext:
    with Session(engine) as reader:
        return AssistantRepository(reader).build_context(question)


@router.post("/chat", response_model=AssistantChatResponse)
async def chat(
    payload: AssistantChatRequest,
    session: SessionDep,
    settings: SettingsDep,
    account: AdminDep,
) -> AssistantChatResponse:
    owner_id = account.id
    enforce_chat_rate_limit(owner_id)
    question = payload.messages[-1].content.strip()
    engine = session.get_bind().engine
    # Authentication is complete. Never hold a pooled connection during inference.
    session.close()
    context = await asyncio.to_thread(_load_context, engine, question)
    try:
        async with asyncio.timeout(_CHAT_TIMEOUT_SECONDS):
            return await answer_question(
                settings, payload.messages, context, owner_id, database_path=engine.url.database
            )
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail="助手响应超时，请缩小问题范围") from exc


@router.post("/proposals/{proposal_id}/confirm", response_model=AssistantConfirmResponse)
def confirm(
    proposal_id: str,
    session: SessionDep,
    account: AdminDep,
) -> AssistantConfirmResponse:
    message, target_type, target_id = confirm_proposal(session, account.id, proposal_id)
    return AssistantConfirmResponse(
        message=message,
        target_type=target_type,
        target_id=target_id,
    )
