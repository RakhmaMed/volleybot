# Исходная проверка DB API

Первый пункт [плана перехода](PLAN_01_PYTHON.md). Сравниваются **два коммита до объединения веток**, а не содержимое рабочего каталога.

| Ветка и коммит | Схема | Собрано | Прошло | Упало | Покрытие строк `src` / `db.py` / `db2.py` |
|---|---|---:|---:|---:|---|
| `main` — `cbf5de3` | 10, исключения и возвраты | 401 | 401 | 0 | 79% / 80% / нет файла |
| `database_rewrite` — `db8b658` | 9, `messages` | 339 | 337 | 2 | 73% / 63% / 79% |

Оба падения в `database_rewrite:tests/test_db_polls.py::TestDBPolls` относятся к `add_poll_subscription`:

- `test_add_poll_subscription_returns_duplicate` (строка 548): ожидается `Failure("duplicate")`, получен `Failure(AlreadyExists("poll_subscription", (1, 123)))`.
- `test_add_poll_subscription_reports_missing_entities` (строка 562): ожидается `Failure("missing_hall")`, получен `Failure(NotFound("hall", 999))`. До проверки `missing_player` тест не доходит.

**Обработчики обеих веток вызывают `src/db.py`.** У 40 из 51 публичной функции `main:src/db.py` есть одноимённая функция в `db2.py`. В тестах выполнялись тела 48 из 51 старых функций на `main` и 26 из этих 40 новых на `database_rewrite`. Совпадение имени не означает совместимость контрактов, а выполнение строки не доказывает правильность результата.

Например, в `database_rewrite:tests/test_fund_and_subscriptions.py` тест `test_hall_payment_callback_creates_admin_player_if_missing` готовит зал и кассу через `db2`, вызывает обработчик и читает результат через `db2`. При этом **платёж проводит `db.record_hall_payment_atomic`**, а не `db2.record_hall_payment_atomic`. Аналогично, `TestGetPlayerNameFromDB` в `tests/test_db_players.py` готовит данные в новой БД, но `utils.get_player_name` читает их через старый API.

## Как повторить

Linux, CPython 3.14.10, uv 0.11.26, pytest 9.1.1. В каждой копии свой `uv.lock` и своя `.venv` (`aiogram` 3.29.0 и 3.30.0 соответственно). Из корня репозитория в Bash:

```bash
baseline() (
    set -euo pipefail
    dir=$(mktemp -d)
    trap 'rm -rf -- "$dir"' EXIT
    git archive "$1" | tar -xf - -C "$dir"
    env -i PATH="$PATH" HOME="$HOME" TZ=UTC \
        TELEGRAM_TOKEN=123456:test CHAT_ID=-1001234567890 ADMIN_USER_ID=123456789 \
        uv --directory "$dir" run --locked --offline --python 3.14 pytest -q
)
baseline cbf5de3
baseline db8b658
```

`--offline` требует заполненного кэша uv. Если пакетов ещё нет, при первом запуске уберите только этот флаг. `git archive` не берёт локальные `.env`, `data/` и незакоммиченные правки. Фикстуры `tests/conftest.py` направляют SQLite в `tmp_path`. В новой ветке `test_db` дополнительно создаёт ключ `fund_balance` со значением 0. `test_bot.py` в прогон не входит; настоящий бот не запускается.

Для привязки строк к тестам повторить с `COVERAGE_CORE=ctrace` в аргументах `env` и `--cov-context=test` после `pytest -q`. В Python 3.14 стандартный режим `sysmon` не даёт полных динамических контекстов. Данные `.coverage` нужно смотреть до удаления временного каталога.

## Карта перехода

- Первая колонка — все публичные функции `main:src/db.py`, без приватных SQL-хелперов. Потребители — команды и точки вызова на `main`; `PollService` и `BotStateService` находятся в `src/services/`, `test_bot.py` заполняет демонстрационную БД.
- Вторая колонка — фактический контракт `database_rewrite:src/db2.py`. Одноимённые функции принимают первым аргументом `db: DB`. `DBResult[T] = Result[T, DBError]`. **Нет** означает, что аналога пока нет; указано поведение, которое нужно сохранить, а не утверждённая сигнатура.
- Две последние колонки — примеры файлов, в которых выполнялось тело соответствующей функции, в том числе при подготовке данных или через сервис. Например, `poll` означает `tests/test_poll.py`. **Мок** — проверяется потребитель, но не реализация БД. Прочерк — вызов не зафиксирован или функции нет. В колонку `db2` не попали вызовы старого API из той же ветки.

