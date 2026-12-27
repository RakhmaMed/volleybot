"""Тесты для бюджетного расчёта абонемента (calculate_subscription)."""

from rich import print

from src.services.poll_service import (
    AVG_SINGLES_PER_GAME,
    COMBO_DISCOUNT_COEFF,
    DEFAULT_SUB_PRICE,
    DISCOUNTED_MIN_SUB_PRICE,
    GAMES_PER_MONTH,
    MAX_SUB_PRICE,
    MIN_SUB_PRICE,
    SAFETY_K,
    SAVINGS_BUFFER,
    SINGLE_GAME_PRICE,
    PollService,
)
from src.services.poll_service import (
    calculate_subscription as _calculate_subscription,
)
from src.types import PollTemplate

TEST_MONTH = "2026-02"


def calculate_subscription(
    paid_polls,
    votes_by_poll,
    target_month: str = TEST_MONTH,
    fund_balance: int = 0,
    single_game_income_stats=None,
):
    """Обёртка для детерминированного месяца расчёта в тестах."""
    return _calculate_subscription(
        paid_polls,
        votes_by_poll,
        target_month=target_month,
        fund_balance=fund_balance,
        single_game_income_stats=single_game_income_stats,
    )


def _make_poll(
    name: str,
    poll_id: int = 1,
    cost: int = 150,
    cost_per_game: int = 0,
    game_day: str = "tue",
) -> PollTemplate:
    """Фабрика для создания PollTemplate с минимальными полями."""
    return PollTemplate(
        id=poll_id,
        name=name,
        message=f"Игра {name}",
        open_day="mon",
        open_hour_utc=10,
        open_minute_utc=0,
        game_day=game_day,
        game_hour_utc=18,
        game_minute_utc=0,
        cost=cost,
        cost_per_game=cost_per_game,
    )


def test_january_skips_affect_rent_and_singles_once_per_game():
    hall = _make_poll("Пятница", cost_per_game=1500, game_day="fri")
    result = _calculate_subscription(
        [hall],
        {},
        "2027-01",
        game_skips=[
            ("2027-01-01", None),
            ("2027-01-01", 1),
            ("2027-01-08", 2),
            ("2027-01-09", None),
            ("2026-12-25", None),
        ],
    )
    row = result.paid_polls[0]
    assert row.games_in_month == 4
    assert row.monthly_rent == 6000
    assert result.expected_singles_income == round(
        4 * AVG_SINGLES_PER_GAME * SINGLE_GAME_PRICE * SAFETY_K
    )
    assert "Отменены игры: 2027-01-01" in PollService._format_hall_summary(result)


def test_all_games_skipped_excludes_hall_even_after_voting():
    hall = _make_poll("Пятница", cost_per_game=1500, game_day="thu")
    hall["game_hour_utc"] = 22  # Пятница в Москве
    result = _calculate_subscription(
        [hall],
        {"Пятница": {101}},
        "2027-01",
        game_skips=[(f"2027-01-{day:02}", 1) for day in (1, 8, 15, 22, 29)],
    )
    assert result.paid_polls == []
    assert result.subscriber_charges == []
    assert result.expected_singles_income == 0


# ── Пустые / граничные входные данные ────────────────────────────────────────


class TestEmptyInputs:
    """Пустые и вырожденные входные данные."""

    def test_no_paid_polls(self):
        """Нет платных опросов — пустой результат."""
        result = calculate_subscription([], {})
        assert result.paid_polls == []
        assert result.subscriber_charges == []
        assert result.price_per_hall == DEFAULT_SUB_PRICE
        assert (
            result.combo_price
            == round(DEFAULT_SUB_PRICE * COMBO_DISCOUNT_COEFF / 10) * 10
        )

    def test_no_votes(self):
        """Есть платные опросы, но никто не голосовал."""
        polls = [_make_poll("Пятница", cost_per_game=1500)]
        result = calculate_subscription(polls, {})

        assert len(result.paid_polls) == 1
        h = result.paid_polls[0]
        assert h.name == "Пятница"
        assert h.cost_per_game == 1500
        assert h.num_subs == 0
        assert h.per_person == 0
        assert result.subscriber_charges == []
        # Цена по умолчанию, так как нет подписчиков (divisor == 0)
        assert result.price_per_hall == DEFAULT_SUB_PRICE

    def test_empty_votes_set(self):
        """Запись в votes_by_poll есть, но множество пустое."""
        polls = [_make_poll("Пятница", cost_per_game=1500)]
        result = calculate_subscription(polls, {"Пятница": set()})

        assert result.paid_polls[0].num_subs == 0
        assert result.paid_polls[0].per_person == 0
        assert result.subscriber_charges == []


