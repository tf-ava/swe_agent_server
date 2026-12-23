from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import get_current_user
from ..database import get_db
from ..models import ACTIVE_STATUSES, AgentSession, Project, Task, User
from ..sandbox import remove_volume
from ..schemas import ProjectCreate, ProjectInfo


router = APIRouter(prefix="/projects", tags=["项目"])


async def get_user_project(
    project_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Project:
    project = await db.scalar(
        select(Project).where(Project.id == project_id, Project.user_id == user.id)
    )
    if project is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    return project


@router.post("", status_code=201, response_model=ProjectInfo)
async def create_project(
    data: ProjectCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    name = data.name or data.repo_url.rsplit("/", 1)[-1].removesuffix(".git")
    project = Project(user_id=user.id, name=name, repo_url=data.repo_url)
    db.add(project)
    await db.commit()
    return project


@router.get("", response_model=list[ProjectInfo])
async def list_projects(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    query = select(Project).where(Project.user_id == user.id).order_by(Project.id.desc())
    return (await db.scalars(query)).all()


@router.get("/{project_id}", response_model=ProjectInfo)
async def get_project(project: Project = Depends(get_user_project)):
    return project


@router.delete("/{project_id}", status_code=204)
async def delete_project(
    project: Project = Depends(get_user_project),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # 与提交任务使用同一把用户行锁，防止检查后又创建新任务。
    await db.refresh(user, with_for_update=True)
    active_task = select(Task.id).join(AgentSession).where(
        AgentSession.project_id == project.id, Task.status.in_(ACTIVE_STATUSES)
    )
    if await db.scalar(active_task.exists().select()):
        raise HTTPException(status_code=409, detail="项目中还有未结束的任务，请先取消任务")
    session_ids = (await db.scalars(
        select(AgentSession.id).where(AgentSession.project_id == project.id)
    )).all()
    await db.delete(project)
    await db.commit()
    for session_id in session_ids:
        await remove_volume(session_id)
