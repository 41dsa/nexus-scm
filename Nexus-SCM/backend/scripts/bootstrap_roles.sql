-- Nexus SCM 实例级角色初始化
--
-- 角色是 PostgreSQL 实例级对象，不随单个数据库迁移创建或删除。
-- 本脚本在实例上执行一次，之后每个库的迁移只负责授予权限。
--
-- 应用账号 nexus_app 不是超级用户，也不绕过行策略，
-- 因此多租户隔离策略（RLS）对其真实生效。
--
-- 口令不在此文件中设置。由部署环境用 ALTER ROLE ... PASSWORD 单独下发，
-- 且不得提交到版本库。

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nexus_app') THEN
    CREATE ROLE nexus_app NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nexus_readonly') THEN
    CREATE ROLE nexus_readonly NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
  END IF;
END $$;
