from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import create_access_token, get_current_user, hash_password, verify_password
from ..config import settings
from ..database import get_db
from ..models import User
from ..schemas import AccessToken, Credentials, CurrentUser, UserInfo
from ..tasks import task_usage


router = APIRouter(tags=["用户"])


@router.post("/auth/register", status_code=201, response_model=UserInfo)
async def register(credentials: Credentials, db: AsyncSession = Depends(get_db)):
    password = credentials.password.get_secret_value()
    if len(password) < 8:
        raise HTTPException(status_code=422, detail="密码至少需要 8 个字符")

    statement = (
        insert(User)
        .values(username=credentials.username, password_hash=await hash_password(password))
        .on_conflict_do_nothing(index_elements=[User.username])
        .returning(User)
    )
    user = await db.scalar(statement)
    if user is None:
        raise HTTPException(status_code=409, detail="用户名已存在")
    await db.commit()
    return user


@router.post("/auth/login")
async def login(credentials: Credentials, db: AsyncSession = Depends(get_db)) -> AccessToken:
    user = await db.scalar(select(User).where(User.username == credentials.username))
    stored_hash = user.password_hash if user else None
    valid = await verify_password(credentials.password.get_secret_value(), stored_hash)
    if user is None or not valid:
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    return AccessToken(access_token=create_access_token(user.id))


@router.get("/users/me")
async def me(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CurrentUser:
    daily, active = await task_usage(db, user)
    return CurrentUser(
        id=user.id,
        username=user.username,
        created_at=user.created_at,
        daily_task_limit=settings.daily_task_limit,
        daily_tasks_remaining=max(0, settings.daily_task_limit - daily),
        active_task_limit=settings.active_task_limit,
        active_task_count=active,
    )
