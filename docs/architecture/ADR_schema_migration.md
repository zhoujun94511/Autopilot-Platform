# ADR：Schema 迁移（AUD-2026-07 / AUD-P2-004）

## 状态

**Accepted（已切流）** — `init_db()` 经 `platform.core.alembic_align.apply_schema_cutover` 接入 Alembic。

| 审计 ID | 仓内标签 | 说明 |
|---------|----------|------|
| AUD-2026-07 | AUD-P2-004 | Prepare + **cutover**（安全双路径） |

## 背景

历史用 SQLAlchemy `create_all` + 手工 `ALTER TABLE`。无版本化迁移历史，多环境/回滚困难。

## 决策（切流后）

1. 空库和有 revision 记录的数据库先执行 `alembic upgrade head`。确认当前 revision 后再执行 `migrate_schema`，处理预订索引和兼容数据修复。
2. 未加入版本管理的历史库先运行 `create_all` 和 `migrate_schema`，再用 `alembic stamp head` 接管版本，保留原有业务表。
3. PostgreSQL 启动时，独立连接持有事务级 advisory lock，串行执行 schema 判断、升级、接管和兼容修复。最多等锁 120 秒。超过期限本次启动失败，可待迁移完成后重新启动。SQLite 使用仓库默认的单实例启动方式。
4. 新字段优先加入 Alembic revision。`SCHEMA_ADDS` 继续服务历史库。Alembic 属于主依赖，`.[migrate]` 保留兼容。

## 日常改库

```text
改 ORM models
  → alembic revision --autogenerate（人工审）
  → 如需旧库无 revision 也能补列：可选追加 schema_adds.py
  → 测试：init_db 空库 / 旧库缺列 / scratch upgrade+downgrade
```

未版本化的现网历史库由应用启动流程自动接管。使用独立 Alembic 命令的部署在服务启动前执行迁移，避免与应用启动迁移重叠。

## 切流条件

- [x] `alembic upgrade head` 在空库 scratch SQLite 通过（CI + 单测）  
- [x] CI 迁移 dry-run + rollback 演练（upgrade → downgrade base → upgrade）  
- [x] 回滚演练文档（见下；scratch 由 CI 覆盖）  
- [ ] 现网 SQLite / PG 抽样（运维窗口；代码路径已支持 stamp/upgrade）

## 回滚演练

1. **切流后二进制回退**：恢复旧版本代码；旧 `init_db` 仍 `create_all`+`migrate_schema`；多出的 `alembic_version` 表可忽略。  
2. **误 upgrade 损坏**：停写 → DB 备份恢复 → 再启动让 `stamp`/`upgrade` 对齐。  
3. **scratch 演练**（CI）：`upgrade head` → `downgrade base` → `upgrade head`。  
4. **勿**在无备份时对生产 `downgrade`。

## 后果

- 空库按版本建表，历史库完成兼容修复后登记版本。
- baseline 之后的 DDL 可审计回放。  
- `SCHEMA_ADDS` 短期仍承担缺列补齐与预订索引修复。
