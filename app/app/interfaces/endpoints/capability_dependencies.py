"""Build the owner-scoped capability service for web requests."""

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.bootstrap.workbench import (
    capability_service,
    web_workbench_store,
    workbench_store,
)
from app.infrastructure.storage.postgres import get_db_session


def service(db: AsyncSession = Depends(get_db_session)):
    return capability_service(web_workbench_store(db))


def method_read_service(db: AsyncSession = Depends(get_db_session)):
    # Only for explicitly owner-scoped operations on tasks hidden from the
    # ordinary browser task/session listing.
    return capability_service(workbench_store(db))