# ── cost_per_game = 0 ────────────────────────────────────────────────────────


class TestZeroMonthlyCost:
    """Залы с нулевой или отсутствующей cost_per_game."""

    def test_cost_per_game_zero(self):
        """Зал с cost_per_game=0 — per_person=0, нет списаний."""
        polls = [_make_poll("Среда", cost_per_game=0)]
        votes = {"Среда": {1, 2, 3}}
        result = calculate_subscription(polls, votes)

        assert len(result.paid_polls) == 0
        assert result.subscriber_charges == []


class TestDynamicMonthlyRent:
    """Проверка динамического расчёта аренды по количеству игровых дней."""

    def test_february_vs_march_for_monday(self):
        polls = [_make_poll("Понедельник", cost_per_game=1500, game_day="mon")]
        feb = calculate_subscription(
            polls, {"Понедельник": {1}}, target_month="2026-02"
        )
        mar = calculate_subscription(
            polls, {"Понедельник": {1}}, target_month="2026-03"
        )

        assert feb.paid_polls[0].games_in_month == 4
        assert feb.paid_polls[0].monthly_rent == 6000
        assert mar.paid_polls[0].games_in_month == 5
        assert mar.paid_polls[0].monthly_rent == 7500

    def test_wildcard_game_day_uses_default_four(self):
        polls = [_make_poll("Тест", cost_per_game=1500, game_day="*")]
        result = calculate_subscription(polls, {"Тест": {1}}, target_month="2026-03")
        assert result.paid_polls[0].games_in_month == 4
        assert result.paid_polls[0].monthly_rent == 6000

    def test_cost_per_game_missing(self):
        """Зал без поля cost_per_game (по умолчанию 0)."""
        poll: PollTemplate = PollTemplate(
            id=2,
            name="Среда",
            message="Бесплатная игра",
            open_day="wed",
            open_hour_utc=10,
            open_minute_utc=0,
            game_day="wed",
            game_hour_utc=18,
            game_minute_utc=0,
            cost=0,
        )
        votes = {"Среда": {1}}
        result = calculate_subscription([poll], votes)

        assert len(result.paid_polls) == 0
        assert result.subscriber_charges == []


# ── Ценовой диапазон ─────────────────────────────────────────────────────────


