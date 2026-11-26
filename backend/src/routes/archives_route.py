from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session
from src.config.database import connection
from src.constants.enums import ArchiveState, Role
from src.controllers.auth import allow, current
from src.models.archive import Archive
from src.models.identity import User
from src.models.source import Dataset
from src.schemas.requests import ArchiveRequest
from src.services import archives
from src.services.audit import record
from src.utils import views
from src.utils.wakeup import wake

router = APIRouter(prefix='/archives')


def _require_archive(db, archive_id, lock=False):
    item = db.get(Archive, archive_id, with_for_update=lock)
    if not item:
        raise HTTPException(404, '找不到该归档记录')
    return item


@router.get('')
def index(db: Session = Depends(connection), actor: User = Depends(current)):
    rows = db.scalars(select(Archive).order_by(Archive.id.desc()).limit(100))
    return [views.archive(item, db.get(Dataset, item.dataset_id)) for item in rows]


@router.post('', status_code=202)
def request_archive(body: ArchiveRequest, db: Session = Depends(connection),
                    actor: User = Depends(allow(Role.ADMIN, Role.ANALYST))):
    item, created = archives.request_archive(db, body.dataset_id, actor.username)
    db.commit()
    if created:
        wake()
    return views.archive(item, db.get(Dataset, body.dataset_id))


@router.get('/{archive_id}')
def detail(archive_id: int, db: Session = Depends(connection), actor: User = Depends(current)):
    item = _require_archive(db, archive_id)
    return views.archive(item, db.get(Dataset, item.dataset_id), detail=True)


@router.post('/{archive_id}/verify')
def verify(archive_id: int, db: Session = Depends(connection),
           actor: User = Depends(allow(Role.ADMIN))):
    item = _require_archive(db, archive_id, lock=True)
    try:
        item = archives.reopen_and_verify(db, item.id, actor.username)
    except archives.ArchiveUnavailable as error:
        db.commit()
        raise HTTPException(409, str(error)) from None
    db.commit()
    return views.archive(item, db.get(Dataset, item.dataset_id), detail=True)


@router.post('/{archive_id}/purge')
def purge(archive_id: int, db: Session = Depends(connection),
          actor: User = Depends(allow(Role.ADMIN))):
    item = _require_archive(db, archive_id, lock=True)
    try:
        item = archives.purge_online(db, item.id, actor.username)
    except archives.ArchiveUnavailable as error:
        db.commit()
        raise HTTPException(409, str(error)) from None
    db.commit()
    return views.archive(item, db.get(Dataset, item.dataset_id), detail=True)


@router.post('/{archive_id}/retry')
def retry(archive_id: int, db: Session = Depends(connection),
          actor: User = Depends(allow(Role.ADMIN, Role.ANALYST))):
    """损坏或中断后按原批号重新归档；在线明细仍在时直接重建档案。"""
    item = _require_archive(db, archive_id, lock=True)
    dataset = db.get(Dataset, item.dataset_id)
    if not dataset:
        raise HTTPException(404, '原数据批次已不存在')
    if not dataset.rows:
        raise HTTPException(409, '在线明细已清除，请重传相同双账修复原批')
    item, _ = archives.request_archive(db, item.dataset_id, actor.username)
    record(db, actor.username, 'archive.retry', item.id, dataset_id=item.dataset_id)
    db.commit()
    wake()
    return views.archive(item, dataset)
