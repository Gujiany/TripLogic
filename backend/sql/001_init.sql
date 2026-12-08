-- 显式初始化，非服务启动迁移。检查点表只交由 AsyncPostgresSaver.setup() 管理。
CREATE TABLE IF NOT EXISTS user_preferences (
    user_id text NOT NULL,
    scope text NOT NULL,
    preferences jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, scope),
    CHECK (jsonb_typeof(preferences) = 'object')
);
CREATE TABLE IF NOT EXISTS trips (
    trip_id text PRIMARY KEY,
    user_id text NOT NULL,
    thread_id text NOT NULL UNIQUE,
    request jsonb NOT NULL,
    current_version_id text,
    confirmed_version_id text,
    selected_plan_id text,
    -- 命令收据保存摘要和终态，用于重复提交/崩溃恢复，不承担后台任务调度。
    commands jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (confirmed_version_id IS NULL OR confirmed_version_id = current_version_id)
);
CREATE INDEX IF NOT EXISTS trips_user_idx ON trips(user_id);
CREATE TABLE IF NOT EXISTS trip_versions (
    version_id text PRIMARY KEY,
    trip_id text NOT NULL REFERENCES trips(trip_id),
    version integer NOT NULL CHECK (version > 0),
    command_id text NOT NULL,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (trip_id, version),
    UNIQUE (trip_id, command_id),
    UNIQUE (trip_id, version_id)
);
-- 循环引用在建表后定义；复合外键禁止把其他行程的版本设置为当前版本。
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_constraint WHERE conname = 'trips_current_version_fk'
                   AND conrelid = 'trips'::regclass) THEN
        ALTER TABLE trips ADD CONSTRAINT trips_current_version_fk
            FOREIGN KEY (trip_id, current_version_id) REFERENCES trip_versions(trip_id, version_id);
        ALTER TABLE trips ADD CONSTRAINT trips_confirmed_version_fk
            FOREIGN KEY (trip_id, confirmed_version_id) REFERENCES trip_versions(trip_id, version_id);
    END IF;
END $$;