### Жизненный цикл и состояние

| Операция `db.py` | Контракт `db2.py` или пробел | Потребители | Тесты `main` | Тесты `db2` |
|---|---|---|---|---|
| `init_db` | Вместо функции — `DB(path)` и `DB.close()`. Конструктор сам создаёт таблицы и меняет версию схемы; не открывать им рабочую БД | `bot.run_polling`, `bot.run_webhook`, `test_bot.py`, внутренние вызовы `db.py` | `db_polls`, `game_skips_db`, `game_refunds` | `db_players`, `db_polls` через фикстуру `test_db` |
| `create_backup` | **Нет**. Снимок SQLite; без успешной копии нельзя подтверждать возврат | `bot` при старте и остановке, `/start`, `/stop`, `/subs`, `/hall`, `/player`, `/guest`, `confirm_game_refund`, `PollService.close_poll` | `backups`, `game_refunds` | — |
| `cleanup_old_backups` | **Нет**. Удаление просроченных копий с возвратом их количества | `bot.on_startup`, `scheduler.setup_scheduler` | `backups` | — |
| `save_state` | `DBResult[None]`, несериализуемые данные → `InvalidData` | `BotStateService.persist_state`, `PollService.persist_state`, `/losiento`, `/gay` | `poll`, `backups` | `db2_transaction` |
| `load_state` | `DBResult[object]`: нет ключа → `Success(default)`, плохой JSON → `InvalidData` | `BotStateService._restore_state`, `PollService.load_persisted_state`, `/losiento`, `/gay` | `poll`, `skip_active_game` | `db2_transaction` |

### Игроки и гости

| Операция `db.py` | Контракт `db2.py` или пробел | Потребители | Тесты `main` | Тесты `db2` |
|---|---|---|---|---|
| `ensure_player` | `DBResult[None]`; обновляет username, сохраняет заданное вручную имя | Поиск адресата, `/player`, `/guest`, `/ball_donate`, оплата зала, `handle_poll_answer`, списания `PollService`, `test_bot.py` | `db_players`, `player_rename`, `handlers` | `db_players`, `fund_and_subscriptions` |
| `get_all_players` | `DBResult[list[Player]]` | `/subs`, `/player` | `db_players` | `db_players` |
| `get_players_with_balance` | `DBResult[list[Player]]`; только ненулевые балансы | `/balance` администратора | Мок: `balance_handlers` | — |
| `get_player_balance` | `DBResult[int]`, не словарь; нет игрока → `NotFound` | `/balance`, `_resolve_target`, `/pay`, `/restore`, `_process_balance_select`, баланс в составе и отчётах `PollService` | `fund_and_subscriptions`, `poll`, `game_refunds` | `fund_and_subscriptions` |
| `get_player_info` | `DBResult[Player]`, нет игрока → `NotFound`. Нужен и там, где из старого баланса брали имя или ссылку | Обработчики игроков, гостей, голосов, подписок и статистики, `poll._render_voter_name`, `PollService._format_roster_entry_name`, `utils.get_player_name` | `db_players`, `poll`, `utils` | `db_players` |
| `find_player_by_name` | `DBResult[list[Player]]`; поиск по части username или имени | `/subs`, `/stats`, `/pay`, `/restore`, `/player`, `/guest`, `/ball_donate` | `handlers`, `player_rename` | — |
| `rename_player` | **Нет**. Изменить только `fullname`, отличать пустое имя и отсутствие игрока | `/player` → `_rename_player` | `db_players`, `player_rename` | — |
| `toggle_player_ball_donate` | `DBResult[bool]`: `Success(False)` означает успешное выключение | `/ball_donate` | `db_players` | `db_players` |
| `set_player_guest` | `DBResult[None]`, нет игрока → `NotFound` | `/guest` → `_set_guest_status_result_text` | `handlers` | — |
| `get_guest_players` | `DBResult[list[Player]]` по ручному флагу | `/guest` | `handlers` | — |

### Залы, абонементы и исключения

