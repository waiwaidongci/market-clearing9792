from datetime import datetime
from sqlalchemy import JSON, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column
from src.config.database import Base
from src.constants.enums import ArchiveState
from src.utils.time import now


class Archive(Base):
    """数据批次的归档记录，一个批次最多一条，重传修复沿用原批号。"""

    __tablename__ = 'archives'

    id: Mapped[int] = mapped_column(primary_key=True)
    dataset_id: Mapped[int] = mapped_column(ForeignKey('datasets.id'), unique=True, index=True)
    state: Mapped[str] = mapped_column(String(20), default=ArchiveState.PENDING, index=True)
    archive_file: Mapped[str | None] = mapped_column(String(120))
    # 已写入档案的行数，作为断点续跑游标
    cursor: Mapped[int] = mapped_column(default=0)
    row_count: Mapped[int] = mapped_column(default=0)
    # 全部行规范化 JSON 的整体 SHA-256，与档案内清单互相印证
    checksum: Mapped[str | None] = mapped_column(String(64))
    # 逐笔核对结果：逐行哈希与在线/档案行的比对结论
    verification: Mapped[dict | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(String(500))
    attempt: Mapped[int] = mapped_column(default=0)
    lease_until: Mapped[datetime | None]
    author: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(default=now)
    updated_at: Mapped[datetime] = mapped_column(default=now, onupdate=now)
    archived_at: Mapped[datetime | None]
    verified_at: Mapped[datetime | None]
    purged_at: Mapped[datetime | None]
