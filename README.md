# TuVPN

Коммерческий VPN-сервис: подписки, мульти-серверный VPN (3X-UI/Reality), платежи,
веб-панель администратора. Продаётся через Telegram.

Полный контекст проекта (серверы, таблицы БД, бизнес-логика, деплой) — см. `CLAUDE.md`.

## Стек
- Python 3.10, Flask 3 (`proxy.py`) — backend API
- aiogram 3.x — `bot.py` (продажи) + `support_bot.py` (поддержка)
- Supabase (Postgres) — `supabase-py`
- 3X-UI (Xray, Reality) на каждом VPN-узле
- ЮКасса + Telegram Stars — платежи
- Vanilla JS/HTML/CSS (`app.js`, `index.html`, `styles.css`) — веб-панель админа
- nginx — прод (см. `deploy/nginx/`)

## Запуск

```bash
pip install -r requirements.txt
cp .env.example .env   # заполнить реальными значениями
python proxy.py        # backend, слушает 127.0.0.1:5000
python bot.py           # sales-бот
python support_bot.py   # support-бот
```

Нет Docker/docker-compose — локальный запуск требует реального Supabase-проекта
(эмулятора/локального Postgres в репозитории нет). Веб-панель (`index.html`) —
статика, можно открыть прямо файлом или через любой статик-сервер; в проде её
раздаёт nginx с того же домена, что проксирует `/admin-api/*`.

## Тесты

```bash
pip install -r requirements-dev.txt
pytest
```

Покрыты пока только эндпоинты, затронутые аудитом бэкенда (RBAC, маскирование
секретов, валидация). Остальной код тестами не покрыт — проверка в проде идёт
через `journalctl` после деплоя (см. `CLAUDE.md`).

## Деплой

Прямой `scp` изменённого файла на сервер + `systemctl restart` нужного сервиса.
Подробный алгоритм по каждому файлу — в `CLAUDE.md`.