| Операция `db.py` | Контракт `db2.py` или пробел | Потребители | Тесты `main` | Тесты `db2` |
|---|---|---|---|---|
| `get_poll_templates` | `DBResult[list[PollTemplate]]` с подписчиками | Проверка при старте, `/schedule`, `/subs`, `/hall`, `/player`, `/cancel_game`, оплата зала, `scheduler`, `PollService`, `test_bot.py` | `db_polls`, `handlers`, `poll` | `db_polls` |
| `save_poll_template` | `PollTemplateInput` → `Result[int, str]` в аннотации, ещё не `DBResult[int]`. По имени — создание/обновление, по ID — только обновление | `/hall`, `PollService._close_monthly_subscription_poll`, `test_bot.py` | `db_polls`, `handlers`, `poll` | `db_polls`, `fund_and_subscriptions` |
| `add_poll_subscription` | Вместо строковых статусов — `DBResult[None]`, `AlreadyExists` или `NotFound` для зала/игрока | `/subs` → `_add_subscription_result_text` | `db_polls`, `handlers` | `db_polls` (два падения выше) |
| `clear_paid_poll_subscriptions` | `DBResult[None]`; только шаблоны с `cost > 0` | `scheduler._schedule_monthly_subscription_poll` → синхронная `clear_job` | — | — |
| `add_game_skip` | **Нет**. Дата МСК и ID зала либо все залы; отличать повтор от вставки | `/cancel_game` | `game_skips_db`, `skip_active_game` | — |
| `remove_game_skip` | **Нет**. Без ID снять все исключения на дату, с ID — только для этого зала | `/unskip` | `game_skips_db`, `handlers` | — |
| `get_game_skips` | **Нет**. Пары «дата, ID зала или `None`», общие исключения первыми в дате | `/cancel_game`, `/unskip`, расчёт и подтверждение аренды, `scheduler`, `PollService` | `game_skips_db`, `scheduler`, `poll`, `skip_active_game` | — |

### Балансы, история и аренда

| Операция `db.py` | Контракт `db2.py` или пробел | Потребители | Тесты `main` | Тесты `db2` |
|---|---|---|---|---|
| `update_player_balance` | `DBResult[None]`, параметр `user_id` стал `player_id`; нет игрока → `NotFound` | `PollService._process_payment_deduction`, `test_bot.py` | `fund_and_subscriptions`, `poll` | `fund_and_subscriptions` |
| `add_transaction` | `DBResult[None]`; только история, без изменения баланса | `PollService._process_payment_deduction` | `fund_and_subscriptions`, `poll` | `db2_transaction`, `fund_and_subscriptions` |
| `get_fund_balance` | `DBResult[int]`; нет ключа → `InvariantViolation` вместо 0. Некорректное число всё ещё может вызвать `ValueError` | `/balance`, `/pay`, выбор игрока, аренда, месячный расчёт `PollService` | `fund_and_subscriptions`, `game_refunds` | `db2_transaction`, `fund_and_subscriptions` |
| `update_fund_balance` | `DBResult[None]`; требует существующую кассу | `test_bot.py` | `fund_and_subscriptions`, `game_refunds` | `db2_transaction`, `fund_and_subscriptions` |
| `update_player_and_fund_balance_atomic` | `DBResult[None]` вместо `bool`: игрок, касса и история вместе | `/pay`, `_process_balance_select` | Мок: `balance_handlers` | — |
| `update_player_and_transaction_atomic` | `DBResult[None]` вместо `bool`, без кассы. **Нет аргумента `subscription_json`** для снимка абонемента | `/restore`, `_process_balance_select`, `PollService._apply_subscription_charges` | `game_refunds` | — |
| `get_unpaid_halls` | `DBResult[list[PollTemplate]]` за указанный месяц | `/pay Оплата зала` → `_handle_hall_payment` | `fund_and_subscriptions` | `fund_and_subscriptions` |
| `record_hall_payment` | `DBResult[None]`; только запись об аренде, без кассы и истории | Только тесты, не обработчик | `fund_and_subscriptions` | `fund_and_subscriptions` |
| `record_hall_payment_atomic` | `DBResult[str]`, `payer_id` стал `player_id`. При вставке любой `IntegrityError` ошибочно трактуется как `AlreadyExists("poll_subscription", …)` | `process_hall_pay` | `fund_and_subscriptions` | — |

На `database_rewrite` списание абонемента ещё вызывает `update_player_balance` и `add_transaction` по отдельности. `test_casual_payment_flow` и `test_restore_does_not_affect_fund` тоже собирают операции из отдельных шагов. Они не проверяют откат атомарных функций. В `db2.py` уже есть `@query`, `@transactional` и `run_transaction`; вложенная транзакция отклоняется. Многие чтения, включая `load_state` и `get_fund_balance`, пока оформлены как `@transactional`.

### Опросы, голоса и состав

