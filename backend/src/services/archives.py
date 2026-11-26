"""历史双账整批归档的状态机与并发协调。

关键约束：
- 一个数据批次（原批号）只有一条 archive 记录，归档/修复都不另建批次；
- 归档按块续跑，凭游标跳过已写行，中断重跑不重复归档；
- 重新打开档案逐笔核对通过后才允许清除在线明细；
- 清除与清分领取任务都对 dataset 加行锁，并发时双账不会读漏或读重；
- 档案损坏只把该批置为 CORRUPT 并暂停其清分，其他批次照跑；
- 重传相同双账（同名同指纹去重）会复原在线明细并修复原批，沿用原批号继续清分。
"""

import logging
from datetime import timedelta

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError

from src.config.database import Session
from src.config.settings import ARCHIVES
from src.constants.enums import ArchiveState
from src.models.archive import Archive
from src.models.source import Dataset
from src.services import archive_store
from src.services.audit import record
from src.utils.time import now

log = logging.getLogger(__name__)

_LEASE_MINUTES = 3


class ArchiveUnavailable(RuntimeError):
    """档案损坏或缺失导致该批清分必须暂停。"""


def get_or_create(db, dataset_id, actor):
    item = db.scalar(select(Archive).where(Archive.dataset_id == dataset_id))
    if item:
        return item, False
    item = Archive(dataset_id=dataset_id, state=ArchiveState.PENDING, author=actor)
    db.add(item)
    try:
        with db.begin_nested():
            db.flush()
    except IntegrityError:
        existing = db.scalar(select(Archive).where(
            Archive.dataset_id == dataset_id).with_for_update())
        return existing, False
    return item, True


def request_archive(db, dataset_id, actor):
    """请求整批归档：已在归档/已封档的批次直接返回，不重复建任务。"""
    dataset = db.get(Dataset, dataset_id)
    if not dataset:
        raise ValueError('找不到指定的数据批次')
    item, created = get_or_create(db, dataset_id, actor)
    if item.state in (ArchiveState.ARCHIVING, ArchiveState.ARCHIVED,
                      ArchiveState.VERIFIED, ArchiveState.PURGED):
        return item, False
    # PENDING 或上次损坏后的重跑：重置游标与租约，交给 worker 续跑/重建
    item.state = ArchiveState.ARCHIVING
    item.cursor = 0
    item.error = None
    item.lease_until = None
    item.verification = None
    record(db, actor, 'archive.requested', item.id, dataset_id=dataset_id, rows=dataset.row_count)
    return item, True


def claim_archive(stamp=None):
    """领取一个可推进的归档任务，跳过被其他进程持有的租约。"""
    stamp = stamp or now()
    with Session.begin() as db:
        query = select(Archive).where(
            Archive.state == ArchiveState.ARCHIVING,
            or_(Archive.lease_until.is_(None), Archive.lease_until <= stamp),
        ).order_by(Archive.id)
        job = db.scalar(query.with_for_update(skip_locked=True))
        if job is None:
            return None
        dataset = db.get(Dataset, job.dataset_id, with_for_update=True)
        if dataset is None:
            job.state = ArchiveState.CORRUPT
            job.error = '原数据批次已不存在'
            record(db, 'worker', 'archive.failed', job.id, reason=job.error)
            return None
        if not dataset.rows:
            # 在线明细已清除，不能封出空档案；只有重传相同双账修复后才会重新进入归档
            job.state = ArchiveState.CORRUPT
            job.error = '在线明细已清除，请重传相同双账修复原批'
            job.lease_until = None
            record(db, 'worker', 'archive.failed', job.id, reason=job.error)
            return None
        job.attempt += 1
        job.lease_until = stamp + timedelta(minutes=_LEASE_MINUTES)
        job.row_count = dataset.row_count
        return job.id, job.attempt, job.cursor, list(dataset.rows)


