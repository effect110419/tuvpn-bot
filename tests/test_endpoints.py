"""
Минимальные smoke-тесты на каждый эндпоинт, который правился в Этапе 2:
404 вместо фальшивого success, удалённые легаси-роуты, новые реализованные
эндпоинты (finance/sources, dashboard/pulse, logs, restart_xray), и защита
generic DB proxy (support_admins/admin_roles только для manage_roles,
запись в support_admins запрещена вообще).
"""
from tests.conftest import db_result


def _as_superadmin(proxy, login_as):
    return login_as(proxy.SUPERADMIN_ID)


# ───────────────────────── 404 вместо фальшивого success ─────────────────────────

def test_delete_user_device_404_when_missing(client, login_as, proxy):
    headers = _as_superadmin(proxy, login_as)
    proxy.sb.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = db_result([])
    r = client.delete("/admin-api/user_devices/1/999", headers=headers)
    assert r.status_code == 404


def test_watchlist_remove_404_when_missing(client, login_as, proxy):
    headers = _as_superadmin(proxy, login_as)
    proxy.sb.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value = db_result([])
    r = client.delete("/admin-api/watchlist/999", headers=headers)
    assert r.status_code == 404


def test_finance_expense_item_404_when_missing(client, login_as, proxy):
    headers = _as_superadmin(proxy, login_as)
    proxy.sb.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value = db_result([])
    r = client.delete("/admin-api/finance/expenses/999", headers=headers)
    assert r.status_code == 404


def test_finance_investment_item_404_when_missing(client, login_as, proxy):
    headers = _as_superadmin(proxy, login_as)
    proxy.sb.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value = db_result([])
    r = client.delete("/admin-api/finance/investments/999", headers=headers)
    assert r.status_code == 404


def test_admin_role_item_404_when_missing(client, login_as, proxy):
    headers = _as_superadmin(proxy, login_as)
    proxy.sb.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value = db_result([])
    r = client.delete("/admin-api/roles/999", headers=headers)
    assert r.status_code == 404


def test_admin_user_item_404_when_missing(client, login_as, proxy):
    headers = _as_superadmin(proxy, login_as)
    proxy.sb.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value = db_result([])
    r = client.delete("/admin-api/admin-users/999", headers=headers)
    assert r.status_code == 404


# ───────────────────────── легаси-эндпоинты удалены ─────────────────────────
# Ответ 405, не 404: в proxy.py есть catch-all OPTIONS-маршрут
# @app.route('/admin-api/<path:path>', methods=['OPTIONS']) для CORS preflight
# на любой /admin-api/* путь — он "матчит" путь, но не POST, поэтому Werkzeug
# корректно отвечает Method Not Allowed, а не Not Found. Эндпоинта для POST
# по-прежнему нет — это и проверяем.

def test_legacy_broadcast_endpoint_removed(client, login_as, proxy):
    headers = _as_superadmin(proxy, login_as)
    r = client.post("/admin-api/broadcast", headers=headers, json={"text": "x"})
    assert r.status_code == 405


def test_legacy_fix_user_endpoint_removed(client, login_as, proxy):
    headers = _as_superadmin(proxy, login_as)
    r = client.post("/admin-api/fix_user/123", headers=headers)
    assert r.status_code == 405


# ───────────────────────── новые/починенные эндпоинты ─────────────────────────

def test_finance_sources_post_requires_name_and_code(client, login_as, proxy):
    headers = _as_superadmin(proxy, login_as)
    r = client.post("/admin-api/finance/sources", headers=headers, json={"name": "Максим"})
    assert r.status_code == 400
    assert "name and code" in r.get_json()["error"]


def test_finance_sources_post_creates_source(client, login_as, proxy):
    headers = _as_superadmin(proxy, login_as)
    proxy.sb.table.return_value.insert.return_value.execute.return_value = db_result([{"id": 42}])
    r = client.post("/admin-api/finance/sources", headers=headers, json={"name": "Максим", "code": "maxim"})
    assert r.status_code == 200
    assert r.get_json()["id"] == 42


def test_dashboard_pulse_returns_pulse_shape(client, login_as, proxy):
    headers = _as_superadmin(proxy, login_as)
    proxy.sb.table.return_value.select.return_value.eq.return_value.order.return_value.execute.return_value = db_result([])
    proxy.sb.table.return_value.select.return_value.gte.return_value.execute.return_value = db_result([])
    proxy.sb.table.return_value.select.return_value.eq.return_value.gte.return_value.execute.return_value = db_result([])
    proxy.sb.table.return_value.select.return_value.eq.return_value.gte.return_value.lt.return_value.execute.return_value = db_result([])
    proxy.sb.table.return_value.select.return_value.eq.return_value.gte.return_value.lte.return_value.execute.return_value = db_result([], count=0)
    proxy.sb.table.return_value.select.return_value.gte.return_value.lte.return_value.execute.return_value = db_result([])
    r = client.get("/admin-api/dashboard/pulse", headers=headers)
    assert r.status_code == 200
    body = r.get_json()
    assert body["success"] is True
    assert "pulse" in body
    for key in ("servers", "live_users", "mrr", "conversion_pct", "churn_pct"):
        assert key in body["pulse"]


