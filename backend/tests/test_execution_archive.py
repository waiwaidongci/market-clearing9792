"""跨月退扣回查、清分读档与损坏批次阻断的执行层测试。"""

import json

import pytest

from src.constants.enums import ArchiveState, Status
from src.domain.analysis import analyze
from src.domain.demo import demo_rows
from src.models.archive import Archive
from src.models.jobs import Run
from src.models.source import Dataset
from src.services import archive_store, archives, execution
from src.services.datasets import save as save_dataset
from src.config.settings import ARCHIVES
from tests.factories import historical_redeem, make_dataset, next_month_partial


def archive_batch(session, rows, name):
    """导入→归档→核对→清除，返回已 PURGED 的批次。"""
    item, _c, _r = save_dataset(session, name, f'{name}.csv', rows, 'analyst')
    session.flush()
    archives.request_archive(session, item.id, 'analyst')
    session.commit()
    archives.advance_archive(archives.claim_archive())
    session.expire_all()
    job = session.get(Archive, item.id)
    archives.reopen_and_verify(session, job.id, 'admin')
    archives.purge_online(session, job.id, 'admin')
    session.commit()
    return item, session.get(Archive, job.id)


def test_cross_month_partial_finds_archived_original_redemption(session):
    # 10 月批次：原核销，归档并清除在线明细
    october, oct_job = archive_batch(session, historical_redeem(), '10 月双账')
    assert oct_job.state == ArchiveState.PURGED

    # 11 月批次：跨月退扣引用 10 月原核销
    november_rows = next_month_partial()
    november = make_dataset(session, name='11 月双账', rows=november_rows)

    def lookup(ledger, original_key):
        return archives.find_historical_rows(session, ledger, original_key, november.id)

    # 原核销已不在任何在线批次，但能从档案回查命中
    found, source = lookup('校园券账', 'C900')
    assert found is not None and found['amount_cents'] == 1000
    assert source == f'archive:{oct_job.id}'

    # 分析校验通过：跨月退扣成功找到同账原核销
    result = analyze(november_rows, {'posting_date': '2026-11-05'}, historical_lookup=lookup)
    assert result['state'] == 'ok'
    assert '阻断' not in result['headline']


def test_cross_month_lookup_misses_unknown_key(session):
    make_dataset(session)
    found, source = archives.find_historical_rows(session, '校园券账', 'NOPE', 9999)
    assert found is None and source is None
    with pytest.raises(ValueError, match='须引用同账中的原核销流水'):
        analyze(next_month_partial(original='NOPE'),
                {'posting_date': '2026-11-05'},
                historical_lookup=lambda l, k: (None, None))


def test_clearing_reads_from_archive_and_completes(session):
    dataset, job = archive_batch(session, demo_rows(), '待清分批')
    run = Run(name='清分', dataset_id=dataset.id, params={'posting_date': '2026-11-20'}, author='analyst')
    session.add(run)
    session.commit()
    run_id = run.id

    # 在线已清空，清分领取时从档案装载并成功运行
    lease = execution.claim()
    assert lease is not None
    execution.execute(lease)

    session.expire_all()
    finished = session.get(Run, run_id)
    assert finished.status == Status.COMPLETE
    assert finished.result and finished.export_file


def test_corrupt_batch_pauses_its_run_while_other_batches_continue(session):
    good, good_job = archive_batch(session, demo_rows(), '好批')
    bad, bad_job = archive_batch(session, demo_rows(), '坏批')

    # 破坏坏批档案（改坏最后一笔的逐行哈希）
    path = ARCHIVES / bad_job.archive_file
    lines = path.read_text(encoding='utf-8').splitlines()
    payload = json.loads(lines[-1])
    payload['hash'] = '0' * 64
    lines[-1] = json.dumps(payload, ensure_ascii=False)
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')

    for dataset_id in (good.id, bad.id):
        session.add(Run(name=f'清分-{dataset_id}', dataset_id=dataset_id,
                        params={'posting_date': '2026-11-20'}, author='analyst'))
    session.commit()
    bad_run_id = session.query(Run).filter_by(dataset_id=bad.id).one().id
    good_run_id = session.query(Run).filter_by(dataset_id=good.id).one().id

    # 两个任务都被领取执行：好批成功，坏批因档案损坏失败，互不影响
    for _ in range(2):
        lease = execution.claim()
        if lease:
            execution.execute(lease)

    session.expire_all()
    assert session.get(Run, good_run_id).status == Status.COMPLETE
    bad_finished = session.get(Run, bad_run_id)
    assert bad_finished.status == Status.FAILED
    assert '档案损坏' in bad_finished.error
    assert session.get(Archive, bad_job.id).state == ArchiveState.CORRUPT
    assert session.get(Archive, good_job.id).state == ArchiveState.PURGED
