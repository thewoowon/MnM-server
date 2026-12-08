from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from decouple import config

# 데이터베이스 URL (기본적으로 비동기 URL 사용)
DATABASE_URL = config(
    "DATABASE_URL", default="sqlite+aiosqlite:///./app/db/mnm.db")

# SQL 로그 출력 여부. 켜면 파라미터(토큰, 이메일, 일기 내용 등)까지 로그에 남으므로
# 로컬 디버깅 때만 SQL_ECHO=true 로 켠다.
SQL_ECHO = config("SQL_ECHO", default=False, cast=bool)

# 비동기 엔진 및 세션 설정
async_engine = create_async_engine(
    DATABASE_URL,
    echo=SQL_ECHO,
)
AsyncSessionLocal = sessionmaker(
    autocommit=False, autoflush=False, bind=async_engine, class_=AsyncSession
)

# 동기 엔진 및 세션 설정 (Alembic 전용)
sync_database_url = DATABASE_URL.replace(
    "sqlite+aiosqlite", "sqlite")  # 동기 URL로 변환
sync_engine = create_engine(
    sync_database_url,
    echo=SQL_ECHO,
)
SyncSessionLocal = sessionmaker(
    autocommit=False, autoflush=False, bind=sync_engine
)
