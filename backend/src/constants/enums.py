from enum import StrEnum

class Role(StrEnum):
    ADMIN = 'admin'
    ANALYST = 'analyst'
    VIEWER = 'viewer'

class Status(StrEnum):
    QUEUED = 'queued'
    RUNNING = 'running'
    COMPLETE = 'complete'
    FAILED = 'failed'

class Review(StrEnum):
    PENDING = 'pending'
    ACCEPTED = 'accepted'
    RETURNED = 'returned'

class ArchiveState(StrEnum):
    # 在线明细尚未落档，清分直接读取在线行
    PENDING = 'pending'
    # 归档任务已建，按块写档案；中断后凭游标与租约续跑，不重复归档
    ARCHIVING = 'archiving'
    # 档案已完整落盘并通过整体校验，在线明细仍保留，等待逐笔核对
    ARCHIVED = 'archived'
    # 主管重新打开档案逐笔核对无误，在线明细可被清除
    VERIFIED = 'verified'
    # 在线明细已清除，清分改从档案读取
    PURGED = 'purged'
    # 档案损坏（哈希不符、结构缺失或无法解析），暂停该批清分，其他批不受影响
    CORRUPT = 'corrupt'