| Операция `db.py` | Контракт `db2.py` или пробел | Потребители | Тесты `main` | Тесты `db2` |
|---|---|---|---|---|
| `create_game` | `DBResult[None]`. Поля `game_date` и `target_month_snapshot` уже есть, но `PollCreationSpec` второй ветки не передаёт дату игры | `PollService.send_poll_spec` | `db_polls`, `poll`, `skip_active_game` | `db_polls` |
| `update_game_info_message` | `DBResult[None]` или `NotFound` при отсутствии игры | `PollService.send_poll_spec` | `poll`, `skip_active_game` | — |
| `update_game_last_info_text` | `DBResult[None]` или `NotFound` при отсутствии игры | `PollService._update_players_list` | `poll` | — |
| `close_game` | `DBResult[None]` вместо `bool`; меняет статус, время и ID итогового сообщения | `PollService.close_poll`, `_close_monthly_subscription_poll`, `cancel_skipped_games` | `db_polls`, `poll`, `skip_active_game` | `db_polls` |
| `save_monthly_vote` | `DBResult[None]`; замена выбора по паре «опрос, игрок» | `handle_poll_answer` | `db_polls`, `skip_active_game` | `db_polls` |
| `load_monthly_votes` | `DBResult[dict[int, list[int]]]` в аннотации. При ошибке разбора возможен `Failure(str)`; JSON `true` проходит проверку `isinstance(..., int)` | Восстановление и месячное закрытие в `PollService` | `poll`, `skip_active_game` | — |
| `get_game` | `DBResult[GameInfo]`; аргумент ошибочно `poll_id: int`, тогда как в `main` и в `GameInfo` это `str` | `PollService.load_persisted_state`, `close_poll` | `poll`, `skip_active_game` | — |
| `get_open_games` | `DBResult[list[GameInfo]]`, по времени открытия | `PollService.load_persisted_state` | `bot_lifecycle`, `poll`, `skip_active_game` | — |
| `get_open_game_by_template_id` | `DBResult[GameInfo]`; нет открытой игры → `NotFound` вместо `None` | `scheduler.create_close_poll_job`, `PollService.open_regular_poll` | `db_polls`, `poll` | `db_polls` |
| `get_open_monthly_game` | `DBResult[GameInfo]`; нет открытого опроса → `NotFound` вместо `None` | `/open_monthly`, `/close_monthly`, напоминание и закрытие в `scheduler`, `PollService.open_monthly_subscription_poll` | `db_polls`, `handlers`, `scheduler` | `db_polls` |
| `get_monthly_game_by_target_month` | **Нет**. Последний опрос на заданный месяц, в том числе закрытый | `/cancel_game`, `/unskip`, `/open_monthly`, `PollService.open_monthly_subscription_poll` | `db_polls`, `handlers` | — |
| `save_game_participants` | `list[GameParticipant]` → `DBResult[None]`; замена состава с порядком, льготами и списаниями | `PollService.close_poll` | `db_polls`, `poll`, `game_refunds` | `db_polls` |
| `count_player_regular_participations` | `DBResult[int]`; только `main` и `reserve` закрытых обычных игр | `PollService._process_payment_deduction` | `poll`, `skip_active_game` | — |

**Список игроков.** Обычные голоса пока восстанавливаются из `poll_state`, а не из `monthly_poll_votes`. В `src/poll.py` функция `build_regular_poll_roster` получает имена и флаг доната через `_render_voter_name` → `get_player_info`. Гостевой статус берётся из голоса, подписка — из `data.subs`. В `tests/test_poll.py` проверки `test_build_regular_poll_roster_*` фиксируют приоритет подписчиков в первые 14 часов и допуск гостей в основной состав с 09:00 МСК следующего дня. `TestUpdatePlayersList` проверяет текст и пропуск повторной публикации, `TestProcessPaymentDeduction` — первые четыре бесплатные игры гостя, добор до минимума и отсутствие списаний с ожидающих. Это разные проверки; одну нельзя заменять другой.

### Отмена закрытых игр и статистика