def test_logs_endpoint_level_filter(client, login_as, proxy):
    headers = _as_superadmin(proxy, login_as)
    rows = [
        {"created_at": "2026-01-01T00:00:00", "category": "reminder", "event": "a", "level": "info"},
        {"created_at": "2026-01-01T00:01:00", "category": "reminder", "event": "b", "level": "error"},
    ]
    proxy.sb.table.return_value.select.return_value.order.return_value.limit.return_value.execute.return_value = db_result(rows)
    r = client.get("/admin-api/logs?level=error", headers=headers)
    assert r.status_code == 200
    logs = r.get_json()["logs"]
    assert len(logs) == 1 and logs[0]["event"] == "b"


def test_restart_xray_404_when_server_missing(client, login_as, proxy, monkeypatch):
    headers = _as_superadmin(proxy, login_as)
    monkeypatch.setattr(proxy, "get_server_by_id", lambda sid: None)
    r = client.post("/admin-api/servers/1/restart_xray", headers=headers)
    assert r.status_code == 404


def test_restart_xray_calls_helper(client, login_as, proxy, monkeypatch):
    headers = _as_superadmin(proxy, login_as)
    monkeypatch.setattr(proxy, "get_server_by_id", lambda sid: {"id": sid, "code": "fi"})
    monkeypatch.setattr(proxy, "restart_xray_on_server", lambda server: (True, "ok"))
    r = client.post("/admin-api/servers/1/restart_xray", headers=headers)
    assert r.status_code == 200
    assert r.get_json()["success"] is True


# ───────────────────────── generic DB proxy ─────────────────────────

def test_db_proxy_write_to_support_admins_blocked(client, login_as, proxy):
    """support_admins теперь 'r'-only в whitelist — запись только через /admin-api/admin-users."""
    headers = _as_superadmin(proxy, login_as)
    r = client.patch("/admin-api/db/support_admins?user_id=eq.1", headers=headers, json={"role_id": 999})
    assert r.status_code == 403


def test_db_proxy_read_allowed_for_any_admin(client, login_as, proxy):
    headers = login_as(111)
    proxy.sb.table.return_value.select.return_value.limit.return_value.execute.return_value = db_result([{"id": 1}])
    r = client.get("/admin-api/db/payments", headers=headers)
    assert r.status_code == 200


def test_db_proxy_read_allowed_for_superadmin(client, login_as, proxy):
    headers = _as_superadmin(proxy, login_as)
    proxy.sb.table.return_value.select.return_value.limit.return_value.execute.return_value = db_result([{"id": 1}])
    r = client.get("/admin-api/db/payments", headers=headers)
    assert r.status_code == 200


# ───────────────────────── CORS whitelist ─────────────────────────

def test_cors_header_set_for_whitelisted_origin(client, login_as, proxy):
    headers = _as_superadmin(proxy, login_as)
    headers["Origin"] = "https://admin.tuvpn.ru"
    proxy.sb.table.return_value.select.return_value.order.return_value.execute.return_value = db_result([])
    r = client.get("/admin-api/servers", headers=headers)
    assert r.headers.get("Access-Control-Allow-Origin") == "https://admin.tuvpn.ru"


def test_cors_header_absent_for_unknown_origin(client, login_as, proxy):
    headers = _as_superadmin(proxy, login_as)
    headers["Origin"] = "https://evil.example.com"
    proxy.sb.table.return_value.select.return_value.order.return_value.execute.return_value = db_result([])
    r = client.get("/admin-api/servers", headers=headers)
    assert "Access-Control-Allow-Origin" not in r.headers


# ───────────────────────── my-permissions / sections (Этап 4) ─────────────────────────

# ───────────────────── серверная пагинация users/subs/payments ─────────────────────
# sb.table(name) в MagicMock обычно отдаёт один и тот же .table.return_value
# независимо от name — для этих эндпоинтов, которые реально ходят в РАЗНЫЕ
# таблицы за одно обращение (users_list при filter=active сначала читает
# subscriptions, потом users), это не годится. Подменяем .table side_effect'ом,
# который отдаёт отдельный MagicMock на каждое имя таблицы.
def _multi_table_sb():
    from collections import defaultdict
    from unittest.mock import MagicMock
    mocks = defaultdict(MagicMock)
    sb = MagicMock()
    sb.table = MagicMock(side_effect=lambda name: mocks[name])
    return sb, mocks


