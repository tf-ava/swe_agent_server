from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from ..auth import get_current_user
from ..config import settings
from ..database import get_db
from ..models import ACTIVE_STATUSES, AgentSession, Project, Task, User
from ..sandbox import remove_volume
from ..schemas import CurrentTask, SessionCreate, SessionDetail, SessionInfo
from .projects import get_user_project


router = APIRouter(tags=["会话"])


async def get_user_session(
    session_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> AgentSession:
    query = (
        select(AgentSession)
        .join(Project)
        .where(AgentSession.id == session_id, Project.user_id == user.id)
        .options(defer(AgentSession.patch))
    )
    session = await db.scalar(query)
    if session is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return session


async def current_task(db: AsyncSession, session_id: int) -> CurrentTask | None:
    query = select(Task.id, Task.status).where(
        Task.session_id == session_id, Task.status.in_(ACTIVE_STATUSES)
    )
    row = (await db.execute(query)).one_or_none()
    return CurrentTask.model_validate(row) if row else None


@router.post("/projects/{project_id}/sessions", status_code=201, response_model=SessionInfo)
async def create_session(
    data: SessionCreate,
    project: Project = Depends(get_user_project),
    db: AsyncSession = Depends(get_db),
):
    session = AgentSession(
        project_id=project.id,
        name=data.name,
        config=settings.session_defaults.model_dump(mode="json"),
    )
    db.add(session)
    await db.commit()
    return session


@router.get("/projects/{project_id}/sessions", response_model=list[SessionInfo])
async def list_sessions(
    project: Project = Depends(get_user_project),
    db: AsyncSession = Depends(get_db),
):
    query = (
        select(AgentSession)
        .where(AgentSession.project_id == project.id)
        .options(defer(AgentSession.patch))
        .order_by(AgentSession.id.desc())
    )
    return (await db.scalars(query)).all()


@router.get("/sessions/{session_id}")
async def get_session(
    session: AgentSession = Depends(get_user_session),
    db: AsyncSession = Depends(get_db),
) -> SessionDetail:
    detail = SessionDetail.model_validate(session)
    detail.current_task = await current_task(db, session.id)
    return detail


@router.get("/sessions/{session_id}/patch", response_class=Response)
async def download_patch(
    session: AgentSession = Depends(get_user_session),
    db: AsyncSession = Depends(get_db),
) -> Response:
    await db.refresh(session, ["patch"])
    if not session.patch:
        return Response(status_code=204)
    return Response(
        content=session.patch,
        media_type="application/octet-stream",
        headers={"Content-Disposition": 'attachment; filename="changes.patch"'},
    )


@router.delete("/sessions/{session_id}", status_code=204)
async def delete_session(
    session: AgentSession = Depends(get_user_session),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # 与提交任务使用同一把用户行锁，防止检查后又创建新任务。
    await db.refresh(user, with_for_update=True)
    if await current_task(db, session.id):
        raise HTTPException(status_code=409, detail="会话中还有未结束的任务，请先取消任务")
    await db.delete(session)
    await db.commit()
    await remove_volume(session.id)
