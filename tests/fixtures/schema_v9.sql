-- database_rewrite, db8b658: дополнение к schema_common.sql.
PRAGMA user_version = 9;

CREATE TABLE transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    description TEXT,
    poll_template_id INTEGER,
    poll_name_snapshot TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (player_id) REFERENCES players(id) ON DELETE CASCADE,
    FOREIGN KEY (poll_template_id) REFERENCES poll_templates(id) ON DELETE SET NULL
);
CREATE INDEX idx_transactions_player_created_at ON transactions(player_id, created_at DESC);
CREATE INDEX idx_transactions_poll_template_id ON transactions(poll_template_id);
CREATE INDEX idx_transactions_created_at ON transactions(created_at DESC);

-- Только структура из старой ветки. Переписку в образцы не включаем.
CREATE TABLE messages (
    message_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    text TEXT NOT NULL,
    date INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY (message_id, chat_id)
);
CREATE INDEX idx_messages_chat_created_at ON messages(chat_id, date DESC);