class TestPriceRange:
    """Цена абонемента за 1 зал ограничена диапазоном с учетом загрузки."""

    def test_price_within_bounds(self):
        """Цена за 1 зал попадает в [400, 500]."""
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Четверг", cost_per_game=1500),
        ]
        votes = {
            "Понедельник": {1, 2, 3, 4, 5},
            "Четверг": {1, 2, 3, 6, 7},
        }
        result = calculate_subscription(polls, votes)

        assert MIN_SUB_PRICE <= result.price_per_hall <= MAX_SUB_PRICE
        assert result.price_per_hall == MAX_SUB_PRICE

    def test_price_rounded_to_10(self):
        """Цена округлена до 10 руб."""
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Четверг", cost_per_game=1500),
        ]
        votes = {
            "Понедельник": {1, 2, 3},
            "Четверг": {1, 4, 5},
        }
        result = calculate_subscription(polls, votes)

        assert result.price_per_hall % 10 == 0
        assert result.combo_price % 10 == 0
        assert result.price_per_hall == MAX_SUB_PRICE

    def test_price_clamped_at_min(self):
        """При высокой загрузке цена может опуститься ниже обычного MIN."""
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Четверг", cost_per_game=1500),
        ]
        # Очень много подписчиков — raw_price будет мал
        votes = {
            "Понедельник": set(range(100)),
            "Четверг": set(range(100)),
        }
        result = calculate_subscription(polls, votes, fund_balance=50000)

        assert DISCOUNTED_MIN_SUB_PRICE <= result.price_per_hall < MIN_SUB_PRICE
        assert result.price_per_hall == DISCOUNTED_MIN_SUB_PRICE

    def test_exactly_18_subscribers_keeps_regular_min(self):
        """Ровно 18 подписчиков на зал не включает скидочный минимум."""
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Четверг", cost_per_game=1500),
        ]
        votes = {
            "Понедельник": set(range(18)),
            "Четверг": set(range(18)),
        }
        result = calculate_subscription(polls, votes, fund_balance=50000)

        assert result.price_per_hall == MIN_SUB_PRICE

    def test_any_hall_above_18_allows_discounted_min(self):
        """Один зал с >18 подписчиками разрешает снизить общую цену."""
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Четверг", cost_per_game=1500),
        ]
        votes = {
            "Понедельник": set(range(19)),
            "Четверг": {100},
        }
        result = calculate_subscription(polls, votes, fund_balance=50000)

        assert DISCOUNTED_MIN_SUB_PRICE <= result.price_per_hall < MIN_SUB_PRICE

    def test_price_clamped_at_max(self):
        """При малом числе подписчиков цена не поднимается выше MAX."""
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Четверг", cost_per_game=1500),
        ]
        # Мало подписчиков, казна пуста — raw_price будет велик
        votes = {
            "Понедельник": {1},
            "Четверг": {2},
        }
        result = calculate_subscription(polls, votes, fund_balance=0)

        assert result.price_per_hall == MAX_SUB_PRICE

    def test_all_halls_same_per_person(self):
        """Единая цена: per_person одинаков для всех платных залов."""
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Четверг", cost_per_game=1250),
        ]
        votes = {
            "Понедельник": {1, 2, 3},
            "Четверг": {1, 4, 5},
        }
        result = calculate_subscription(polls, votes)

        paid_halls = [
            h for h in result.paid_polls if h.cost_per_game > 0 and h.num_subs > 0
        ]
        prices = {h.per_person for h in paid_halls}
        assert len(prices) == 1  # все цены одинаковые


# ── Комбо-скидка ─────────────────────────────────────────────────────────────


class TestComboDiscount:
    """Подписчики на несколько залов получают скидку."""

    def test_combo_cheaper_than_two_singles(self):
        """Комбо дешевле, чем два абонемента по отдельности."""
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Четверг", cost_per_game=1500),
        ]
        votes = {
            "Понедельник": {1, 2, 3},
            "Четверг": {1, 4, 5},
        }
        result = calculate_subscription(polls, votes)
        print(result)

        assert result.combo_price < result.price_per_hall * 2

    def test_combo_price_is_coeff_times_single(self):
        """Комбо = price_per_hall * COMBO_DISCOUNT_COEFF, округлено до 10."""
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Четверг", cost_per_game=1500),
        ]
        votes = {
            "Понедельник": {1, 2},
            "Четверг": {1, 3},
        }
        result = calculate_subscription(polls, votes)

        expected_combo = round(result.price_per_hall * COMBO_DISCOUNT_COEFF / 10) * 10
        assert result.combo_price == expected_combo

    def test_combo_subscriber_charged_combo_price(self):
        """Подписчик на оба зала платит combo_price."""
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Четверг", cost_per_game=1500),
        ]
        votes = {
            "Понедельник": {1, 2, 3},
            "Четверг": {1, 2, 4},
        }
        result = calculate_subscription(polls, votes)

        charges_by_id = {c.user_id: c for c in result.subscriber_charges}
        # user 1, 2 — комбо
        assert charges_by_id[1].total == result.combo_price
        assert charges_by_id[2].total == result.combo_price
        assert sorted(charges_by_id[1].halls) == ["Понедельник", "Четверг"]
        # user 3 — только Понедельник
        assert charges_by_id[3].total == result.price_per_hall
        assert charges_by_id[3].halls == ["Понедельник"]
        # user 4 — только Четверг
        assert charges_by_id[4].total == result.price_per_hall
        assert charges_by_id[4].halls == ["Четверг"]

    def test_all_combo_subscribers(self):
        """Все подписчики на оба зала — все платят combo_price."""
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Четверг", cost_per_game=1500),
        ]
        votes = {
            "Понедельник": {1, 2, 3},
            "Четверг": {1, 2, 3},
        }
        result = calculate_subscription(polls, votes)

        for charge in result.subscriber_charges:
            assert charge.total == result.combo_price
            assert len(charge.halls) == 2

    def test_three_hall_subscriber_charged_for_three_halls(self):
        """Подписчик на 3 зала платит тариф за 3 зала, а не combo_price за 2."""
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Пятница", cost_per_game=1500),
            _make_poll("Суббота", cost_per_game=1000),
        ]
        votes = {
            "Понедельник": {1, 2},
            "Пятница": {1, 3},
            "Суббота": {1, 4},
        }
        result = calculate_subscription(polls, votes)

        charges_by_id = {c.user_id: c for c in result.subscriber_charges}
        expected_three_hall_price = (
            round(result.price_per_hall * COMBO_DISCOUNT_COEFF / 2 * 3 / 10) * 10
        )

        assert result.tier_prices[2] == result.combo_price
        assert result.tier_prices[3] == expected_three_hall_price
        assert charges_by_id[1].total == result.tier_prices[3]
        assert charges_by_id[1].total > result.combo_price
        assert sorted(charges_by_id[1].halls) == [
            "Понедельник",
            "Пятница",
            "Суббота",
        ]

    def test_all_single_hall_subscribers(self):
        """Нет комбо — все платят price_per_hall."""
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Четверг", cost_per_game=1500),
        ]
        votes = {
            "Понедельник": {1, 2},
            "Четверг": {3, 4},
        }
        result = calculate_subscription(polls, votes)

        for charge in result.subscriber_charges:
            assert charge.total == result.price_per_hall
            assert len(charge.halls) == 1


