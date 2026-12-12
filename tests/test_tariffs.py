from tariffs import price_rub, price_stars, period_days, month_label


def test_old_catalog():
    assert price_rub(1, 1) == 149
    assert price_rub(2, 1) == 249
    assert price_rub(5, 12) == 5499
    assert price_stars(2, 1) == 135
    assert price_stars(5, 12) == 2970
    assert period_days(1) == 30
    assert period_days(3) == 90
    assert period_days(12) == 365
    assert month_label(12) == "1 год"


def test_unknown_tariff_rejected():
    assert price_rub(10, 2) is None
    assert price_rub(2, 6) is None
    assert price_rub(3, 1) is None
    assert period_days(2) == 0
