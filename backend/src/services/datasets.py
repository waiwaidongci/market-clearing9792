import csv
import hashlib
import io
import json
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from src.domain.demo import demo_rows
from src.domain.spec import SPEC
from src.models.source import Dataset
from src.services import archives


def checksum(rows):
    raw = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def save(db, name, filename, rows, actor):
    signature = checksum(rows)
    lookup = select(Dataset).where(Dataset.name == name, Dataset.checksum == signature)
    existing = db.scalar(lookup)
    if existing:
        # 重传相同双账：同名同指纹即同一批号，绝不另建批次。
        # 在线明细可能已被归档清除，或档案已损坏——复原行并修复原批档案，
        # 修好后沿用原批号继续清分。
        repaired = False
        if not existing.rows:
            existing.rows = rows
            existing.row_count = len(rows)
            repaired = True
        if archives.repair_from_upload(db, existing) is not None:
            repaired = True
        return existing, False, repaired
    dataset = Dataset(name=name, filename=filename, checksum=signature, rows=rows,
                      row_count=len(rows), author=actor)
    try:
        with db.begin_nested():
            db.add(dataset)
            db.flush()
    except IntegrityError:
        existing = db.scalar(lookup.with_for_update())
        if existing:
            repaired = False
            if not existing.rows:
                existing.rows = rows
                existing.row_count = len(rows)
                repaired = True
            if archives.repair_from_upload(db, existing) is not None:
                repaired = True
            return existing, False, repaired
        raise
    return dataset, True, False


def template():
    fields = [field['key'] for field in SPEC['fields']]
    buffer = io.StringIO(newline='')
    writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction='ignore')
    writer.writeheader()
    # The complete representative dataset also works as a reproducible import fixture.
    writer.writerows(demo_rows())
    return '\ufeff' + buffer.getvalue()
