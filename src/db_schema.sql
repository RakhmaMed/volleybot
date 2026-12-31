-- Общая игровая схема. Применяется только при сборке нового файла.
CREATE TABLE kv_store (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
) STRICT;

CREATE TABLE players (
    id INTEGER PRIMARY KEY,
    name TEXT,
    fullname TEXT,
    ball_donate INTEGER NOT NULL DEFAULT 0 CHECK (ball_donate IN (0, 1)),
    is_guest INTEGER NOT NULL DEFAULT 0 CHECK (is_guest IN (0, 1)),
    balance INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
) STRICT;

CREATE TABLE poll_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    place TEXT,
    message TEXT NOT NULL,
    open_day TEXT NOT NULL DEFAULT '*',
    open_hour_utc INTEGER NOT NULL DEFAULT 0 CHECK (open_hour_utc BETWEEN 0 AND 23),
    open_minute_utc INTEGER NOT NULL DEFAULT 0 CHECK (open_minute_utc BETWEEN 0 AND 59),
    game_day TEXT NOT NULL DEFAULT '*',
    game_hour_utc INTEGER NOT NULL DEFAULT 0 CHECK (game_hour_utc BETWEEN 0 AND 23),
    game_minute_utc INTEGER NOT NULL DEFAULT 0 CHECK (game_minute_utc BETWEEN 0 AND 59),
    cost INTEGER NOT NULL DEFAULT 0 CHECK (cost >= 0),
    cost_per_game INTEGER NOT NULL DEFAULT 0 CHECK (cost_per_game >= 0),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (open_day IN ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun', '*')),
    CHECK (game_day IN ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun', '*'))
) STRICT;

CREATE TABLE poll_subscriptions (
    poll_template_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    PRIMARY KEY (poll_template_id, user_id),
    FOREIGN KEY (poll_template_id) REFERENCES poll_templates(id) ON DELETE CASCADE,
    FOREIGN KEY (user_id) REFERENCES players(id) ON DELETE CASCADE
) STRICT;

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
) STRICT;

CREATE TABLE hall_payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    poll_template_id INTEGER NOT NULL,
    month TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK (amount >= 0),
    paid_at TEXT DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (poll_template_id) REFERENCES poll_templates(id) ON DELETE CASCADE,
    UNIQUE(poll_template_id, month)
) STRICT;

CREATE TABLE games (
    poll_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('regular', 'monthly_subscription')),
    status TEXT NOT NULL CHECK (status IN ('open', 'closed', 'cancelled')),
    poll_template_id INTEGER,
    poll_name_snapshot TEXT NOT NULL,
    question_snapshot TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    poll_message_id INTEGER NOT NULL,
    info_message_id INTEGER,
    final_message_id INTEGER,
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    game_date TEXT,
    place_snapshot TEXT,
    cost_snapshot INTEGER NOT NULL DEFAULT 0 CHECK (cost_snapshot >= 0),
    cost_per_game_snapshot INTEGER NOT NULL DEFAULT 0 CHECK (cost_per_game_snapshot >= 0),
    options_json TEXT NOT NULL DEFAULT '[]',
    option_poll_names_json TEXT NOT NULL DEFAULT '[]',
    target_month_snapshot TEXT,
    last_info_text TEXT NOT NULL DEFAULT '⏳ Идёт сбор голосов...',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (poll_template_id) REFERENCES poll_templates(id) ON DELETE SET NULL
) STRICT;

CREATE TABLE game_participants (
    game_poll_id TEXT NOT NULL,
    player_id INTEGER NOT NULL,
    roster_bucket TEXT NOT NULL CHECK (roster_bucket IN ('main', 'reserve', 'booked')),
    sort_order INTEGER NOT NULL,
    is_subscriber INTEGER NOT NULL DEFAULT 0 CHECK (is_subscriber IN (0, 1)),
    is_guest INTEGER NOT NULL DEFAULT 0 CHECK (is_guest IN (0, 1)),
    guest_free_reason TEXT NOT NULL DEFAULT 'none'
        CHECK (guest_free_reason IN ('first_games', 'fill_min_players', 'none')),
    charged_amount INTEGER NOT NULL DEFAULT 0,
    charge_source TEXT NOT NULL DEFAULT 'none'
        CHECK (charge_source IN ('single_game', 'subscription', 'none')),
    balance_before INTEGER,
    balance_after INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (game_poll_id, player_id),
    FOREIGN KEY (game_poll_id) REFERENCES games(poll_id) ON DELETE CASCADE,
    FOREIGN KEY (player_id) REFERENCES players(id) ON DELETE CASCADE
) STRICT;

CREATE TABLE monthly_poll_votes (
    game_poll_id TEXT NOT NULL,
    player_id INTEGER NOT NULL,
    option_ids_json TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (game_poll_id, player_id),
    FOREIGN KEY (game_poll_id) REFERENCES games(poll_id) ON DELETE CASCADE,
    FOREIGN KEY (player_id) REFERENCES players(id) ON DELETE CASCADE
) STRICT;

CREATE TABLE game_skips (
    game_date TEXT NOT NULL,
    poll_template_id INTEGER REFERENCES poll_templates(id) ON DELETE CASCADE,
    UNIQUE(game_date, poll_template_id)
) STRICT;

CREATE UNIQUE INDEX idx_game_skips_global
ON game_skips(game_date) WHERE poll_template_id IS NULL;
CREATE UNIQUE INDEX idx_transactions_refund
ON transactions(refund_poll_id, player_id) WHERE refund_poll_id IS NOT NULL;
CREATE INDEX idx_poll_subscriptions_user_id ON poll_subscriptions(user_id);
CREATE INDEX idx_hall_payments_month ON hall_payments(month);
CREATE INDEX idx_transactions_player_created_at
ON transactions(player_id, created_at DESC);
CREATE INDEX idx_transactions_poll_template_id ON transactions(poll_template_id);
CREATE INDEX idx_transactions_created_at ON transactions(created_at DESC);
CREATE INDEX idx_games_status_kind ON games(status, kind);
CREATE INDEX idx_games_status ON games(status);
CREATE INDEX idx_games_game_date ON games(game_date);
CREATE INDEX idx_games_template_opened_at
ON games(poll_template_id, opened_at DESC);
CREATE INDEX idx_games_chat_opened_at
ON games(chat_id, opened_at DESC);
CREATE INDEX idx_games_opened_at ON games(opened_at DESC);
CREATE INDEX idx_hall_payments_poll_template ON hall_payments(poll_template_id);
CREATE INDEX idx_monthly_poll_votes_game_poll_id ON monthly_poll_votes(game_poll_id);
CREATE INDEX idx_game_participants_player_created_at
ON game_participants(player_id, created_at DESC);
CREATE INDEX idx_game_participants_game_bucket_sort
ON game_participants(game_poll_id, roster_bucket, sort_order);
