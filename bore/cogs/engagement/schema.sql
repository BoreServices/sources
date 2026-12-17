-- Engagement package schema.
--
-- The bot-wide schema (base/schema/schema.sql) owns these tables and runs
-- before extensions load, so the definitions below mirror that live shape and
-- are a no-op on an existing database. They keep the package self-describing
-- and idempotent when this file is executed from Engagement.cog_load.
--
-- Mapping to the command-spec schema:
--   giveaways.ended/cancelled  -> giveaways.status ('active'|'ended'|'cancelled')
--   giveaways.winner_count     -> giveaways.winners
--   level_settings.message_template -> level_settings.levelup_message
--   level_ignored.kind         -> level_ignored.target_type
--   level_user_prefs           -> level_notify_optout (row presence = opted out)

CREATE TABLE IF NOT EXISTS giveaways (
    id                   BIGSERIAL PRIMARY KEY,
    guild_id             BIGINT NOT NULL,
    channel_id           BIGINT NOT NULL,
    message_id           BIGINT NOT NULL UNIQUE,
    host_ids             BIGINT[] NOT NULL DEFAULT '{}',
    prize                TEXT NOT NULL,
    description          TEXT,
    winners              INTEGER NOT NULL DEFAULT 1,
    ends_at              TIMESTAMPTZ NOT NULL,
    status               TEXT NOT NULL DEFAULT 'active',
    color                BIGINT,
    image_url            TEXT,
    thumbnail_url        TEXT,
    required_role_ids    BIGINT[] NOT NULL DEFAULT '{}',
    award_role_ids       BIGINT[] NOT NULL DEFAULT '{}',
    min_level            INTEGER,
    max_level            INTEGER,
    min_account_age_days INTEGER,
    min_stay_days        INTEGER,
    winner_ids           BIGINT[] NOT NULL DEFAULT '{}',
    created_by           BIGINT,
    ended_at             TIMESTAMPTZ,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS giveaways_guild_status_idx ON giveaways (guild_id, status);
CREATE INDEX IF NOT EXISTS giveaways_status_ends_idx ON giveaways (status, ends_at);

CREATE TABLE IF NOT EXISTS giveaway_entries (
    giveaway_id BIGINT,
    user_id     BIGINT,
    PRIMARY KEY (giveaway_id, user_id)
);

CREATE TABLE IF NOT EXISTS level_settings (
    guild_id          BIGINT PRIMARY KEY,
    enabled           BOOLEAN NOT NULL DEFAULT FALSE,
    stack_roles       BOOLEAN NOT NULL DEFAULT TRUE,
    message_mode      TEXT NOT NULL DEFAULT 'channel',   -- channel | pm | context | none
    xp_rate           REAL NOT NULL DEFAULT 1.0,
    levelup_message   TEXT,
    leaderboard_title TEXT
);

CREATE TABLE IF NOT EXISTS level_users (
    guild_id        BIGINT,
    user_id         BIGINT,
    xp              BIGINT NOT NULL DEFAULT 0,
    level           INTEGER NOT NULL DEFAULT 0,
    messages        INTEGER NOT NULL DEFAULT 0,
    last_message_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (guild_id, user_id)
);

CREATE INDEX IF NOT EXISTS level_users_guild_xp_idx ON level_users (guild_id, xp DESC);

CREATE TABLE IF NOT EXISTS level_roles (
    guild_id BIGINT,
    level    INTEGER NOT NULL,
    role_id  BIGINT NOT NULL,
    PRIMARY KEY (guild_id, level)
);

CREATE TABLE IF NOT EXISTS level_ignored (
    guild_id    BIGINT,
    target_id   BIGINT NOT NULL,
    target_type TEXT,
    PRIMARY KEY (guild_id, target_id)
);

CREATE TABLE IF NOT EXISTS level_notify_optout (
    guild_id BIGINT,
    user_id  BIGINT,
    PRIMARY KEY (guild_id, user_id)
);

-- Older drafts of this package created level_ignored with a "kind" column.
-- Normalize such a table to the live column name so the code can always read
-- target_type. Safe when the column already exists (or the table is fresh).
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'level_ignored'
          AND column_name = 'kind'
    ) AND NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'level_ignored'
          AND column_name = 'target_type'
    ) THEN
        ALTER TABLE level_ignored RENAME COLUMN kind TO target_type;
    END IF;
END $$;