| Операция `db.py` | Контракт `db2.py` или пробел | Потребители | Тесты `main` | Тесты `db2` |
|---|---|---|---|---|
| `get_regular_games_for_date` | **Нет**. Открытые и закрытые игры по дате МСК, включая старые записи без `game_date` | `/cancel_game`, `game_cancellation.plan_cancellation`, `PollService.cancel_skipped_games` | `game_refunds`, `skip_active_game` | — |
| `get_cancellation_charges` | **Нет**. Фактические списания, снимки абонементов и прошлые возвраты; сейчас два списка `sqlite3.Row` | `game_cancellation.plan_cancellation` | `game_refunds` | — |
| `refund_closed_games_atomic` | **Нет**. Отмена, исключение, зачисления и история вместе. Сохранять `refund_poll_id`, `refund_subscription_id` и уникальность по игре и игроку; не менять кассу и аренду | `confirm_game_refund` | `game_refunds` | — |
| `get_single_game_income_stats` | `DBResult[SingleGameIncomeStats]`; доход до заданного месяца, по залам и суммарно | `PollService._close_monthly_subscription_poll` | `db_polls`, `poll` | `db_polls` |
| `get_stats_summary` | `DBResult[GamePollStatsSummary]`. В `main` возвраты исключены из пополнений; версия 9 суммирует все положительные проводки | `/stats` | `db_polls`, `game_refunds`, `skip_active_game` | `db_polls` |
| `get_poll_stats` | `DBResult[GamePollStats]` по залу | `/stats` | `db_polls` | `db_polls` |
| `get_player_stats` | `DBResult[PlayerStats]` в аннотации; при отсутствии баланса возвращается строковая ошибка | `/stats` | `db_polls` | `db_polls` |

### Только `database_rewrite`: переписка

Эти операции есть в обоих модулях ветки `db8b658`, но не входят в 51 функцию `main`. Здесь они только учтены, без изменения схемы и данных.

| Операция `db.py` | Контракт `db2.py` | Потребители | Тесты `db.py` этой ветки | Тесты `db2` |
|---|---|---|---|---|
| `insert_message` | `DBResult[None]` | `log_any_message` | `db_messages` | `db2_transaction` |
| `get_messages` | `DBResult[list[MessageRecord]]` | `summary_handler`, `get_message` | `db_messages` | — |

## Обезличенные базы v9 и v10

Пункт 1.4 проверяет уже объединённый код. В [tests/fixtures](../tests/fixtures/) лежат SQL-снимки, а не копии рабочих файлов. Данные полностью вымышлены. Для каждой версии сначала выполняются `schema_common.sql` и `schema_v9.sql` либо `schema_v10.sql`, затем `sample_data.sql` и только для v10 — `sample_data_v10.sql`. В v9 воспроизведена пустая таблица `messages` из `db8b658`, в v10 её нет.

Фикстура `baseline_db` собирает исходник без вызовов приложения и проверяет версию, целостность и внешние ключи. С пункта 2.1 [тесты](../tests/test_db_baseline.py) запускают те же сценарии после явной подготовки отдельной копии с текущей схемой через `prepare_database`. Исходную версию для выбора эталонов хранит `baseline_version`. [Проверки жизненного цикла](../tests/test_db_lifecycle.py) отдельно контролируют неизменность исходного файла, отказ при ошибках и чтение результата через `db2.DB`.

Запуск из корня проекта без подключения к Telegram:

```bash
TELEGRAM_TOKEN=123456:test CHAT_ID=-101 ADMIN_USER_ID=1002 \
  uv run --locked pytest -q -o 'addopts=--strict-markers --tb=short' tests/test_db_baseline.py
```

| Сценарий на отдельной копии | Ожидаемый результат |
|---|---|
| Повторное открытие | Касса 2500 ₽, пополнения 850 ₽, аренда 6000 ₽. За закрытую игру списано 300 ₽ с двух игроков, включая резерв. |
| Восстановление опросов | Карина и Алиса в основе, Борис в резерве, гость Виктор в ожидании при лимитах 2 + 1. Сохранились голоса за февраль, хотя опрос открыт в январе. |
| `/pay Алиса 300`, затем `/restore Борис 150` | Оба долга погашены, две новые проводки, касса выросла только на 300 ₽ до 2800 ₽. |
| `/subs add 3 Борис` дважды | Одна новая подписка на пятницу, абонементы других залов не изменились. |
| Аренда понедельника | Январь уже оплачен. За февраль списано 6000 ₽ ровно один раз, касса −3500 ₽, личные балансы не изменились. |
| Отмена 17 января | Алисе и Борису по 150 ₽. В v9 Карине 85 ₽ (425 ₽ за пять пятниц). В v10 оплачены четыре пятницы, за две отмены положено 213 ₽, из них 106 ₽ уже вернули, поэтому новая проводка — 107 ₽. Повтор не меняет балансы. |

