-- main, cbf5de3: дополнение к schema_common.sql. Порядок колонок как у новой
-- базы v10, а не у базы v9 после добавления колонок через ALTER TABLE.
PRAGMA user_version = 10;

CREATE TABLE transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    description TEXT,
    subscription_json TEXT,
    refund_poll_id TEXT,
    refund_subscription_id INTEGER,
    poll_template_id INTEGER,
    poll_name_snapshot TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (player_id) REFERENCES players(id) ON DELETE CASCADE,
    FOREIGN KEY (poll_template_id) REFERENCES poll_templates(id) ON DELETE SET NULL
);
CREATE UNIQUE INDEX idx_transactions_refund
    ON transactions(refund_poll_id, player_id) WHERE refund_poll_id IS NOT NULL;
CREATE INDEX idx_transactions_player_created_at ON transactions(player_id, created_at DESC);
CREATE INDEX idx_transactions_poll_template_id ON transactions(poll_template_id);
CREATE INDEX idx_transactions_created_at ON transactions(created_at DESC);

CREATE TABLE game_skips (
    game_date TEXT NOT NULL,
    poll_template_id INTEGER REFERENCES poll_templates(id) ON DELETE CASCADE,
    UNIQUE(game_date, poll_template_id)
);
CREATE UNIQUE INDEX idx_game_skips_global
    ON game_skips(game_date) WHERE poll_template_id IS NULL;
