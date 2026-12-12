"""Тарифы TuVPN. Один источник для бота, вебхука и админки.

Опора: 2 устройства на 1 месяц = 359 ₽.
Это ниже конкурентов (390–399 ₽ за похожий объём) и выше прежних 249 ₽.
Чем длиннее срок, тем ниже цена месяца.
"""

MONTHLY_RUB = {
    1: 219,
    2: 359,
    3: 499,
    4: 639,
    5: 779,
    6: 909,
    7: 1029,
    8: 1139,
    9: 1239,
    10: 1329,
}

# Доля от помесячной оплаты. 6 месяцев заметно выгоднее, чем шесть раз по месяцу.
PERIOD_KEEP = {
    1: 1.00,
    2: 0.95,
    3: 0.90,
    4: 0.86,
    5: 0.83,
    6: 0.80,
}

DEVICES = list(range(1, 11))
MONTHS = list(range(1, 7))


def price_rub(devices, months) -> int | None:
    try:
        devices = int(devices)
        months = int(months)
    except (TypeError, ValueError):
        return None
    monthly = MONTHLY_RUB.get(devices)
    keep = PERIOD_KEEP.get(months)
    if monthly is None or keep is None:
        return None
    if months == 1:
        return monthly
    raw = monthly * months * keep
    rounded = int(round(raw / 10.0) * 10)
    if rounded % 10 == 0:
        rounded -= 1
    return rounded


def price_stars(devices, months) -> int | None:
    rub = price_rub(devices, months)
    if rub is None:
        return None
    return max(1, int(round(rub * 0.54)))


def period_days(months) -> int:
    try:
        months = int(months)
    except (TypeError, ValueError):
        return 0
    if months not in PERIOD_KEEP:
        return 0
    return months * 30


def month_label(months) -> str:
    n = int(months)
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