# ── Влияние казны (fund_balance) ──────────────────────────────────────────────


class TestFundBalance:
    """Баланс казны влияет на целевую сумму сбора."""

    def _two_halls_with_votes(self):
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Четверг", cost_per_game=1500),
        ]
        votes = {
            "Понедельник": {1, 2, 3, 4, 5},
            "Четверг": {1, 2, 3, 6, 7},
        }
        return polls, votes

    def test_low_savings_higher_price(self):
        """Мало денег в казне → прирост TARGET_GROWTH → цена выше."""
        polls, votes = self._two_halls_with_votes()
        result_low = calculate_subscription(polls, votes, fund_balance=0)
        result_high = calculate_subscription(
            polls, votes, fund_balance=SAVINGS_BUFFER * 2
        )

        assert result_low.price_per_hall >= result_high.price_per_hall

    def test_full_savings_no_growth(self):
        """Казна >= SAVINGS_BUFFER → adjustment = 0."""
        polls, votes = self._two_halls_with_votes()
        result_zero = calculate_subscription(polls, votes, fund_balance=0)
        result_full = calculate_subscription(polls, votes, fund_balance=SAVINGS_BUFFER)

        # При полной казне цена не должна быть выше, чем при пустой
        assert result_full.price_per_hall <= result_zero.price_per_hall

    def test_excess_savings_negative_adjustment(self):
        """Казна >= 1.5 * SAVINGS_BUFFER → adjustment = -1000 → цена ещё ниже."""
        polls, votes = self._two_halls_with_votes()
        result_full = calculate_subscription(polls, votes, fund_balance=SAVINGS_BUFFER)
        result_excess = calculate_subscription(
            polls, votes, fund_balance=int(SAVINGS_BUFFER * 1.5)
        )

        assert result_excess.price_per_hall <= result_full.price_per_hall


# ── Один зал ─────────────────────────────────────────────────────────────────


class TestSingleHall:
    """Один платный зал — нет комбо, все платят price_per_hall."""

    def test_single_hall_no_combo(self):
        """Один зал — все подписчики single-hall."""
        polls = [_make_poll("Пятница", cost_per_game=1500)]
        votes = {"Пятница": {1, 2, 3, 4, 5}}
        result = calculate_subscription(polls, votes)

        assert result.price_per_hall > 0
        for charge in result.subscriber_charges:
            assert charge.total == result.price_per_hall
            assert charge.halls == ["Пятница"]

    def test_single_hall_price_in_range(self):
        """Один зал — цена в диапазоне [400, 500]."""
        polls = [_make_poll("Пятница", cost_per_game=1500)]
        votes = {"Пятница": set(range(10))}
        result = calculate_subscription(polls, votes)

        assert MIN_SUB_PRICE <= result.price_per_hall <= MAX_SUB_PRICE


# ── Смешанные залы (платные и бесплатные) ────────────────────────────────────