Суммы и связи в каждой версии сверяются с её собственной историей. Ожидаемые значения заданы в тестах, а не вычисляются проверяемыми функциями.

## Контракты DBResult после пункта 2.3

Карта выше описывает исходные ветки. В `src/db2.py` операции с БД возвращают `DBResult[T] = Result[T, DBError]`. Выбирать действие нужно по типу результата, а не по тексту ошибки.

- Поиск открытого опроса (`get_open_monthly_game`, `get_open_game_by_template_id`) без совпадения даёт `Success(None)`, поиск списка — `Success([])`. Для `get_game` и чтения конкретного игрока отсутствие — `Failure(NotFound(...))`. `poll_id` — строка, ведущие нули значимы.
- `get_player_balance` возвращает целое число. Если нужны и имя, и баланс, достаточно `get_player_info`. Старые потребители `src/db.py` пока получают прежний формат.
- `get_stats_summary` не считает возвраты за отменённые игры пополнениями ни за месяц, ни за всё время. На обеих [исходных схемах](../tests/test_db_baseline.py) пополнения составляют 850 ₽, в том числе 0 ₽ в январе, несмотря на возврат 106 ₽ в v10.
- При создании зала в `PollTemplateInput` обязательны `name` и `message`. Если цены не заданы, `db2` сохраняет `cost = 0` и `cost_per_game = 0`. `get_poll_templates` и `get_unpaid_halls` возвращают полные `PollTemplate`: все ключи обязательны, `place` может быть `None`, а `subs` без подписчиков равен `[]`. При обновлении отсутствие `subs` во входных данных сохраняет подписчиков, явный `[]` очищает список.
- `save_poll_template` возвращает ID зала, `record_hall_payment_atomic` — `Success(None)`. Занятое имя, повтор подписки и повтор оплаты за пару «зал, месяц» дают `AlreadyExists`. Прочие ограничения SQLite дают `ConstraintViolation`: например, `DATATYPE` при попытке записать дробную сумму в `INTEGER` таблицы `STRICT`, `CHECK` при неверном диапазоне или `FOREIGN_KEY` при нарушении связи.
- `InvalidData` означает неверный формат данных, `InvariantViolation` — нарушение обязательного условия (например, отсутствует касса), `StorageFailure` — отказ SQLite. Эти исходы не заменяются пустой выборкой или нулём.

Оба API читают месячные голоса целиком. `[]` — отзыв голоса, отсутствие строк — пустой набор. Старая копия из `poll_state` допустима только при успешном чтении пустого набора. Битый JSON, неверный тип индекса, выход за границы вариантов опроса или отказ чтения останавливают расчёт до изменения подписок и списаний. Запись опроса в БД остаётся открытой, даже если Telegram уже остановил голосование.

Проверки: [контракты DB2](../tests/test_db_contracts.py), [подписки и залы](../tests/test_db_polls.py), [восстановление и закрытие месячного опроса](../tests/test_monthly_votes.py).

## Границы транзакций после пункта 2.4

В `src/db2.py` выбор границы зависит от числа запросов и наличия записи:

- `@query` — один `SELECT`, в том числе с `JOIN`. Не выполняет `BEGIN`, `COMMIT` или `ROLLBACK`.
- `@read_snapshot` — несколько запросов к одному снимку: шаблоны с подписчиками, неоплаченные залы и статистика. Без внешней транзакции открывает `BEGIN DEFERRED`, не резервируя право записи. Внутри транзакции использует её снимок и оставляет решение о фиксации или откате владельцу.
- `@transactional` — запись с `BEGIN IMMEDIATE`. Вложенная запись через публичную операцию даёт `Failure(InvariantViolation(...))` до выполнения её тела. Составные операции вызывают приватные шаги без собственных транзакций.

`run_transaction` завершает только ту транзакцию, которую сам открыл. `Success` приводит к `COMMIT`, `Failure` — к `ROLLBACK`. При исключении, в том числе на `COMMIT`, выполняется откат, если транзакция ещё открыта. Ошибки SQLite преобразуются в `DBError`, остальные исключения передаются вызывающему коду. При отказе на `BEGIN` операция не запускается.

[Тесты DB2](../tests/test_db2_transaction.py) проверяют команды SQLite, согласованность истории и кассы при платеже со второго соединения и откат каждого шага пополнения и оплаты зала. [Тест возврата](../tests/test_game_refunds.py) проверяет откат статусов игр, проводок, балансов и исключения в действующем `src/db.py`.
