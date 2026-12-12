from tariffs import price_rub, price_stars, period_days, MONTHLY_RUB


def test_anchor_two_devices_one_month():
    assert price_rub(2, 1) == 359
    assert MONTHLY_RUB[2] == 359


def test_ten_devices_two_months_is_exact():
    assert period_days(2) == 60
    assert period_days(6) == 180
    assert period_days(12) == 0
    price = price_rub(10, 2)
    assert price is not None
    assert price_rub(10, 1) == MONTHLY_RUB[10]
    # два месяца дешевле, чем два раза по месяцу
    assert price < MONTHLY_RUB[10] * 2


def test_longer_period_is_cheaper_per_month():
    for devices in range(1, 11):
        monthly = []
        for months in range(1, 7):
            total = price_rub(devices, months)
            assert total > 0
            monthly.append(total / months)
            assert price_stars(devices, months) >= 1
        assert monthly == sorted(monthly, reverse=True)
        assert monthly[0] > monthly[-1]


def test_unknown_tariff_rejected():
    assert price_rub(11, 1) is None
    assert price_rub(2, 12) is None
    assert period_days(0) == 0
