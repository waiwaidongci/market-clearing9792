from urllib.parse import quote
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import select
from sqlalchemy.orm import Session
from src.config.database import connection
from src.constants.enums import Role
from src.controllers.auth import allow, current
from src.domain.spec import SPEC
from src.models.identity import User
from src.models.source import Dataset
from src.schemas.requests import Upload
from src.services.audit import record
from src.services.datasets import save, template
from src.services.validation import parse_rows
from src.utils import views
from src.utils.wakeup import wake

router = APIRouter()


@router.get('/spec')
def spec():
    return {key: value for key, value in SPEC.items() if key != 'fixture'}


@router.get('/template')
def sample(actor: User = Depends(current)):
    filename = quote(SPEC['sample_name'])
    return Response(template(), media_type='text/csv; charset=utf-8',
                    headers={'Content-Disposition': f"attachment; filename*=UTF-8''{filename}"})


@router.get('/datasets')
def datasets(db: Session = Depends(connection), actor: User = Depends(current)):
    return [views.dataset(item) for item in db.scalars(select(Dataset).order_by(Dataset.id.desc()).limit(100))]


@router.get('/datasets/{dataset_id}')
def details(dataset_id: int, offset: int = Query(0, ge=0), limit: int = Query(16, ge=1, le=100),
            db: Session = Depends(connection), actor: User = Depends(current)):
    item = db.get(Dataset, dataset_id)
    if not item:
        raise HTTPException(404, '找不到该数据批次')
    return {**views.dataset(item), 'rows': item.rows[offset:offset + limit]}


@router.post('/datasets', status_code=201)
def upload(body: Upload, db: Session = Depends(connection),
           actor: User = Depends(allow(Role.ADMIN, Role.ANALYST))):
    # 允许只含跨月退扣/冲正的文件：原核销可能已在其他在线批次或已归档档案中
    from src.services import archives
    rows = parse_rows(body.csv_text, historical_lookup=lambda ledger, key:
                      archives.find_historical_rows(db, ledger, key, exclude_dataset_id=-1))
    item, created, repaired = save(db, body.name, body.filename, rows, actor.username)
    if created:
        record(db, actor.username, 'dataset.imported', item.id, rows=item.row_count)
    elif repaired:
        record(db, actor.username, 'dataset.repaired', item.id, rows=item.row_count, checksum=item.checksum)
    db.commit()
    if repaired:
        wake()
    return {**views.dataset(item), 'created': created, 'repaired': repaired}