class TestMixedHalls:
    """Комбинация платных и бесплатных залов."""

    def test_free_hall_no_charges(self):
        """Бесплатный зал не влияет на цену и не создаёт списаний."""
        polls = [
            _make_poll("Среда", cost_per_game=0),
            _make_poll("Пятница", cost_per_game=1500),
        ]
        votes = {
            "Среда": {1, 2, 10, 11},
            "Пятница": {1, 2, 3},
        }
        result = calculate_subscription(polls, votes)

        # Среда: per_person == 0
        hall_by_name = {h.name: h for h in result.paid_polls}
        assert "Среда" not in hall_by_name

        # Подписчики 10, 11 — только в бесплатном зале, не должно быть списаний
        charged_ids = {c.user_id for c in result.subscriber_charges}
        assert 10 not in charged_ids
        assert 11 not in charged_ids

    def test_mixed_zero_and_paid(self):
        """Один зал бесплатный, другой платный — списание только за платный."""
        polls = [
            _make_poll("Среда", cost_per_game=0),
            _make_poll("Пятница", cost_per_game=1500),
        ]
        votes = {
            "Среда": {1, 2},
            "Пятница": {1, 2, 3},
        }
        result = calculate_subscription(polls, votes)

        assert len(result.subscriber_charges) == 3
        for charge in result.subscriber_charges:
            assert charge.total == result.price_per_hall
            assert charge.halls == ["Пятница"]


# ── Финансовый прогноз ────────────────────────────────────────────────────────


class TestProjectedSavings:
    """Проверка прогноза казны."""

    def test_projected_savings_formula(self):
        """projected_savings = fund + sub_income + singles_income - total_rent."""
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Четверг", cost_per_game=1500),
        ]
        votes = {
            "Понедельник": {1, 2, 3, 4, 5},
            "Четверг": {1, 2, 3, 6, 7},
        }
        fund = 2000
        result = calculate_subscription(polls, votes, fund_balance=fund)

        total_sub_income = sum(c.total for c in result.subscriber_charges)
        total_rent = sum(
            h.monthly_rent for h in result.paid_polls if h.monthly_rent > 0
        )
        expected = fund + total_sub_income + result.expected_singles_income - total_rent

        assert result.projected_savings == expected

    def test_expected_singles_income_formula(self):
        """Без статистики используется fallback-формула дохода от разовых."""
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Четверг", cost_per_game=1500),
        ]
        votes = {
            "Понедельник": {1},
            "Четверг": {2},
        }
        result = calculate_subscription(polls, votes)

        num_halls = 2
        expected = round(
            AVG_SINGLES_PER_GAME
            * SINGLE_GAME_PRICE
            * GAMES_PER_MONTH
            * num_halls
            * SAFETY_K
        )
        assert result.expected_singles_income == expected

    def test_expected_singles_income_capped_by_available_slots(self):
        """При высокой загрузке прогноз разовых ограничен свободными местами."""
        polls = [
            _make_poll("Понедельник", cost_per_game=1500, game_day="mon"),
            _make_poll("Пятница", cost_per_game=1500, game_day="fri"),
        ]
        votes = {
            "Понедельник": set(range(1, 17)),
            "Пятница": set(range(17, 36)),
        }
        result = calculate_subscription(polls, votes)

        # Вместимость 18+3. При 16 абонементах доступно 5 разовых,
        # при 19 абонементах доступно 2 разовых. Fallback 7 режется до 5 и 2.
        expected = round(((5 * 150 * 4) + (2 * 150 * 4)) * SAFETY_K)
        assert result.expected_singles_income == expected

    def test_expected_singles_income_uses_per_hall_stats(self):
        """При достаточной истории прогноз считается отдельно по каждому залу."""
        polls = [
            _make_poll(
                "Понедельник",
                poll_id=10,
                cost_per_game=1500,
                game_day="mon",
            ),
            _make_poll(
                "Пятница",
                poll_id=20,
                cost_per_game=1500,
                game_day="fri",
            ),
        ]
        stats = {
            "global": {
                "games_count": 10,
                "single_game_charges": 70,
                "single_game_sum": 10500,
                "avg_income_per_game": 1050.0,
            },
            "by_poll_template_id": {
                10: {
                    "games_count": 2,
                    "single_game_charges": 10,
                    "single_game_sum": 1600,
                    "avg_income_per_game": 800.0,
                },
                20: {
                    "games_count": 2,
                    "single_game_charges": 16,
                    "single_game_sum": 2400,
                    "avg_income_per_game": 1200.0,
                },
            },
        }

        result = calculate_subscription(
            polls,
            {"Понедельник": {1}, "Пятница": {2}},
            target_month="2026-05",
            single_game_income_stats=stats,
        )

        # Май 2026: 4 понедельника и 5 пятниц.
        expected = round(((800 * 4) + (1200 * 5)) * SAFETY_K)
        assert result.expected_singles_income == expected

    def test_expected_singles_income_falls_back_to_global_stats(self):
        """Новый зал без истории использует общий средний доход по платным играм."""
        polls = [_make_poll("Новый зал", poll_id=99, cost_per_game=1500)]
        stats = {
            "global": {
                "games_count": 4,
                "single_game_charges": 24,
                "single_game_sum": 3600,
                "avg_income_per_game": 900.0,
            },
            "by_poll_template_id": {},
        }

        result = calculate_subscription(
            polls,
            {"Новый зал": {1}},
            single_game_income_stats=stats,
        )

        expected = round(900 * GAMES_PER_MONTH * SAFETY_K)
        assert result.expected_singles_income == expected


