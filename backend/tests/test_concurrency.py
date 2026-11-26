"""归档清除与清分并发的不重不漏压力测试（SQLite 下由库级锁串行，语义与 PG 行锁一致）。"""

import threading

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.config import database as db_config
from src.constants.enums import Status
from src.domain.demo import demo_rows
from src.models.jobs import Run
from src.services import archives, execution
from src.services.datasets import save as save_dataset
from src.models.archive import Archive


def test_concurrent_clearing_and_runs_never_misses_or_duplicates(tmp_path):
    path = tmp_path / 'concurrency.db'
    engine = create_engine(f'sqlite:///{path}', connect_args={'check_same_thread': False, 'timeout': 60},
                           pool_pre_ping=True)
    from src.config.database import Base
    Base.metadata.create_all(engine)
    Session = sessionmaker(engine, expire_on_commit=False)

    from src.services import archives as archives_service
    from src.services import execution as execution_service
    saved_sessions = (db_config.Session, archives_service.Session, execution_service.Session)
    db_config.Session = archives_service.Session = execution_service.Session = Session
    try:
        # 准备一个已核对、随时可清除的批次
        with Session.begin() as db:
            dataset, _c, _r = save_dataset(db, '并发批', 'c.csv', demo_rows(), 'analyst')
            archives.request_archive(db, dataset.id, 'analyst')
        archives.advance_archive(archives.claim_archive())
        with Session.begin() as db:
            job = db.query(Archive).filter_by(dataset_id=dataset.id).one()
            archives.reopen_and_verify(db, job.id, 'admin')
            full_count = job.row_count
            for index in range(12):
                db.add(Run(name=f'清分-{index}', dataset_id=dataset.id,
                           params={'posting_date': '2026-11-20'}, author='analyst'))

        errors = []
        seen_counts = []
        counts_lock = threading.Lock()

        def worker(kind):
            try:
                for _ in range(6):
                    if kind == 'purge':
                        with Session.begin() as db:
                            target = db.query(Archive).filter_by(dataset_id=dataset.id).one()
                            if target.state == 'verified':
                                archives.purge_online(db, target.id, 'admin')
                    else:
                        lease = execution.claim()
                        if lease is None:
                            continue
                        job_id, _attempt, records, *_ = lease
                        with counts_lock:
                            seen_counts.append(len(records))
                        execution.execute(lease)
            except Exception as error:  # pragma: no cover - 仅用于暴露并发缺陷
                errors.append((kind, repr(error)))

        threads = [threading.Thread(target=worker, args=('run',)) for _ in range(4)]
        threads.append(threading.Thread(target=worker, args=('purge',)))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert not errors, errors
        # 每次清分快照都是整批：既不会读到空/半套（漏），也不会超过总笔数（重）
        assert seen_counts, '至少应有一个清分任务被执行'
        assert all(count == full_count for count in seen_counts), seen_counts
        with Session.begin() as db:
            runs = db.query(Run).filter_by(dataset_id=dataset.id).all()
            finished = [run for run in runs if run.status == Status.COMPLETE]
            assert finished and all(run.result for run in finished)
    finally:
        db_config.Session, archives_service.Session, execution_service.Session = saved_sessions
        engine.dispose()