def advance_archive(lease):
    """推进一个归档任务一个回合，按块续写；全部写完则封档并原子改名。"""
    job_id, attempt, cursor, rows = lease
    try:
        new_cursor = archive_store.append_chunk(job_id, rows, cursor)
        sealed = None
        if new_cursor >= len(rows):
            sealed = archive_store.finalize(job_id, rows)
    except archive_store.ArchiveCorrupt as error:
        _finish_failure(job_id, attempt, str(error))
        return
    except Exception:
        log.exception('Archive %s advance failed', job_id)
        _finish_failure(job_id, attempt, '归档写入失败，可重跑续传')
        return
    with Session.begin() as db:
        job = db.get(Archive, job_id, with_for_update=True)
        if job is None or job.attempt != attempt or job.state != ArchiveState.ARCHIVING:
            return
        job.lease_until = None
        if sealed:
            name, signature = sealed
            job.archive_file = name
            job.checksum = signature
            job.cursor = len(rows)
            job.state = ArchiveState.ARCHIVED
            job.archived_at = now()
            record(db, 'worker', 'archive.sealed', job.id, dataset_id=job.dataset_id,
                   rows=len(rows), checksum=signature)
        else:
            job.cursor = new_cursor
            record(db, 'worker', 'archive.advanced', job.id, cursor=new_cursor)


def _finish_failure(job_id, attempt, reason):
    with Session.begin() as db:
        job = db.get(Archive, job_id, with_for_update=True)
        if job is None or job.attempt != attempt or job.state != ArchiveState.ARCHIVING:
            return
        job.lease_until = None
        job.error = reason[:500]
        record(db, 'worker', 'archive.failed', job.id, reason=reason)


def reopen_and_verify(db, job_id, actor):
    """重新打开档案逐笔核对：档案行与在线行逐笔哈希、行数与整体指纹全比对。"""
    job = db.get(Archive, job_id, with_for_update=True)
    if not job:
        raise ValueError('找不到该归档记录')
    dataset = db.get(Dataset, job.dataset_id, with_for_update=True)
    if not dataset:
        raise ValueError('原数据批次已不存在，无法核对')
    if job.state not in (ArchiveState.ARCHIVED, ArchiveState.VERIFIED, ArchiveState.CORRUPT):
        raise ValueError('只有已封档的档案可以重新打开核对')
    if not job.archive_file:
        job.state = ArchiveState.CORRUPT
        job.error = '档案文件缺失'
        raise ArchiveUnavailable(job.error)
    path = ARCHIVES / job.archive_file
    try:
        manifest, archived_rows = archive_store.verify_file(path)
    except archive_store.ArchiveCorrupt as error:
        job.state = ArchiveState.CORRUPT
        job.error = str(error)[:500]
        record(db, actor, 'archive.corrupt', job.id, reason=job.error)
        raise ArchiveUnavailable(job.error) from None

    online = list(dataset.rows)
    online_hashes = [archive_store.row_hash(row) for row in online]
    archived_hashes = [archive_store.row_hash(row) for row in archived_rows]
    matched = online_hashes == archived_hashes
    same_count = len(online) == manifest['row_count'] == job.row_count
    same_checksum = archive_store.checksum(online) == manifest['checksum'] == job.checksum
    details = {
        'online_rows': len(online),
        'archived_rows': len(archived_rows),
        'row_by_row_match': matched,
        'row_count_match': same_count,
        'checksum_match': same_checksum,
        'online_checksum': archive_store.checksum(online),
        'archive_checksum': manifest['checksum'],
        'verified_at': now().isoformat(),
    }
    if not (matched and same_count and same_checksum):
        job.state = ArchiveState.CORRUPT
        job.error = '档案与在线明细逐笔核对不一致'
        job.verification = details
        record(db, actor, 'archive.corrupt', job.id, **details)
        raise ArchiveUnavailable(job.error)
    job.state = ArchiveState.VERIFIED
    job.error = None
    job.verification = details
    job.verified_at = now()
    record(db, actor, 'archive.verified', job.id, **details)
    return job


