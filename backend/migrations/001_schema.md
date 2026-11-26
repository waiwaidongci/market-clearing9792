# 001 初始表结构

应用首次启动以 SQLAlchemy 模型创建表与唯一约束。现有数据表只补建缺失表，升级到修改过字段的版本需要显式迁移。

- `users` 账号角色和加盐密码摘要。
- `datasets` 不可变记录批次，以名称和 SHA-256 去重。
- `runs` 记录参数、数据批次、运行租约、分析结果、导出文件及复核决定。
- `schedules` 保存定时计划和下一到期时间。
- `deliveries` 保存站内分发回执，每次运行最多一个回执。
- `audit_events` 记录登录、数据入库、运行、复核和报表分发动作。

# 002 历史双账归档

新增 `archives` 表（`src/models/archive.py`），与 `datasets` 一对一（`dataset_id` 唯一）。

- `state` 归档状态机：`pending → archiving → archived → verified → purged`，损坏进入 `corrupt`。
- `archive_file` 共享卷中的档案文件名；`cursor`/`row_count` 为断点续跑游标与行数。
- `checksum` 为全部明细的整体 SHA-256，档案内 manifest 另存同值并带逐行哈希，互相印证。
- `verification` 保存重新打开档案后的逐笔核对结论；`lease_until`/`attempt` 支持 worker 租约与中断续跑。

档案文件位于 `ARTIFACT_DIR/archives/`：暂存 `archive-{id}.staging` 按块追加，封档时原子改名为
`archive-{id}.archive.json`。在线明细清除后清分从档案读取；重传同名同指纹双账不新建批次，
而是复原在线明细、删除旧档案并以原批号重建（状态回到 `archiving`）。