def test_users_list_basic_shape(client, login_as, proxy):
    headers = _as_superadmin(proxy, login_as)
    proxy.sb.table.return_value.select.return_value.order.return_value.range.return_value.execute.return_value = db_result(
        [{"user_id": 1, "username": "a"}], count=1
    )
    r = client.get("/admin-api/users_list?page=0&limit=50", headers=headers)
    assert r.status_code == 200
    body = r.get_json()
    assert body["success"] is True
    assert body["total"] == 1
    assert body["data"][0]["user_id"] == 1


def test_users_list_active_filter_narrows_by_subscriptions(client, login_as, proxy):
    """filter=active должен сначала прочитать subscriptions (кто реально активен),
    и ТОЛЬКО этих user_id запросить из users — проверяем, что оба запроса реально
    были к разным таблицам и что финальный .in_() получил правильные id."""
    headers = _as_superadmin(proxy, login_as)
    sb, mocks = _multi_table_sb()
    proxy.sb = sb
    mocks["subscriptions"].select.return_value.eq.return_value.gt.return_value.execute.return_value = db_result(
        [{"user_id": 5}, {"user_id": 7}]
    )
    users_q = mocks["users"].select.return_value
    users_q.in_.return_value.order.return_value.range.return_value.execute.return_value = db_result(
        [{"user_id": 5}, {"user_id": 7}], count=2
    )
    r = client.get("/admin-api/users_list?filter=active", headers=headers)
    assert r.status_code == 200
    body = r.get_json()
    assert body["total"] == 2
    users_q.in_.assert_called_once()
    called_ids = set(users_q.in_.call_args[0][1])
    assert called_ids == {5, 7}


def test_users_list_active_filter_empty_short_circuits(client, login_as, proxy):
    """Если активных подписок нет вообще — не ходим в users за пустым .in_(),
    сразу отдаём пустой список (иначе .in_('user_id', []) в PostgREST — не то,
    что ожидает вызывающий, и лишний запрос)."""
    headers = _as_superadmin(proxy, login_as)
    sb, mocks = _multi_table_sb()
    proxy.sb = sb
    mocks["subscriptions"].select.return_value.eq.return_value.gt.return_value.execute.return_value = db_result([])
    r = client.get("/admin-api/users_list?filter=active", headers=headers)
    assert r.status_code == 200
    body = r.get_json()
    assert body["data"] == [] and body["total"] == 0
    # select() строит объект запроса заранее (до ветки с фильтром) — это нормально,
    # важно что сам запрос физически не ушёл (execute() не вызывался)
    mocks["users"].select.return_value.execute.assert_not_called()


def test_subs_list_basic_shape(client, login_as, proxy):
    headers = _as_superadmin(proxy, login_as)
    proxy.sb.table.return_value.select.return_value.eq.return_value.gt.return_value.order.return_value.range.return_value.execute.return_value = db_result(
        [{"id": 1, "user_id": 5, "status": "active"}], count=1
    )
    r = client.get("/admin-api/subs_list?filter=active", headers=headers)
    assert r.status_code == 200
    body = r.get_json()
    assert body["total"] == 1


def test_payments_list_basic_shape(client, login_as, proxy):
    headers = _as_superadmin(proxy, login_as)
    proxy.sb.table.return_value.select.return_value.order.return_value.range.return_value.execute.return_value = db_result(
        [{"id": 1, "amount": 599}], count=1
    )
    r = client.get("/admin-api/payments_list", headers=headers)
    assert r.status_code == 200
    body = r.get_json()
    assert body["total"] == 1


def test_payments_list_allowed_for_any_admin(client, login_as, proxy):
    headers = login_as(111)
    proxy.sb.table.return_value.select.return_value.order.return_value.range.return_value.execute.return_value = db_result(
        [{"id": 1, "amount": 599}], count=1
    )
    r = client.get("/admin-api/payments_list", headers=headers)
    assert r.status_code == 200


def test_my_permissions_sections_not_empty(client, login_as, proxy):
    """Регрессия: sections раньше был {} всегда — экран редактора ролей (buildPermissionsUI
    в app.js) не показывал ни одного чекбокса. PERMISSION_SECTIONS должен покрывать
    все права из ALL_PERMISSIONS."""
    headers = _as_superadmin(proxy, login_as)
    r = client.get("/admin-api/my-permissions", headers=headers)
    assert r.status_code == 200
    body = r.get_json()
    assert body["sections"], "sections не должен быть пустым"
    covered = set()
    for sec in body["sections"].values():
        if sec.get("view_perm"):
            covered.add(sec["view_perm"])
        covered.update(sec.get("actions", {}).keys())
    assert covered == set(proxy.ALL_PERMISSIONS), f"не покрыты: {set(proxy.ALL_PERMISSIONS) - covered}"
