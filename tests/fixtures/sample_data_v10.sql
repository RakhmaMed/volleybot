-- 3 января исключили для всех ещё до продажи комбо. Из пяти пятниц
-- оплачены четыре. 10 января игру отменили уже ПОСЛЕ списания №11.
INSERT INTO game_skips (game_date, poll_template_id) VALUES
    ('2025-01-03', NULL), ('2025-01-10', 3);
UPDATE transactions SET subscription_json =
    '{"1":{"games":4,"excluded":[]},"3":{"games":4,"excluded":["2025-01-03"]}}'
WHERE id = 11;

UPDATE games SET game_date = '2025-01-17' WHERE poll_id = 'fri-17';
UPDATE games SET game_date = '2025-01-31' WHERE poll_id = 'fri-31';
INSERT INTO games (
    poll_id, kind, status, poll_template_id, poll_name_snapshot, question_snapshot,
    chat_id, poll_message_id, opened_at, closed_at, game_date, cost_snapshot,
    cost_per_game_snapshot, options_json, created_at, updated_at
) VALUES (
    'fri-10', 'regular', 'cancelled', 3, 'Пятница', 'Игра в пятницу?',
    -101, 10, '2025-01-09T09:00:00+00:00', '2025-01-10T15:30:00+00:00', '2025-01-10',
    150, 1125, '["Да","Нет"]', '2025-01-09 09:00:00', '2025-01-10 15:45:00'
);

-- Карине уже вернули 106 ₽ из приходящихся на пятницу 425 ₽. Этот возврат
-- не пополняет кассу и должен учитываться при следующей отмене.
INSERT INTO transactions (
    id, player_id, amount, description, poll_template_id, poll_name_snapshot,
    refund_poll_id, refund_subscription_id, created_at
) VALUES (
    13, 1003, 106, 'Возврат: Пятница (2025-01-10), абонемент', 3, 'Пятница',
    'fri-10', 11, '2025-01-10 15:45:00'
);
UPDATE players SET balance = 106, updated_at = '2025-01-10 15:45:00' WHERE id = 1003;
