"""
Общий фикстуры для тестов proxy.py. Supabase НЕ используется реально —
supabase.create_client патчится до импорта proxy, поэтому proxy.sb — это
MagicMock, которым каждый тест настраивает нужные .table(...).execute() ответы.

Переменные окружения для config.py — фиктивные, только чтобы _req() не падал
при импорте. Реальные секреты никогда не нужны тестам.
"""
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("BOT_TOKEN", "test_bot_token")
os.environ.setdefault("SUPPORT_BOT_TOKEN", "test_support_token")
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test_key")
os.environ.setdefault("YOOKASSA_SHOP_ID", "test_shop")
os.environ.setdefault("YOOKASSA_SECRET_KEY", "test_secret")


def db_result(data=None, count=None):
    """Имитирует объект ответа Supabase (у него поля .data и .count)."""
    return SimpleNamespace(data=data if data is not None else [], count=count)


@pytest.fixture(scope="session")
def proxy_module():
    with patch("supabase.create_client", return_value=MagicMock()):
        import proxy as proxy_module
    return proxy_module


@pytest.fixture
def proxy(proxy_module):
    """Сбрасывает sb перед каждым тестом, чтобы настройки одного теста
    не утекали в следующий (sb — модульный синглтон)."""
    proxy_module.sb = MagicMock()
    proxy_module._admin_session_cache.clear()
    proxy_module._admin_session_touch.clear()
    yield proxy_module


@pytest.fixture
def client(proxy):
    proxy.app.testing = True
    return proxy.app.test_client()


@pytest.fixture
def login_as(proxy, client, monkeypatch):
    """Возвращает функцию login_as(tg_id) -> headers (сейчас всегда {} — только
    для обратной совместимости с тестами, которые потом добавляют в этот dict
    свои заголовки, напр. headers["Origin"] = "..."). Сама авторизация делается
    через client.set_cookie(): Werkzeug test client в этой версии не парсит
    сырой заголовок "Cookie" из headers= в request.cookies (проверено отладкой
    при первом реальном прогоне этого набора тестов — раньше никогда не
    запускался, см. FINAL_REPORT.md), поэтому используем его официальный API.
    Тест-клиент прикинется вошедшим под этим tg_id, минуя реальную проверку
    сессии в БД (её тестирует get_session_by_token отдельно, не каждый
    RBAC-тест)."""
    def _login(tg_id: int):
        monkeypatch.setattr(proxy, "_get_session_cached", lambda token: {"id": 1, "tg_id": tg_id})
        client.set_cookie("admin_session", "fake-session-token")
        return {}
    return _login
