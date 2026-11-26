"""归档状态机、断点续跑、核对清除、损坏隔离、重传修复的服务层测试。"""

import json

import pytest

from src.constants.enums import ArchiveState
from src.models.archive import Archive
from src.models.source import Dataset
from src.services import archive_store, archives
from src.services.datasets import save as save_dataset
from src.config.settings import ARCHIVES
from src.domain.demo import demo_rows
from tests.factories import make_dataset


def drive_to(session, dataset_id, actor='analyst'):
    """请求归档并由 worker 推进到封档。"""
    item, created = archives.request_archive(session, dataset_id, actor)
    session.commit()
    assert created
    lease = archives.claim_archive()
    assert lease is not None
    archives.advance_archive(lease)
    session.expire_all()
    return session.get(Archive, item.id)


def test_full_archive_lifecycle_and_purge(session):
    dataset = make_dataset(session)
    job = drive_to(session, dataset.id)
    assert job.state == ArchiveState.ARCHIVED
    assert job.cursor == dataset.row_count
    assert job.archive_file and (ARCHIVES / job.archive_file).is_file()
    archive_id, dataset_id = job.id, job.dataset_id

    # 重新打开档案逐笔核对，通过后才能清除在线明细
    job = archives.reopen_and_verify(session, archive_id, 'admin')
    assert job.state == ArchiveState.VERIFIED
    assert job.verification['row_by_row_match'] is True
    assert session.get(Dataset, dataset_id).rows

    archives.purge_online(session, archive_id, 'admin')
    session.flush()
    dataset = session.get(Dataset, dataset_id)
    assert dataset.rows == []
    assert job.state == ArchiveState.PURGED
    session.commit()

    # 在线明细已清除，清分改从档案读取，行内容与原批一致
    session.expire_all()
    dataset = session.get(Dataset, dataset_id)
    rows, job = archives.load_rows_for_run(session, dataset)
    assert job.state == ArchiveState.PURGED
    assert len(rows) == dataset.row_count


def test_archive_request_is_idempotent_and_keeps_batch_number(session):
    dataset = make_dataset(session)
    first, created = archives.request_archive(session, dataset.id, 'analyst')
    second, created_again = archives.request_archive(session, dataset.id, 'analyst')
    assert first.id == second.id and created_again is False
    session.commit()
    assert session.query(Archive).count() == 1