# ── Структура результата ─────────────────────────────────────────────────────


class TestResultStructure:
    """Проверка корректности структуры результата."""

    def test_paid_polls_order_matches_input(self):
        """paid_polls сохраняет порядок входных платных polls."""
        polls = [
            _make_poll("Среда", cost_per_game=0),
            _make_poll("Пятница", cost_per_game=1500),
            _make_poll("Понедельник", cost_per_game=250),
        ]
        votes = {
            "Пятница": {1},
            "Понедельник": {2},
        }
        result = calculate_subscription(polls, votes)

        names = [h.name for h in result.paid_polls]
        assert names == ["Пятница", "Понедельник"]

    def test_subscriber_charges_sorted_by_user_id(self):
        """subscriber_charges отсортированы по user_id."""
        polls = [_make_poll("Пятница", cost_per_game=1500)]
        votes = {"Пятница": {99, 5, 42, 1}}
        result = calculate_subscription(polls, votes)

        user_ids = [c.user_id for c in result.subscriber_charges]
        assert user_ids == sorted(user_ids)

    def test_halls_in_charge_sorted_alphabetically(self):
        """Список залов в SubscriberCharge отсортирован по алфавиту."""
        polls = [
            _make_poll("Яблоко", cost_per_game=250),
            _make_poll("Арбуз", cost_per_game=500),
        ]
        votes = {
            "Яблоко": {1},
            "Арбуз": {1},
        }
        result = calculate_subscription(polls, votes)

        assert result.subscriber_charges[0].halls == ["Арбуз", "Яблоко"]

    def test_dataclass_fields(self):
        """Все поля SubscriptionResult заполнены."""
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Четверг", cost_per_game=1500),
        ]
        votes = {"Понедельник": {1}, "Четверг": {1}}
        result = calculate_subscription(polls, votes)

        assert isinstance(result.price_per_hall, int)
        assert isinstance(result.combo_price, int)
        assert isinstance(result.expected_singles_income, int)
        assert isinstance(result.projected_savings, int)
        assert isinstance(result.tier_prices, dict)

        h = result.paid_polls[0]
        assert isinstance(h.poll_template_id, int)
        assert isinstance(h.name, str)
        assert isinstance(h.cost_per_game, int)
        assert isinstance(h.num_subs, int)
        assert isinstance(h.per_person, int)

        c = result.subscriber_charges[0]
        assert isinstance(c.user_id, int)
        assert isinstance(c.total, int)
        assert isinstance(c.halls, list)


# ── Реальный сценарий (из test_cash.py) ──────────────────────────────────────


