-- Вымышленная группа на 30 января 2025 г. Все даты фиксированы, включая
-- служебные поля: исходные строки не зависят от времени запуска теста.
INSERT INTO players (id, name, fullname, ball_donate, is_guest, balance, updated_at) VALUES
    (1001, 'alice',  'Алиса',  0, 0, -300, '2025-01-17 15:30:00'),
    (1002, 'boris',  'Борис',  0, 0, -150, '2025-01-17 15:30:00'),
    (1003, 'karina', 'Карина', 1, 0,    0, '2024-12-30 09:00:00'),
    (1004, NULL,     'Виктор', 0, 1,    0, '2025-01-09 09:00:00');

INSERT INTO poll_templates (
    id, name, message, open_day, open_hour_utc, game_day, game_hour_utc,
    cost, cost_per_game, created_at, updated_at
) VALUES
    (1, 'Понедельник', 'Игра в понедельник?', 'sun', 9, 'mon', 16, 150, 1500, '2024-12-01', '2024-12-01'),
    (2, 'Среда',       'Игра в среду?',       'tue', 9, 'wed', 16,   0,    0, '2024-12-01', '2024-12-01'),
    (3, 'Пятница',     'Игра в пятницу?',     'thu', 9, 'fri', 16, 150, 1125, '2024-12-01', '2024-12-01');
INSERT INTO poll_subscriptions (poll_template_id, user_id) VALUES (1, 1001), (1, 1003), (3, 1003);

-- Касса: входящий остаток 7650 + оплата 850 − аренда 6000 = 2500.
-- Списание абонемента и разовые игры меняют только личные балансы.
INSERT INTO hall_payments (id, poll_template_id, month, amount, paid_at) VALUES
    (7, 1, '2025-01', 6000, '2025-01-01 12:00:00');
INSERT INTO transactions (
    id, player_id, amount, description, poll_template_id, poll_name_snapshot, created_at
) VALUES
    (10, 1003,   850, 'Оплата (admin: ID:1002)',               NULL, NULL,          '2024-12-29 09:00:00'),
    (11, 1003,  -850, 'Абонемент: Понедельник, Пятница (2025-01)', NULL, NULL,      '2024-12-30 09:00:00'),
    (12, 1002, -6000, 'Оплата зала: Понедельник (2025-01)',       1, 'Понедельник', '2025-01-01 12:00:00'),
    (14, 1001,  -150, 'Зал: Пятница (17.01.2025)',                3, 'Пятница',     '2025-01-17 15:30:00'),
    (15, 1002,  -150, 'Зал: Пятница (17.01.2025)',                3, 'Пятница',     '2025-01-17 15:30:00');

-- В v9 колонка game_date уже есть, но бот не заполнял её при создании опроса.
INSERT INTO games (
    poll_id, kind, status, poll_template_id, poll_name_snapshot, question_snapshot,
    chat_id, poll_message_id, opened_at, closed_at, cost_snapshot, cost_per_game_snapshot,
    options_json, option_poll_names_json, target_month_snapshot, created_at, updated_at
) VALUES
    ('fri-17', 'regular', 'closed', 3, 'Пятница', 'Игра в пятницу?',
     -101, 17, '2025-01-16T09:00:00+00:00', '2025-01-17T15:30:00+00:00', 150, 1125,
     '["Да","Нет"]', '[]', NULL, '2025-01-16 09:00:00', '2025-01-17 15:30:00'),
    ('fri-31', 'regular', 'open', 3, 'Пятница', 'Игра в пятницу?',
     -101, 31, '2025-01-30T09:00:00+00:00', NULL, 150, 1125,
     '["Да","Нет"]', '[]', NULL, '2025-01-30 09:00:00', '2025-01-30 09:00:00'),
    ('feb', 'monthly_subscription', 'open', NULL, 'monthly_subscription', 'Абонемент на февраль',
     -101, 32, '2025-01-30T10:00:00+00:00', NULL, 0, 0,
     '["Пн","Пт","Смотреть результат"]', '["Понедельник","Пятница",null]', '2025-02',
     '2025-01-30 10:00:00', '2025-01-30 10:00:00');

-- Малый состав: два места, один резерв, один в ожидании. Порядок не совпадает с ID.
INSERT INTO game_participants (
    game_poll_id, player_id, roster_bucket, sort_order, is_subscriber, is_guest,
    charged_amount, charge_source, balance_before, balance_after, created_at
) VALUES
    ('fri-17', 1003, 'main',    1, 1, 0,   0, 'subscription', NULL, NULL, '2025-01-17 15:30:00'),
    ('fri-17', 1001, 'main',    2, 0, 0, 150, 'single_game',  -150, -300, '2025-01-17 15:30:00'),
    ('fri-17', 1002, 'reserve', 3, 0, 0, 150, 'single_game',     0, -150, '2025-01-17 15:30:00'),
    ('fri-17', 1004, 'booked',  4, 0, 1,   0, 'none',         NULL, NULL, '2025-01-17 15:30:00');

INSERT INTO monthly_poll_votes (game_poll_id, player_id, option_ids_json, updated_at) VALUES
    ('feb', 1001, '[0]',   '2025-01-30 10:01:00'),
    ('feb', 1002, '[2]',   '2025-01-30 10:02:00'),
    ('feb', 1003, '[0,1]', '2025-01-30 10:03:00');

-- Обычные голоса живут в poll_state. Список subs в нём намеренно устарел:
-- при восстановлении подписчиков нужно брать из poll_subscriptions.
INSERT INTO kv_store (key, value, updated_at) VALUES
    ('fund_balance', '2500', '2025-01-01 12:00:00'),
    ('poll_state', '{"fri-31":{"chat_id":-101,"poll_msg_id":31,"subs":[1001],"yes_voters":[
        {"id":1004,"name":"Виктор","update_id":51,"voted_at":"2025-01-30T09:01:00+00:00","is_guest":true},
        {"id":1001,"name":"Алиса","update_id":52,"voted_at":"2025-01-30T09:02:00+00:00"},
        {"id":1003,"name":"Карина","update_id":53,"voted_at":"2025-01-30T09:03:00+00:00"},
        {"id":1002,"name":"Борис","update_id":54,"voted_at":"2025-01-30T09:04:00+00:00"}
    ]}}', '2025-01-30 09:04:00');