def purge_online(db, job_id, actor):
    """核对无误后清除在线明细。dataset 行锁与清分领取互斥，杜绝读漏/读重。"""
    job = db.get(Archive, job_id, with_for_update=True)
    if not job:
        raise ValueError('找不到该归档记录')
    if job.state != ArchiveState.VERIFIED:
        raise ValueError('只有逐笔核对通过的档案可以清除在线明细')
    dataset = db.get(Dataset, job.dataset_id, with_for_update=True)
    if not dataset:
        raise ValueError('原数据批次已不存在')
    # 再验一次档案，确保清除后清分仍有可靠来源
    path = ARCHIVES / job.archive_file
    try:
        archive_store.verify_file(path)
    except archive_store.ArchiveCorrupt as error:
        job.state = ArchiveState.CORRUPT
        job.error = str(error)[:500]
        record(db, actor, 'archive.corrupt', job.id, reason=job.error)
        raise ArchiveUnavailable(job.error) from None
    removed = len(dataset.rows)
    dataset.rows = []
    job.state = ArchiveState.PURGED
    job.purged_at = now()
    record(db, actor, 'archive.purged', job.id, dataset_id=dataset.id, rows=removed)
    return job


def repair_from_upload(db, dataset):
    """重传相同双账后的修复：复原在线明细并修复原批档案，批号与主键不变。

    健康批次（归档中/已封档/已核对且在线明细仍在）的重传是幂等操作，
    不重置已有档案；只有在线明细已清除或档案损坏时才重建。
    """
    job = db.scalar(select(Archive).where(
        Archive.dataset_id == dataset.id).with_for_update())
    if job is None:
        return None
    if job.state not in (ArchiveState.PURGED, ArchiveState.CORRUPT) and dataset.rows:
        return None
    prior = job.state
    archive_store.remove_files(job.id)
    job.state = ArchiveState.ARCHIVING
    job.cursor = 0
    job.row_count = dataset.row_count
    job.checksum = None
    job.archive_file = None
    job.error = None
    job.verification = None
    job.lease_until = None
    job.archived_at = job.verified_at = job.purged_at = None
    record(db, dataset.author, 'archive.repair_requested', job.id,
           dataset_id=dataset.id, prior_state=prior, rows=dataset.row_count)
    return job


def load_rows_for_run(db, dataset, lock=False):
    """清分读取入口：在线优先；已清除则打开档案，并把损坏限制在本批。"""
    job = db.scalar(select(Archive).where(Archive.dataset_id == dataset.id))
    if dataset.rows:
        return list(dataset.rows), job
    if job is None or job.state != ArchiveState.PURGED or not job.archive_file:
        raise ArchiveUnavailable('在线明细已清除且缺少可用档案，请重传原双账修复')
    path = ARCHIVES / job.archive_file
    try:
        rows = archive_store.load_verified(path)
    except archive_store.ArchiveCorrupt as error:
        if job.state != ArchiveState.CORRUPT:
            job.state = ArchiveState.CORRUPT
            job.error = str(error)[:500]
            record(db, 'worker', 'archive.corrupt', job.id, reason=job.error)
        raise ArchiveUnavailable(f'档案损坏，已暂停该批清分：{error}') from None
    return rows, job


def find_historical_rows(db, ledger, original_key, exclude_dataset_id):
    """跨批回查原核销：先查在线批次，再查已封档/已清除批次的档案。"""
    datasets = db.scalars(select(Dataset).where(Dataset.id != exclude_dataset_id).order_by(Dataset.id))
    for dataset in datasets:
        if dataset.rows:
            for row in dataset.rows:
                if row.get('ledger') == ledger and row.get('transaction_key') == original_key:
                    return row, f'online:{dataset.id}'
    archives = db.scalars(select(Archive).join(Dataset, Dataset.id == Archive.dataset_id).where(
        Archive.dataset_id != exclude_dataset_id,
        Archive.state.in_([ArchiveState.ARCHIVED, ArchiveState.VERIFIED, ArchiveState.PURGED]),
        Archive.archive_file.is_not(None)).order_by(Archive.id))
    for job in archives:
        path = ARCHIVES / job.archive_file
        try:
            rows = archive_store.load_verified(path)
        except archive_store.ArchiveCorrupt:
            # 损坏的是其他批：跳过它继续找，不能让一个坏档拖垮全部回查
            continue
        for row in rows:
            if row.get('ledger') == ledger and row.get('transaction_key') == original_key:
                return row, f'archive:{job.id}'
    return None, None
