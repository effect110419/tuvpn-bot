"""
Юнит-тесты ядра RBAC (_compute_admin_permissions/has_permission) — без Flask,
напрямую на функциях. Самое важное здесь: суперадмин всегда получает ВСЕ
права (чтобы включение RBAC не сломало текущую работу Максима), а обычный
админ — ровно то, что лежит в его роли/added/removed в БД.
"""
from unittest.mock import MagicMock

from tests.conftest import db_result


def test_superadmin_has_all_permissions(proxy):
    perms = proxy._compute_admin_permissions(proxy.SUPERADMIN_ID)
    assert set(perms) == set(proxy.ALL_PERMISSIONS)


def test_superadmin_has_permission_always_true_without_db_lookup(proxy):
    # has_permission для суперадмина не должен даже стучаться в sb.table(...)
    assert proxy.has_permission(proxy.SUPERADMIN_ID, "manage_roles") is True
    proxy.sb.table.assert_not_called()


def test_none_tg_id_has_no_permission(proxy):
    assert proxy.has_permission(None, "view_users") is False


def test_non_superadmin_without_admin_record_has_no_permissions(proxy):
    proxy.sb.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = db_result([])
    perms = proxy._compute_admin_permissions(999)
    assert perms == []
    assert proxy.has_permission(999, "view_users") is False


def test_non_superadmin_gets_role_plus_added_minus_removed(proxy, monkeypatch):
    # support_admins: role_id=1, added=['view_finance'], removed=['view_tickets']
    # admin_roles(id=1).permissions = ['view_tickets', 'view_users']
    def fake_table(name):
        m = MagicMock()
        if name == "support_admins":
            m.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = db_result([
                {"role_id": 1, "added_permissions": ["view_finance"], "removed_permissions": ["view_tickets"]}
            ])
        elif name == "admin_roles":
            m.select.return_value.eq.return_value.limit.return_value.execute.return_value = db_result([
                {"permissions": ["view_tickets", "view_users"]}
            ])
        return m

    monkeypatch.setattr(proxy.sb, "table", fake_table)
    perms = set(proxy._compute_admin_permissions(555))
    # view_tickets есть в роли, но он в removed -> должен быть вычтен
    assert perms == {"view_users", "view_finance"}


def test_require_perm_blocks_without_permission(client, login_as):
    headers = login_as(111)  # обычный админ без прав
    r = client.get("/admin-api/servers", headers=headers)
    assert r.status_code == 403
    assert r.get_json()["required_permission"] == "view_servers"


def test_require_perm_allows_superadmin(client, login_as, proxy):
    headers = login_as(proxy.SUPERADMIN_ID)
    proxy.sb.table.return_value.select.return_value.order.return_value.execute.return_value = db_result([])
    r = client.get("/admin-api/servers", headers=headers)
    assert r.status_code == 200


def test_require_superadmin_blocks_even_with_full_custom_permissions(client, login_as, proxy, monkeypatch):
    """Ключевая проверка: require_superadmin игнорирует даже 'manage_roles' —
    роли/админы/install_server доступны ТОЛЬКО SUPERADMIN_ID, без исключений."""
    headers = login_as(222)
    monkeypatch.setattr(proxy, "has_permission", lambda tg_id, perm: True)  # admin "умеет всё"
    r = client.get("/admin-api/roles", headers=headers)
    assert r.status_code == 403
    assert r.get_json()["error"] == "superadmin only"


def test_no_session_cookie_returns_401(client):
    r = client.get("/admin-api/servers")
    assert r.status_code == 401