class TestRealWorldScenario:
    """Реалистичные сценарии использования."""

    def test_typical_two_halls(self):
        """
        Типичный сценарий: два зала по 6000₽.
        5 подписчиков на ПН, 4 на ЧТ, 3 комбо.
        Цена за 1 зал должна быть 400-500₽, комбо со скидкой.
        """
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Четверг", cost_per_game=1500),
        ]
        # Комбо: {1, 2, 3}, только ПН: {4, 5}, только ЧТ: {6}
        votes = {
            "Понедельник": {1, 2, 3, 4, 5},
            "Четверг": {1, 2, 3, 6},
        }
        result = calculate_subscription(polls, votes, fund_balance=0)
        print(result)

        assert MIN_SUB_PRICE <= result.price_per_hall <= MAX_SUB_PRICE
        assert result.combo_price < result.price_per_hall * 2
        assert result.combo_price > result.price_per_hall
        assert len(result.subscriber_charges) == 6

        charges_by_id = {c.user_id: c for c in result.subscriber_charges}
        # Комбо
        for uid in [1, 2, 3]:
            assert charges_by_id[uid].total == result.combo_price
        # Одиночные
        for uid in [4, 5, 6]:
            assert charges_by_id[uid].total == result.price_per_hall

    def test_scenario_from_test_cash(self):
        """
        Сценарий из test_cash.py: n_a=5, n_b=4, n_combo=8, savings=0.
        Ожидаем цену в диапазоне 400-500.
        """
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Четверг", cost_per_game=1500),
        ]
        # n_combo = 8: users 1-8 подписаны на оба зала
        # n_a = 5: users 9-13 только на ПН
        # n_b = 4: users 14-17 только на ЧТ
        combo_users = set(range(1, 9))
        only_mon = set(range(9, 14))
        only_thu = set(range(14, 18))

        votes = {
            "Понедельник": combo_users | only_mon,
            "Четверг": combo_users | only_thu,
        }
        result = calculate_subscription(polls, votes, fund_balance=0)

        assert MIN_SUB_PRICE <= result.price_per_hall <= MAX_SUB_PRICE
        assert (
            result.combo_price
            == round(result.price_per_hall * COMBO_DISCOUNT_COEFF / 10) * 10
        )
        assert len(result.subscriber_charges) == 17

    def test_monday_16_friday_19_real_calculation(self):
        """
        Реальный расчёт: 16 подписчиков на понедельник, 19 на пятницу.
        Пятница превышает порог 18, поэтому общий абонемент может быть ниже MIN.
        """
        polls = [
            _make_poll("Понедельник", cost_per_game=1500, game_day="mon"),
            _make_poll("Пятница", cost_per_game=1500, game_day="fri"),
        ]
        monday_users = set(range(1, 17))
        friday_users = set(range(17, 36))
        votes = {
            "Понедельник": monday_users,
            "Пятница": friday_users,
        }
        result = calculate_subscription(polls, votes, fund_balance=0)
        print(result)

        hall_by_name = {h.name: h for h in result.paid_polls}
        assert hall_by_name["Понедельник"].num_subs == 16
        assert hall_by_name["Понедельник"].games_in_month == 4
        assert hall_by_name["Понедельник"].monthly_rent == 6000
        assert hall_by_name["Пятница"].num_subs == 19
        assert hall_by_name["Пятница"].games_in_month == 4
        assert hall_by_name["Пятница"].monthly_rent == 6000

        assert result.expected_singles_income == 2940
        assert result.price_per_hall == 290
        assert DISCOUNTED_MIN_SUB_PRICE <= result.price_per_hall < MIN_SUB_PRICE
        assert result.combo_price == 490
        assert len(result.subscriber_charges) == 35
        assert sum(c.total for c in result.subscriber_charges) == 10150
        assert result.projected_savings == 1090

    def test_may_2026_monday_16_friday_19_with_overlaps(self):
        """
        Май 2026: 4 понедельника и 5 пятниц.
        Реальный набор: 16 подписчиков на понедельник, 19 на пятницу,
        10 пересечений между залами.
        """
        polls = [
            _make_poll("Понедельник", cost_per_game=1500, game_day="mon"),
            _make_poll("Пятница", cost_per_game=1500, game_day="fri"),
        ]
        monday_names = [
            "player_01",
            "player_02",
            "player_03",
            "player_04",
            "player_05",
            "player_06",
            "player_07",
            "player_08",
            "player_09",
            "player_10",
            "player_11",
            "player_12",
            "player_13",
            "player_14",
            "player_15",
            "player_16",
        ]
        friday_names = [
            "player_01",
            "player_02",
            "player_03",
            "player_04",
            "player_05",
            "player_06",
            "player_07",
            "player_08",
            "player_09",
            "player_10",
            "player_17",
            "player_18",
            "player_19",
            "player_20",
            "player_21",
            "player_22",
            "player_23",
            "player_24",
            "player_25",
        ]
        player_ids = {
            name: idx
            for idx, name in enumerate(sorted(set(monday_names) | set(friday_names)), 1)
        }
        votes = {
            "Понедельник": {player_ids[name] for name in monday_names},
            "Пятница": {player_ids[name] for name in friday_names},
        }
        result = calculate_subscription(
            polls,
            votes,
            target_month="2026-05",
            fund_balance=0,
        )
        print(
            {
                "overlap_names": sorted(set(monday_names) & set(friday_names)),
                "result": result,
            }
        )

        hall_by_name = {h.name: h for h in result.paid_polls}
        assert hall_by_name["Понедельник"].num_subs == 16
        assert hall_by_name["Понедельник"].games_in_month == 4
        assert hall_by_name["Понедельник"].monthly_rent == 6000
        assert hall_by_name["Пятница"].num_subs == 19
        assert hall_by_name["Пятница"].games_in_month == 5
        assert hall_by_name["Пятница"].monthly_rent == 7500

        combo_charges = [c for c in result.subscriber_charges if len(c.halls) == 2]
        single_charges = [c for c in result.subscriber_charges if len(c.halls) == 1]
        assert len(combo_charges) == 10
        assert len(single_charges) == 15
        assert len(result.subscriber_charges) == 25

        assert result.expected_singles_income == 3150
        assert result.price_per_hall == 350
        assert DISCOUNTED_MIN_SUB_PRICE <= result.price_per_hall < MIN_SUB_PRICE
        assert result.combo_price == 600
        assert sum(c.total for c in result.subscriber_charges) == 11250
        assert result.projected_savings == 900

    def test_with_free_wednesday(self):
        """
        Два платных зала + бесплатный.
        Бесплатный зал не влияет на расчёт.
        """
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Среда", cost_per_game=0),
            _make_poll("Четверг", cost_per_game=1500),
        ]
        votes = {
            "Понедельник": {1, 2, 3, 4, 5},
            "Среда": {1, 2, 10, 11, 12},
            "Четверг": {1, 2, 3, 6, 7},
        }
        result = calculate_subscription(polls, votes)

        hall_by_name = {h.name: h for h in result.paid_polls}
        assert "Среда" not in hall_by_name
        assert hall_by_name["Понедельник"].per_person == result.price_per_hall
        assert hall_by_name["Четверг"].per_person == result.price_per_hall

        # Подписчики бесплатного зала не платят
        charged_ids = {c.user_id for c in result.subscriber_charges}
        assert 10 not in charged_ids
        assert 11 not in charged_ids
        assert 12 not in charged_ids


