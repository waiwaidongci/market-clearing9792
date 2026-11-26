"""归档功能测试夹具：用 SQLite 临时库与临时档案目录隔离每个用例。"""

import os
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp(prefix='archive-test-')
os.environ.setdefault('DATABASE_URL', f'sqlite:///{_tmp}/test.db')
os.environ.setdefault('JWT_SECRET', 'test-secret-archive')
os.environ.setdefault('ARTIFACT_DIR', f'{_tmp}/artifacts')
os.environ.setdefault('SEED_DEMO', 'false')

from src.config import database as db_config  # noqa: E402
from src.config.settings import ARCHIVES, ARTIFACTS  # noqa: E402
from src.constants.enums import Role  # noqa: E402
from src.models.identity import User  # noqa: E402
from src.utils.security import hash_password  # noqa: E402

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402


@pytest.fixture
def db():
    # 每个用例独立文件库，避免数据互相污染，并允许跨线程访问
    path = Path(tempfile.mkdtemp(dir=_tmp)) / 'case.db'
    engine = create_engine(f'sqlite:///{path}', connect_args={'check_same_thread': False})
    from src.config.database import Base
    Base.metadata.create_all(engine)
    Session = sessionmaker(engine, expire_on_commit=False)
    original_session = db_config.Session
    db_config.Session = Session
    # services 在模块级按名字导入了 Session，需要逐模块重绑定到本用例的会话工厂
    from src.services import archives as archives_service
    from src.services import execution as execution_service
    original = {archives_service: archives_service.Session, execution_service: execution_service.Session}
    archives_service.Session = Session
    execution_service.Session = Session
    # 清掉上一个用例的档案文件与目录
    import shutil
    if ARCHIVES.exists():
        shutil.rmtree(ARCHIVES)
    with Session.begin() as session:
        for role in Role:
            session.add(User(username=role.value, role=role,
                             password_hash=hash_password(f'{role.value}-pw')))
    yield Session
    db_config.Session = original_session
    for module, session in original.items():
        module.Session = session
    engine.dispose()


@pytest.fixture
def session(db):
    handle = db()
    yield handle
    handle.rollback()
    handle.close()
