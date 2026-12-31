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

## Одно соединение после пункта 2.5

В обоих режимах запуска [`_application`](../src/bot.py) открывает готовый файл до создания сервисов и передаёт один `db2.DB` сервисам, обработчикам и планировщику. Путь фиксируется на весь запуск. При остановке бот останавливает планировщик, отменяет отложенные обновления списков, сохраняет состояние и делает копию. Контекст закрывает соединение и при исключении, даже если диспетчер не успел зарегистрировать или вызвать `shutdown`.

- Операции `src/db.py` и `src/db2.py` принимают `db` первым аргументом. Форматы результатов пока различаются. Оба API используют явные границы транзакций: при `autocommit=True` нельзя полагаться на `conn.commit()` или закрытие соединения в конце запроса. Внутри транзакции нет `await`.
- Задачи с доступом к SQLite выполняются в потоке event loop. `monthly_subs_clear` вызывает `db2.clear_paid_poll_subscriptions` и сообщает планировщику об ошибке при `Failure`. Синхронная `backup_cleanup` получает только путь и работает с файлами. При копировании отдельно открывается только файл назначения.

[Тесты запуска](../tests/test_bot_lifecycle.py) проверяют polling и webhook без сети, смену переменной окружения, сохранение состояния и закрытие при сбоях. [Тесты планировщика](../tests/test_scheduler.py) проверяют поток выполнения SQL через настоящий APScheduler. [Тесты транзакций](../tests/test_db2_transaction.py) проверяют запрет доступа из другого потока и сохранение внешней транзакции при вызовах старого API.

## Перед удалением db.py