# ── Голоса за неизвестные опросы ──────────────────────────────────────────────


class TestVotePollMismatch:
    """Случаи расхождения между голосами и шаблонами."""

    def test_votes_for_unknown_poll(self):
        """Голоса за опрос, которого нет в paid_polls — игнорируются."""
        polls = [_make_poll("Пятница", cost_per_game=1500)]
        votes = {
            "Пятница": {1, 2},
            "Неизвестный": {3},
        }
        result = calculate_subscription(polls, votes)

        charges_by_id = {c.user_id: c for c in result.subscriber_charges}
        assert 3 not in charges_by_id

    def test_poll_without_votes(self):
        """Платный опрос без голосов — в paid_polls, но без списаний."""
        polls = [
            _make_poll("Понедельник", cost_per_game=1500),
            _make_poll("Пятница", cost_per_game=250),
        ]
        votes = {"Пятница": {1, 2}}
        result = calculate_subscription(polls, votes)

        hall_by_name = {h.name: h for h in result.paid_polls}
        assert hall_by_name["Понедельник"].num_subs == 0
        assert hall_by_name["Понедельник"].per_person == 0

        # Списание только с подписчиков Пятницы
        for charge in result.subscriber_charges:
            assert charge.halls == ["Пятница"]


# ── Отрицательный cost_per_game ────────────────────────────────────────────────


class TestNegativeMonthlyCost:
    """Отрицательная cost_per_game обрабатывается как нулевая."""

    def test_negative_cost_per_game_ignored(self):
        """Зал с отрицательной cost_per_game — per_person=0, нет списаний."""
        polls = [_make_poll("Глюк", cost_per_game=-125)]
        votes = {"Глюк": {1, 2}}
        result = calculate_subscription(polls, votes)

        assert len(result.paid_polls) == 0
        assert result.subscriber_charges == []