def test_resume_after_interruption_does_not_duplicate_rows(session):
    dataset = make_dataset(session)
    archives.request_archive(session, dataset.id, 'analyst')
    session.commit()

    # 模拟第一次 worker 回合：只把部分行写进暂存就中断（任务仍处 archiving）
    lease = archives.claim_archive()
    job_id, attempt, cursor, rows = lease
    assert cursor == 0
    half = max(1, len(rows) // 2)
    archive_store.staging_path(job_id).write_text('')
    new_cursor = archive_store.append_chunk(job_id, rows[:half], 0)
    job = session.get(Archive, job_id, with_for_update=True)
    job.cursor = new_cursor
    job.lease_until = None
    session.commit()
    assert new_cursor == half

    # 续跑：从游标处续写，最终档案行数与在线明细严格一致，无重复
    resumed = archives.claim_archive()
    assert resumed[0] == job_id and resumed[2] == half
    archives.advance_archive(resumed)
    session.expire_all()
    job = session.get(Archive, job_id)
    assert job.state == ArchiveState.ARCHIVED
    manifest, archived = archive_store.verify_file(ARCHIVES / job.archive_file)
    assert manifest['row_count'] == len(rows)
    assert len(archived) == len(rows)
    assert [archive_store.row_hash(r) for r in archived] == \
           [archive_store.row_hash(r) for r in rows]


def test_staging_loss_self_heals_by_full_rebuild(session):
    make_dataset(session)
    archives.request_archive(session, session.query(Dataset).one().id, 'analyst')
    session.commit()
    lease = archives.claim_archive()
    job_id, _attempt, _cursor, rows = lease
    # 游标已前进、租约已过期，但暂存文件丢失（模拟 worker 崩溃后暂存被清）
    job = session.get(Archive, job_id)
    job.cursor = 3
    job.lease_until = None
    session.commit()
    archive_store.staging_path(job_id).unlink(missing_ok=True)
    archives.advance_archive(archives.claim_archive())
    session.expire_all()
    job = session.get(Archive, job_id)
    assert job.state == ArchiveState.ARCHIVED
    _manifest, archived = archive_store.verify_file(ARCHIVES / job.archive_file)
    assert len(archived) == len(rows)


def test_cannot_purge_before_verification(session):
    dataset = make_dataset(session)
    job = drive_to(session, dataset.id)
    with pytest.raises(ValueError):
        archives.purge_online(session, job.id, 'admin')


def test_corrupt_archive_blocks_only_its_batch_and_repairs_on_reupload(session):
    dataset_a = make_dataset(session, name='A 批')
    job_a = drive_to(session, dataset_a.id)
    archives.reopen_and_verify(session, job_a.id, 'admin')
    archives.purge_online(session, job_a.id, 'admin')
    session.commit()

    # 人为破坏 A 批档案文件（改坏一笔的逐行哈希）
    target = ARCHIVES / job_a.archive_file
    lines = target.read_text(encoding='utf-8').splitlines()
    payload = json.loads(lines[1])
    payload['hash'] = '0' * 64
    lines[1] = json.dumps(payload, ensure_ascii=False)
    target.write_text('\n'.join(lines) + '\n', encoding='utf-8')

    # A 批清分被暂停并标记损坏
    session.expire_all()
    dataset_a = session.get(Dataset, dataset_a.id)
    with pytest.raises(archives.ArchiveUnavailable):
        archives.load_rows_for_run(session, dataset_a)
    assert session.get(Archive, job_a.id).state == ArchiveState.CORRUPT

    # 其他批次照常读取，不受坏档影响
    dataset_b = make_dataset(session, name='B 批')
    rows_b, job_b = archives.load_rows_for_run(session, dataset_b)
    assert job_b is None and len(rows_b) == dataset_b.row_count

    # 重传相同双账：同名同指纹不新建批次，复原在线明细并修复原批
    dataset_a = session.get(Dataset, dataset_a.id)
    original_id, original_name, original_file = dataset_a.id, dataset_a.name, dataset_a.filename
    repaired, created, is_repaired = save_dataset(
        session, original_name, original_file, demo_rows(), 'analyst')
    assert repaired.id == original_id and created is False and is_repaired is True
    assert session.query(Dataset).filter(Dataset.name == 'A 批').count() == 1
    job = session.get(Archive, job_a.id)
    assert job.state == ArchiveState.ARCHIVING and repaired.rows
    session.commit()

    # worker 用原批号重新封档，随后核对清除，清分恢复
    archives.advance_archive(archives.claim_archive())
    session.expire_all()
    job = session.get(Archive, job_a.id)
    assert job.state == ArchiveState.ARCHIVED
    archives.reopen_and_verify(session, job.id, 'admin')
    archives.purge_online(session, job.id, 'admin')
    session.commit()
    session.expire_all()
    rows, _ = archives.load_rows_for_run(session, session.get(Dataset, original_id))
    assert len(rows) == session.get(Dataset, original_id).row_count


def test_healthy_reupload_is_idempotent_and_keeps_archive(session):
    dataset = make_dataset(session)
    job = drive_to(session, dataset.id)
    sealed_file, checksum_before = job.archive_file, job.checksum
    item, created, repaired = save_dataset(
        session, dataset.name, dataset.filename, demo_rows(), 'analyst')
    assert created is False and repaired is False
    session.expire_all()
    job = session.get(Archive, job.id)
    assert job.state == ArchiveState.ARCHIVED
    assert job.archive_file == sealed_file and job.checksum == checksum_before


def test_archive_progresses_one_bounded_chunk_per_round(session, monkeypatch):
    # 每回合只写 5 行，20 行演示数据需要 4 个回合，验证游标逐块推进且最终不重不漏
    monkeypatch.setattr(archive_store, '_CHUNK', 5)
    dataset = make_dataset(session)
    archives.request_archive(session, dataset.id, 'analyst')
    session.commit()
    cursors = []
    while True:
        lease = archives.claim_archive()
        if lease is None:
            break
        archives.advance_archive(lease)
        session.expire_all()
        cursors.append(session.get(Archive, lease[0]).cursor)
    assert cursors == [5, 10, 15, dataset.row_count]
    job = session.query(Archive).one()
    assert job.state == ArchiveState.ARCHIVED
    _manifest, archived = archive_store.verify_file(ARCHIVES / job.archive_file)
    assert len(archived) == dataset.row_count
    assert [archive_store.row_hash(r) for r in archived] == \
           [archive_store.row_hash(r) for r in dataset.rows]


def test_purged_batch_cannot_be_rearchived_without_reupload(session):
    dataset = make_dataset(session)
    job = drive_to(session, dataset.id)
    archives.reopen_and_verify(session, job.id, 'admin')
    archives.purge_online(session, job.id, 'admin')
    session.commit()

    # 直接再次请求归档被状态机忽略，不会封出空档案
    same, created = archives.request_archive(session, dataset.id, 'analyst')
    assert created is False and same.state == ArchiveState.PURGED
    assert archives.claim_archive() is None

    # 重传相同双账后进入修复重建，原批号不变
    session.expire_all()
    repaired, created, is_repaired = save_dataset(
        session, dataset.name, dataset.filename, demo_rows(), 'analyst')
    assert repaired.id == dataset.id and created is False and is_repaired is True
    session.commit()
    archives.advance_archive(archives.claim_archive())
    session.expire_all()
    assert session.get(Archive, job.id).state == ArchiveState.ARCHIVED
