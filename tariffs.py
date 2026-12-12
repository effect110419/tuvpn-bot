"""Тарифы TuVPN. Один источник для бота и вебхука.

Прежняя сетка: 1, 2 и 5 устройств на 1, 3 и 12 месяцев.
"""

RUB = {
    1: {1: 149, 3: 399, 12: 1399},
    2: {1: 249, 3: 649, 12: 2299},
    5: {1: 599, 3: 1599, 12: 5499},
}
STARS = {
    1: {1: 80, 3: 215, 12: 755},
    2: {1: 135, 3: 350, 12: 1240},
    5: {1: 325, 3: 865, 12: 2970},
}
PERIOD_DAYS = {1: 30, 3: 90, 12: 365}

DEVICES = [1, 2, 5]
MONTHS = [1, 3, 12]


def price_rub(devices, months) -> int | None:
    try:
        devices = int(devices)
        months = int(months)
    except (TypeError, ValueError):
        return None
    return RUB.get(devices, {}).get(months)


def price_stars(devices, months) -> int | None:
    try:
        devices = int(devices)
        months = int(months)
    except (TypeError, ValueError):
        return None
    return STARS.get(devices, {}).get(months)


def period_days(months) -> int:
    try:
        months = int(months)
    except (TypeError, ValueError):
        return 0
    return PERIOD_DAYS.get(months, 0)


def month_label(months) -> str:
    n = int(months)
    if n == 12:
        return "1 год"
    if n % 10 == 1 and n % 100 != 11:
        word = "месяц"
    elif 2 <= n % 10 <= 4 and n % 100 not in (12, 13, 14):
        word = "месяца"
    else:
        word = "месяцев"
    return f"{n} {word}"


def device_label(devices) -> str:
    n = int(devices)
    if n % 10 == 1 and n % 100 != 11:
        word = "устройство"
    elif 2 <= n % 10 <= 4 and n % 100 not in (12, 13, 14):
        word = "устройства"
    else:
        word = "устройств"
    return f"{n} {word}"