На конец 2.5 полный прогон на временных файлах: **549 passed**. Это точка сравнения, а не требование сохранять дубли тестов двух API. [Карта перехода](#карта-перехода) выше относится к исходным веткам. На момент 2.5 у `src/db.py` осталось 49 публичных функций: 39 имеют одноимённые функции в `src/db2.py`, для 10 ещё требуется перенос по [плану 1](PLAN_01_PYTHON.md).

| Пункт | Что есть только в старой реализации | Где проверять поведение |
|---|---|---|
| 2.7 | `create_backup`, `cleanup_old_backups` | `tests/test_backups.py`, `tests/test_bot_lifecycle.py` |
| 2.8 | `rename_player` | `tests/test_db_players.py`, `tests/test_player_rename.py` |
| 2.9 | `add_game_skip`, `remove_game_skip`, `get_game_skips` | `tests/test_game_skips_db.py`, `tests/test_skip_active_game.py` |
| 2.10 | `get_regular_games_for_date`, `get_monthly_game_by_target_month` | `tests/test_game_refunds.py`, `tests/test_db_polls.py` |
| 2.11 | `get_cancellation_charges`, аргумент `subscription_json` у `update_player_and_transaction_atomic` | `tests/test_game_refunds.py`, `tests/test_poll.py` |
| 2.12 | `refund_closed_games_atomic` | `tests/test_game_refunds.py`, `tests/test_db_baseline.py` |

Для совпадающих имён сверять не только `DBResult`, но и параметры: `record_hall_payment_atomic` принимает `player_id` вместо `payer_id`, `update_player_balance` — `player_id` вместо `user_id`. Для баланса и профиля действуют [контракты 2.3](#контракты-dbresult-после-пункта-23).

## После удаления db.py

**Пункт 2.6.** В рабочем дереве нет `src/db.py` и слоя совместимости. Снимок 2.5 сохранён в локальном `git stash` под именем `VolleyBot 2.5 before removing src/db.py` (`51633b4e`). Он не входит в историю ветки на сервере. Посмотреть исходник без восстановления в рабочем дереве: `git --no-pager show 51633b4e:src/db.py`.

Загрузка `tests/conftest.py` больше не импортирует сервисы, а импорт `AdminService` не загружает состояние бота и опросы. В смешанных тестовых модулях отложенные импорты Python 3.15 позволяют запускать проверки DB2 отдельно. Сценарии, которым всё ещё нужен старый модуль, не отключены.

Проверки контрактов, транзакций, валидации и жизненного цикла файла на временных БД: **86 passed**.

```bash
.venv/bin/python -m pytest -q -o 'addopts=--strict-markers --tb=short --show-capture=no' \
  tests/test_db_contracts.py tests/test_db2_transaction.py \
  tests/test_db_validation.py tests/test_db_lifecycle.py
```

**Общий прогон на момент 2.6 не проходит.** Обычный pytest останавливается на 11 ошибках сбора. С `--continue-on-collection-errors` результат: 243 passed, 32 failed, 15 errors (11 при сборе и 4 при подготовке тестов). Причина — прямые или косвенные импорты `src.db`:

| Где прерывается проверка | Модули в `tests/` |
|---|---|
| Сбор, прямой импорт | `test_backups.py`, `test_game_refunds.py`, `test_game_skips_db.py`, `test_handlers.py`, `test_player_rename.py`, `test_poll.py`, `test_scheduler.py`, `test_skip_active_game.py` |
| Сбор, импорт через приложение | `test_balance_handlers.py`, `test_bot_lifecycle.py`, `test_calculate_subscription.py` |
| Выполнение отдельных сценариев | `test_db_baseline.py`, `test_db_messages.py`, `test_db_players.py`, `test_db_polls.py`, `test_fund_and_subscriptions.py`, `test_monthly_votes.py` |

Для сравнения те же тесты на изолированном снимке приложения 2.5 дали **543 passed**. Убраны шесть повторов проверки отката платежей для удалённого API и дублирующая проверка истории переписки. Проверка запрета бэкапа во время записи вынесена в `test_backups.py`. На текущей ветке запуск бота и `test_bot.py` пока заблокирован.

## Резервные копии после пункта 2.7

- `db2.create_backup(db, reason) -> DBResult[Path]` вызывает `db.conn.backup()` в потоке владельца соединения. Открывается только файл назначения. Внутри транзакции возвращается `Failure(InvariantViolation(...))` без фиксации или отката чужой записи.
- Снимок публикуется в `db.path.parent / "backups"` только после закрытия назначения. Имя содержит время UTC с микросекундами и нормализованную причину. При совпадении имени существующая копия не заменяется. Ошибки файловой системы и SQLite возвращаются как `StorageFailure`; для SQLite сохраняется код ошибки, если он доступен.
- `db2.cleanup_old_backups(db_path, retention_days=10, now=None) -> DBResult[int]` работает без соединения. Учитывается время изменения обычных файлов `*.sqlite3` непосредственно в `backups/`. На границе срока файл остаётся. Отсутствие каталога даёт `Success(0)`, ошибка чтения или удаления — `Failure`, а не успешный счётчик. Уже удалённые файлы не восстанавливаются при последующей ошибке.

[Тесты хранилища](../tests/test_backups.py) восстанавливают один файл снимка, проверяют его через `validate_database` и повторно открывают через `DB`. Платёж из WAL должен присутствовать, а более поздний платёж — нет. [Инструкция по восстановлению](CONFIGURATION.md#восстановление-из-резервной-копии).

```bash
.venv/bin/python -m pytest -q -o 'addopts=--strict-markers --tb=short --show-capture=no' \
  tests/test_backups.py tests/test_db_contracts.py tests/test_db2_transaction.py \
  tests/test_db_validation.py tests/test_db_lifecycle.py
```

На момент 2.7 прошли 13 тестов копий и 86 проверок DB2. Общий прогон с `--continue-on-collection-errors`: 256 passed, 32 failed, 15 errors. Все сбои связаны с импортами `src.db`. В списке ошибок сбора вместо `test_backups.py` теперь [test_backup_hooks.py](../tests/test_backup_hooks.py): проверки вызовов из обработчиков и `PollService` отделены от проверок хранилища.

При подключении потребителей в разделе 3 разбирать `Success` и `Failure` явно. В частности, возврат не должен начинаться при ошибке создания копии, а задача APScheduler должна сообщать об ошибке очистки: простой возврат `Failure` планировщик сочтёт успешным выполнением.

## Переименование игрока после пункта 2.8

`db2.rename_player(db, user_id, fullname) -> DBResult[None]` обрезает пробельные символы по краям и обновляет только `fullname` и `updated_at` существующего игрока. При следующем голосовании `ensure_player` может обновить Telegram username, но сохраняет заданное вручную имя.

- `Success(None)` — имя сохранено. Спецсимволы хранятся буквально, экранирование для Telegram выполняется при выводе.
- `Failure(InvalidData("fullname", ...))` — после обрезки имя пустое.
- `Failure(NotFound("player", user_id))` — игрока нет. Новая запись не создаётся.
- При отказе SQLite транзакция откатывается. Ошибка хранилища возвращается как `StorageFailure` с именем операции `rename_player`, а не как отсутствие игрока.

[Тесты DB2](../tests/test_db_players.py) проверяют в том числе откат после сбоя триггера `AFTER UPDATE`. Перенос обработчика `/player rename` и [интеграционных тестов](../tests/test_player_rename.py) остаётся в пункте 3.6.

## Исключения из расписания после пункта 2.9

`GameSkip` — пара `(game_date, hall_id)`: дата по Москве в формате `YYYY-MM-DD` и ID зала либо `None`. Неверная дата или тип ID дают `InvalidData`. При ошибке чтения нельзя считать расписание свободным от исключений.

- `db2.add_game_skip(db, game_date, hall_id=None)` добавляет одну запись. Общая отмена и отмены отдельных залов могут сосуществовать. Повтор той же пары даёт `Failure(AlreadyExists("game_skip", (game_date, hall_id)))`, неизвестный зал — `Failure(NotFound("hall", hall_id))`.
- `db2.remove_game_skip(db, game_date, hall_id=None)` с ID снимает только отмену конкретного зала, без ID — **все** отмены на дату, даже если общей записи нет. Если ничего не удалено, возвращает `Failure(NotFound("game_skip", (game_date, hall_id)))`. Обе операции записи возвращают `Success(None)` только при изменении данных.
- `db2.get_game_skips(db) -> DBResult[GameSkips]` возвращает список кортежей по возрастанию даты и ID зала, общая отмена первой в каждой дате. Пустая таблица даёт `Success([])`, ошибка SQLite — `Failure`, повреждённая дата прерывает чтение всего списка.

[11 тестов исключений](../tests/test_game_skips_db.py) прошли, включая подготовку v9 и v10, повторное открытие БД, каскадное удаление и откат после `AFTER INSERT`. Всего в независимом наборе DB2 — 140 passed. Общий прогон с `--continue-on-collection-errors`: 275 passed, 25 failed, 14 errors, из них 10 при сборе. Оставшиеся сбои связаны с импортами `src.db`. Перенос планировщика и команд `/cancel_game` и `/unskip` остаётся в разделе 3.

## Поиск игр после пункта 2.10

- `db2.get_regular_games_for_date(db, game_date, hall_id=None) -> DBResult[list[GameInfo]]` ищет открытые и закрытые обычные игры на дату МСК. Без ID ищет по всем залам. Отменённые игры и месячные опросы не входят в выборку. Нет совпадений — `Success([])`.
- Сохранённая `game_date` имеет приоритет, даже если шаблон изменили или удалили. Для записей без даты нужен существующий шаблон. По `opened_at` и расписанию `next_game_moscow` определяет ближайшую игру, в том числе через семь московских календарных дней. Вычисленная дата попадает только в результат, не в БД. Повреждённое время открытия старого опроса даёт `InvalidData` с его ID.
- `db2.get_monthly_game_by_target_month(db, target_month) -> DBResult[GameInfo | None]` возвращает последний по `opened_at` месячный опрос с заданным `target_month_snapshot`, независимо от статуса. Месяц открытия не заменяет отсутствующий снимок. Нет совпадений — `Success(None)`.
- Неверные даты, месяцы и типы ID зала дают `InvalidData`. Сбой SQLite не означает отсутствие игр: оба запроса возвращают `Failure`.

[Поиск игр](../tests/test_db_polls.py), [контракты ошибок](../tests/test_db_contracts.py) и [эталоны v9/v10](../tests/test_db_baseline.py): 9 целевых проверок прошли. Расширенный независимый набор DB2 с эталонами — 175 passed. Общий прогон с `--continue-on-collection-errors`: 282 passed, 24 failed, 14 errors, из них 10 при сборе. Оставшиеся сбои связаны с импортами `src.db`. В `test_db_polls.py` этот импорт больше не нужен.

## История списаний после пункта 2.11

`db2.update_player_and_transaction_atomic(..., *, subscription_json=None)` сохраняет снимок абонемента в той же проводке, что и списание. Изменение баланса игрока и запись истории фиксируются вместе, касса не меняется. Снимок сохраняется как исходная строка: от порядка залов зависит распределение остатка стоимости комбо. Только `NULL` означает отсутствие разбивки. При записи и чтении проверяются уникальность ключей JSON, ID залов, положительное целое число игр и список исключённых дат. Повреждённый снимок даёт `InvalidData`, а не расчёт по старому описанию.

`db2.get_cancellation_charges(db, poll_id, hall_id, month) -> DBResult[CancellationCharges]` читает два списка на одном снимке SQLite через `@read_snapshot`:

- `ParticipantCharge` по ID игрока — фактически списанная сумма, источник списания и признак подписчика на момент закрытия игры.
- `SubscriptionDebit` по ID проводки — все покупки абонементов за месяц из описания, включая покупки до начала месяца и игроков вне состава. `paid` — положительная сумма исходного списания. `previous_games` и `returned` — количество и сумма возвратов по этой проводке **только за указанный зал**. `hall_id=None` учитывает только возвраты с `poll_template_id IS NULL`.

[Тесты истории](../tests/test_db_charges.py) проверяют запись возврата между двумя `SELECT` в WAL: его видит лишь следующий запрос. [Тесты транзакций](../tests/test_db2_transaction.py) проверяют откат после изменения баланса и вставки проводки. На [копиях v9/v10](../tests/test_db_baseline.py) проверено списание №11 без разбивки и с разбивкой и возвратом 106 ₽ соответственно.

На момент 2.11 прошли 25 целевых проверок и 193 теста расширенного набора DB2. Общий прогон с `--continue-on-collection-errors`: 300 passed, 24 failed, 14 errors, из них 10 при сборе. Оставшиеся сбои связаны с импортами `src.db`. Применение возвратов остаётся в пункте 2.12, перенос потребителей — в разделе 3.

## Возвраты и приёмка DB API после пункта 2.12

`db2.refund_closed_games_atomic(db, game_date, hall_id, poll_ids, refunds) -> DBResult[None]` применяет готовый расчёт в одной транзакции `BEGIN IMMEDIATE`. `Success(None)` означает, что все выбранные закрытые игры отменены, дата зафиксирована, возвраты записаны, балансы игроков изменены и исключение из расписания установлено. Существующее исключение не препятствует зачислению. Касса и аренда не меняются, в сводке возвраты не считаются пополнениями.

- Проводки возврата связаны с игрой через `refund_poll_id`, для абонемента — также с исходным списанием через `refund_subscription_id`. ID и название зала берутся из игры, даже при отмене сразу во всех залах.
- `InvalidData` — нет игр в расчёте, возврат не относится к выбранной игре или переданы некорректные данные. Пустой список **возвратов** допустим. `NotFound` — нет игры или подходящего списания абонемента этого игрока за месяц игры.
- `InvariantViolation` — игра уже отменена, не соответствует условиям отмены или изменилась сумма предыдущих возвратов по списанию за конкретный зал. Расчёт нужно построить заново. Повтор проводки по паре «игра, игрок» даёт `AlreadyExists("refund", (poll_id, player_id))`.
- Любой отказ откатывает всю операцию. [Тесты возвратов](../tests/test_db_refunds.py) вызывают сбой после смены статуса, вставки проводки, изменения баланса и записи исключения. [Эталоны v9/v10](../tests/test_db_baseline.py) проверяют применение заранее известных сумм независимо от сервиса расчёта: разовые возвраты по 150 ₽, за абонемент — 85 ₽ в v9 и 107 ₽ в v10 при ранее возвращённых 106 ₽.

**Приёмочный набор DB2: 215 passed**, без загрузки `src.handlers`. Повторить на временных базах:

```bash
.venv/bin/python -m pytest -q -o 'addopts=--strict-markers --tb=short --show-capture=no' \
  tests/test_db_refunds.py tests/test_db_charges.py tests/test_db_polls.py \
  tests/test_game_skips_db.py tests/test_db_players.py tests/test_backups.py \
  tests/test_db_contracts.py tests/test_db2_transaction.py \
  tests/test_db_validation.py tests/test_db_lifecycle.py \
  tests/test_db_baseline.py::test_reopen_preserves_money_and_game_history \
  tests/test_db_baseline.py::test_find_games_by_moscow_date_and_subscription_month \
  tests/test_db_baseline.py::test_pay_and_restore_have_different_effects_on_fund \
  tests/test_db_baseline.py::test_subscription_is_added_only_once_to_the_selected_hall \
  tests/test_db_baseline.py::test_hall_rent_is_charged_once_per_month \
  tests/test_db_baseline.py::test_cancellation_charges_use_original_debit_and_hall_refunds \
  tests/test_db_baseline.py::test_refund_applies_once_without_changing_fund_or_rent
```

Общий прогон с `--continue-on-collection-errors`: 322 passed, 24 failed, 14 errors, из них 10 при сборе. Причина оставшихся сбоев — импорты `src.db`. Проверка DB API не заменяет перенос `game_cancellation` в пункте 3.5 и подтверждения возврата с бэкапом в пункте 3.8.

## Состояние после пункта 3.1

`BotStateService` и методы `PollService.load_persisted_state()` и `persist_state()` используют DB2. Конструктор и методы жизненного цикла прерывают операцию через `StateError`, сохраняя типизированную причину в `error`. Повреждённый JSON или неверные поля (`InvalidData`) отличаются от отказа SQLite (`StorageFailure`).

- Только отсутствие `bot_state` означает первый запуск с включённым ботом и настроенным чатом. В сохранённой записи обязательны логический `bot_enabled` и целочисленный `chat_id`. Новый `CHAT_ID` из конфигурации сохраняется без изменения флага `/stop`. Изменения в памяти вступают в силу после записи.
- `poll_state`, игры, подписки и месячные голоса читаются в одном снимке SQLite. Для открытой игры используются её снимки и актуальные подписки зала. Порядок обычных голосов сохраняется; пропущенное время голоса берётся из времени открытия. Только успешное чтение пустой таблицы голосов конкретной месячной игры разрешает взять ответы из кэша.
- Если открытых игр нет, `NotFound("game", poll_id)` позволяет восстановить старый опрос только из `poll_state`. Закрытые и отменённые игры не возвращаются. При ошибке остаются прежние опросы и задачи; сохранение заблокировано до успешного повторного чтения. В БД записываются данные опросов, а не задачи Telegram.

[Проверка тарифов](CONFIGURATION.md#docker-и-flyio) перенесена из уведомлений при запуске в `db_admin validate` перед деплоем. В тестах используются временные файлы, локальный запуск переданного валидатора и подмена `flyctl` и `docker`. Проверка на стенде остаётся в разделе 7.

**92 passed** без загрузки `src.db` и `src.handlers`. Четыре теста закрытия месячного опроса относятся к пункту 3.4 и запускаются в общем наборе:

```bash
TELEGRAM_TOKEN=123456:test CHAT_ID=-101 ADMIN_USER_ID=1002 \
  .venv/bin/python -m pytest -q -o 'addopts=--strict-markers --tb=short --show-capture=no' \
  tests/test_state.py tests/test_db_baseline.py::test_restore_open_polls \
  tests/test_monthly_votes.py tests/test_deploy.py tests/test_db_validation.py -k 'not test_close'
```

Приёмочный набор DB2 с проверкой тарифов: **216 passed**. Общий прогон с `--continue-on-collection-errors`: **422 passed, 21 failed, 9 errors**. Оставшиеся сбои связаны с импортами удалённого `src.db`, в том числе в построении состава, закрытии опросов и обработчиках.

## Состав после пункта 3.2

До переноса [эталоны состава и HTML](../tests/test_roster.py) проверены на отдельной копии [снимка 2.5](#после-удаления-dbpy). Вместе с прежними проверками состава, обновления, закрытия и списаний: **42 passed, 30 deselected**. На DB2 сохранены те же ожидания:

- Участники группы идут перед гостями. Внутри каждой группы приоритет действует для подписчиков, проголосовавших не позднее чем через 14 часов после открытия. Затем порядок определяют `update_id`, время голоса и ID игрока. После 14 часов звезда остаётся, но приоритета нет.
- До 09:00 МСК следующего дня гости попадают только в резерв и лист ожидания, даже при свободных местах в основном составе. Проверены обе стороны границы, смена месяца, нумерация, значки, ссылки, экранирование и точный текст промежуточного и итогового сообщений.

`build_regular_poll_roster` читает профили из одного снимка DB2. Расчёт получает профили, время и лимиты явно. Имя и донат берутся из профиля, статус гостя — из голоса, подписка — из опроса. Промежуточный текст не требует повторного чтения. После списаний `PollService` сохраняет имена из состава, но для ссылок и остатков читает новый снимок. Подтверждённый `balance_after` имеет приоритет, в том числе при нулевом остатке.

Только `NotFound("player", id)` допускает показ старого голоса с именем из опроса и без счёта (`0₽`). Отказ SQLite или `None` вместо `DBResult` прерывает построение списка до редактирования сообщения. После `ensure_player` отсутствие игрока тоже останавливает расчёт: для разовой игры нужен числовой баланс, для абонемента — профиль с именем и балансом. [Тесты профилей](../tests/test_poll.py) проверяют также запись из второго соединения в WAL между чтениями двух игроков.

**26 passed, 52 deselected** на временных БД, включая восстановление из v9 и v10:

```bash
TELEGRAM_TOKEN=123456:test CHAT_ID=-101 ADMIN_USER_ID=1002 \
  .venv/bin/python -m pytest -q -o 'addopts=--strict-markers --tb=short --show-capture=no' \
  tests/test_roster.py tests/test_db_baseline.py::test_restore_open_polls_and_roster \
  tests/test_poll.py -k 'roster or sort_voters or test_update_players_list_skips'
```

Приёмочный набор DB2: **216 passed**. Обычный `pytest` останавливается на 8 ошибках сбора. С `--continue-on-collection-errors`: **467 passed, 52 failed, 8 errors**. Все оставшиеся сбои связаны с импортами `src.db`. Вместо одной ошибки сбора `tests/test_poll.py` теперь видны 33 отдельных падения в ещё не перенесённых сценариях. Обновление записи игры, открытие, закрытие и сами списания относятся к пунктам 3.3 и 3.4.

## Обычные опросы после пункта 3.3

В [PollService](../src/services/poll_service.py) методы `open_regular_poll` и `send_poll_spec` возвращают `PollOpenResult`. Поле `chat_id` учитывает миграцию группы. Подтверждением открытия служит только заполненный `poll_id`. Для этого Telegram должен вернуть опрос, а DB2 должна зафиксировать игру и `poll_state` в одной транзакции. При отказе записи бот уведомляет администратора и не берёт опрос в управление. Отсутствие отдельного сообщения со списком по-прежнему допустимо.

- При восстановлении сохраняются правила [пункта 3.1](#состояние-после-пункта-31). После успешного редактирования сообщения новый текст сохраняется в `games` вместе с кэшем голосов. При отказе записи остаётся прежний текст. Для старого опроса только из кэша отсутствие строки игры даёт явный `NotFound` при записи текста и исключает списания.
- Перед закрытием проверяются статус игры, наличие данных в памяти, резервная копия и исключения из расписания. Разовая цена берётся из действующего шаблона по имени. При успешном поиске без совпадения сохраняется прежнее поведение без списаний. Ошибка чтения шаблонов, балансов или числа гостевых игр прерывает расчёт.
- `finalize_regular_game` повторно проверяет статус и остатки. Балансы, проводки, состав, закрытие игры и удаление из кэша фиксируются вместе. Касса не меняется. При отказе игра остаётся доступной для повторного расчёта. Отчёты отправляются только после коммита, без сетевых вызовов в транзакции.
- ID итогового сообщения записывается после ответа Telegram. Отказ этой записи даёт `StateError` для `final_message_id` при уже закрытой игре. Сбой публикации не запускает повторные списания. Подтверждение фактической остановки голосования и повторная публикация относятся к разделу 6.

[Тесты сервиса](../tests/test_poll.py) проверяют отказы SQLite на каждом этапе, включая списание со второго игрока и сохранение кэша, отмену во время отправки и повтор после сбоя. На [копиях v9 и v10](../tests/test_db_baseline.py) основа и резерв платят по 150 ₽. У подписчицы и гостя в ожидании балансы не меняются. После перезапуска остаётся только опрос за февраль с прежними голосами.

Целевые проверки на временных БД с подменой Telegram дали **147 passed, 6 deselected**. Приёмочный набор DB2 дал **216 passed**.

```bash
TELEGRAM_TOKEN=123456:test CHAT_ID=-101 ADMIN_USER_ID=1002 \
  .venv/bin/python -m pytest -q -o 'addopts=--strict-markers --tb=short --show-capture=no' \
  tests/test_poll.py tests/test_roster.py tests/test_state.py \
  tests/test_backup_hooks.py::TestBackupHooks::test_close_poll_creates_daily_backup \
  tests/test_db_baseline.py::test_restore_open_polls \
  tests/test_db_baseline.py::test_restore_open_polls_and_roster \
  tests/test_db_baseline.py::test_close_restored_regular_poll_once \
  -k 'not test_monthly_poll and not test_build_monthly and not test_close_monthly'
```

Обычный `pytest` останавливается на 7 ошибках сбора. С `--continue-on-collection-errors` результат **532 passed, 27 failed, 7 errors**. На исходном коммите `c0bd833` было 467 passed, 52 failed, 8 errors. Все оставшиеся сбои связаны с импортами удалённого `src.db`. В `test_backup_hooks.py` теперь выполняется проверка копии перед закрытием обычной игры. Вместо одной ошибки сбора видны три падения в месячном опросе и командах `/start` и `/stop`. Перенос месячных опросов, самого планировщика и обработчиков остаётся в следующих пунктах.
