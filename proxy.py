import sys
sys.path.insert(0, '/root')
sys.path.insert(0, '/root/tuvpn')
from server_installer import create_installation, start_installation_thread, REALITY_TARGET_CANDIDATES
from flask import Flask, request, jsonify, Response
import requests, json, uuid, base64, re
import asyncio, time, os
from functools import wraps
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
import html as _html
from config import PANEL_URL, PANEL_USER, PANEL_PASS, INBOUND_ID, SERVER_IP, SUB_BASE_URL
from supabase import create_client
from config import SUPABASE_URL, SUPABASE_KEY
import urllib3
import threading
urllib3.disable_warnings()

# === ШИФРОВАНИЕ ПАРОЛЕЙ ПАНЕЛЕЙ (П.6) ===
try:
    from cryptography.fernet import Fernet as _Fernet
    _PANEL_ENC_KEY = os.environ.get('PANEL_ENCRYPTION_KEY', '').strip()
    _fernet = _Fernet(_PANEL_ENC_KEY.encode()) if _PANEL_ENC_KEY else None
except Exception:
    _fernet = None

def decrypt_panel_password(raw: str) -> str:
    """Расшифровывает пароль панели если зашифрован (Fernet-формат)."""
    if _fernet and raw and raw.startswith('gAAAAA'):
        try:
            return _fernet.decrypt(raw.encode()).decode()
        except Exception:
            pass
    return raw

def encrypt_panel_password(raw: str) -> str:
    """Шифрует пароль панели для хранения в БД."""
    if _fernet and raw and not raw.startswith('gAAAAA'):
        return _fernet.encrypt(raw.encode()).decode()
    return raw


def _mask_server_secrets(server: dict) -> dict:
    """Убирает panel_password и api_token из ответа на фронт (ненужная утечка секретов
    при компрометации клиента/XSS — панель логинится ими сама, на бэкенде). Поле
    делаем пустой строкой, а не "***": форма редактирования сервера так же присылает
    panel_password обратно при сохранении — если бы мы вернули маску, она бы случайно
    сохранилась В БД КАК НОВЫЙ ПАРОЛЬ. Пустая строка + флаг *_set — сигнал фронту
    "значение не изменилось, если оставить поле пустым" (см. server_edit ниже)."""
    s = dict(server)
    if s.get("panel_password"):
        s["panel_password"] = ""
        s["panel_password_set"] = True
    if s.get("api_token"):
        s["api_token"] = ""
        s["api_token_set"] = True
    return s


def _strip_install_secrets(row: dict) -> dict:
    """Статус установки и generic DB не отдают пароль панели и Reality private key."""
    s = dict(row)
    pp = s.get("panel_password") or ""
    if pp:
        s["panel_password_masked"] = pp[:3] + "***" + pp[-3:] if len(pp) > 6 else "***"
    for key in ("panel_password", "private_key", "ssh_password"):
        s.pop(key, None)
    return s

app = Flask(__name__)
# ─── CORS для админки ───
from flask import make_response

# Whitelist конкретных origin'ов панели вместо отражения любого Origin + credentials
# (старый вариант пускал credentials-запросы с ЛЮБОГО сайта — сейчас митигировано
# SameSite=Lax на cookie, но это "бомба замедленного действия" при любой будущей
# правке cookie-флагов). Второй origin — для локальной разработки фронта.
_ALLOWED_ADMIN_ORIGINS = {
    "https://admin.tuvpn.ru",
}
_extra_origins = os.environ.get("ADMIN_PANEL_EXTRA_ORIGINS", "").strip()
if _extra_origins:
    _ALLOWED_ADMIN_ORIGINS |= {o.strip() for o in _extra_origins.split(",") if o.strip()}


@app.after_request
def add_cors_headers(response):
    if request.path.startswith('/admin-api/'):
        origin = request.headers.get('Origin', '')
        if origin in _ALLOWED_ADMIN_ORIGINS:
            response.headers['Access-Control-Allow-Origin'] = origin
            response.headers['Access-Control-Allow-Credentials'] = 'true'
            response.headers['Vary'] = 'Origin'
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, Cookie'
        response.headers['Access-Control-Max-Age'] = '3600'
    return response

@app.route('/admin-api/<path:path>', methods=['OPTIONS'])
def handle_admin_options(path):
    return make_response('', 204)

# === RATE LIMITING (П.3) ===
_rl_store: dict = defaultdict(deque)
_rl_lock = threading.Lock()

# Асинхронные задачи синхронизации серверов: job_id → dict
_sync_jobs: dict = {}
_sync_jobs_lock = threading.Lock()

def _check_rate(ip: str, group: str, max_req: int, window: int) -> bool:
    """True — запрос разрешён. False — лимит превышен."""
    key = f"{ip}:{group}"
    now = time.monotonic()
    with _rl_lock:
        dq = _rl_store[key]
        while dq and dq[0] < now - window:
            dq.popleft()
        if len(dq) >= max_req:
            return False
        dq.append(now)
        return True

@app.before_request
def rate_limit():
    path = request.path
    ip = (request.headers.get('X-Real-IP') or
          request.headers.get('X-Forwarded-For', '').split(',')[0].strip() or
          request.remote_addr or 'unknown')
    # Auth: 10 запросов/минуту
    if path.startswith('/admin-api/auth/'):
        if not _check_rate(ip, 'auth', 10, 60):
            return jsonify({"error": "rate_limited", "retry_after": 60}), 429
    # Подписка: 60 запросов/минуту с одного IP
    elif path.startswith('/sub/'):
        if not _check_rate(ip, 'sub', 60, 60):
            return jsonify({"error": "rate_limited"}), 429
    # Webhook ЮКассы: 30/мин
    elif path == '/yookassa/webhook':
        if not _check_rate(ip, 'wh', 30, 60):
            return jsonify({"error": "rate_limited"}), 429
    # Admin API: 180 запросов/минуту
    elif path.startswith('/admin-api/'):
        if not _check_rate(ip, 'adm', 180, 60):
            return jsonify({"error": "rate_limited", "retry_after": 60}), 429
# ─────────────────────────
PUBLIC_KEY = "9q2JxVMnpr1nvhK407R0ymy5k-W_tyE_iEvSLJTXWg8"
SHORT_ID = "d1a247d5a8"
sb = create_client(SUPABASE_URL, SUPABASE_KEY)

# === РКН-блокировки 2026-11 === — доп. сервер за Cloudflare Tunnel, см. docs/vpn-servers-ip-block-runbook.md п.9.
# Включается вручную после проверки, что vpn.tuvpn.ru резолвится через Cloudflare.
CF_UNIVERSAL_ENABLED = False
CF_UNIVERSAL_SERVER = {
    "country_flag": "🌐",
    "country_name": "Обход блокировок",
    "server_ip": "vpn.tuvpn.ru",
    "server_port": 443,
    "sni": "vpn.tuvpn.ru",
    "public_key": None,
    "short_id": None,
    "flow": None,
    "fingerprint": "chrome",
}

# ====================== RBAC ======================
# Суперадмин задаётся в коде (не в БД) — исторически единственный владелец сервиса.
SUPERADMIN_ID = 784871620

# Канонический список прав. Это тот же набор, что раньше был зашит только в
# my_permissions() как "права суперадмина" — теперь это ЕДИНЫЙ источник правды,
# используемый и для отдачи прав на фронт, и для реальной проверки на бэкенде.
ALL_PERMISSIONS = [
    "view_users", "edit_users",
    "view_finance", "edit_finance",
    "view_tickets", "manage_tickets",
    "view_servers", "manage_servers",
    "send_broadcast", "view_analytics", "manage_roles",
]

# Группировка ALL_PERMISSIONS для UI редактора ролей (app.js: buildPermissionsUI).
# Раньше фронт ждал это в "sections" из /admin-api/my-permissions, а бэкенд всегда
# отдавал {} — экран назначения прав роли был пуст (ни одного чекбокса). Это тот
# же единственный источник правды ALL_PERMISSIONS, просто с заголовками для UI.
PERMISSION_SECTIONS = {
    "users":     {"title": "Пользователи", "view_perm": "view_users",
                  "actions": {"edit_users": "Редактировать пользователей"}},
    "finance":   {"title": "Финансы", "view_perm": "view_finance",
                  "actions": {"edit_finance": "Редактировать финансы"}},
    "tickets":   {"title": "Тикеты", "view_perm": "view_tickets",
                  "actions": {"manage_tickets": "Управлять тикетами"}},
    "servers":   {"title": "Серверы", "view_perm": "view_servers",
                  "actions": {"manage_servers": "Управлять серверами"}},
    "analytics": {"title": "Аналитика", "view_perm": "view_analytics", "actions": {}},
    "broadcast": {"title": "Рассылки", "actions": {"send_broadcast": "Отправить рассылку"}},
    "roles":     {"title": "Роли и доступы", "actions": {"manage_roles": "Просматривать роли и админов"}},
}


def _compute_admin_permissions(tg_id) -> list:
    """Права конкретного админа: суперадмин — всё; иначе роль ∪ added_permissions − removed_permissions.
    Вынесено отдельной функцией, чтобы my_permissions() (отдаёт права фронту) и
    has_permission() (проверяет права на бэкенде) не могли разойтись в логике."""
    if int(tg_id) == SUPERADMIN_ID:
        return list(ALL_PERMISSIONS)
    try:
        adm_r = sb.table("support_admins").select("*").eq("user_id", tg_id).eq("is_active", True).limit(1).execute()
        adm = adm_r.data[0] if adm_r.data else {}
        role_perms = []
        if adm.get("role_id"):
            role_r = sb.table("admin_roles").select("permissions").eq("id", adm["role_id"]).limit(1).execute()
            if role_r.data:
                role_perms = role_r.data[0].get("permissions") or []
        added = adm.get("added_permissions") or []
        removed = adm.get("removed_permissions") or []
        return list((set(role_perms) | set(added)) - set(removed))
    except Exception as e:
        app.logger.error(f"_compute_admin_permissions({tg_id}): {e}")
        return []


def has_permission(tg_id, perm: str) -> bool:
    """Ролей больше нет: любой вошедший админ может всё.
    Вход по-прежнему только у id из ADMIN_TG_IDS (сессия)."""
    return tg_id is not None


def require_perm(perm: str):
    """Декоратор на /admin-api/*: 403, если у вошедшего админа нет права perm.
    Суперадмин проходит всегда. request.admin_tg_id проставляется в _admin_auth_gate
    (before_request, см. ниже) — он гарантированно выполняется раньше любого view."""
    def _decorator(fn):
        @wraps(fn)
        def _wrapper(*args, **kwargs):
            if request.method == 'OPTIONS':
                return fn(*args, **kwargs)
            tg_id = getattr(request, 'admin_tg_id', None)
            if not has_permission(tg_id, perm):
                return jsonify({"success": False, "error": "forbidden", "required_permission": perm}), 403
            return fn(*args, **kwargs)
        return _wrapper
    return _decorator


def require_superadmin(fn):
    """Раньше пускал только SUPERADMIN_ID. Теперь — любой вошедший админ."""
    @wraps(fn)
    def _wrapper(*args, **kwargs):
        if request.method == 'OPTIONS':
            return fn(*args, **kwargs)
        tg_id = getattr(request, 'admin_tg_id', None)
        if not has_permission(tg_id, "admin"):
            return jsonify({"success": False, "error": "forbidden"}), 403
        return fn(*args, **kwargs)
    return _wrapper
# ==================== END RBAC ====================

_RU_ORDINALS = {
    1: "первый", 2: "второй", 3: "третий", 4: "четвёртый", 5: "пятый",
    6: "шестой", 7: "седьмой", 8: "восьмой", 9: "девятый", 10: "десятый",
}

def _ru_ordinal(n: int) -> str:
    """Порядковое числительное для N-го платежа ('первый', 'второй', ... '11-й')."""
    return _RU_ORDINALS.get(n, f"{n}-й")


def _err(e) -> str:
    """Читаемое сообщение из исключения для фронта. Postgrest/Supabase кидает
    APIError с телом-ошибкой в args[0] (dict) — без этого фронт получает
    сырой repr всего dict ({'message': ..., 'code': ..., 'hint': None, ...}),
    что нечитаемо. Достаём .message, если он есть."""
    msg = getattr(e, "message", None)
    if msg:
        return str(msg)
    args = getattr(e, "args", None)
    if args and isinstance(args[0], dict) and args[0].get("message"):
        return str(args[0]["message"])
    return str(e)

# ====================== MULTI-SERVER HELPERS ======================
def _sb_retry(fn, attempts=3, delay=0.4):
    """Ретрай для критичных Supabase-запросов (insert/update) — под конкурентной
    нагрузкой соединение иногда рвётся транзитно ('Server disconnected'), терять
    из-за этого уже готовую выдачу подписки нельзя."""
    last_exc = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as e:
            last_exc = e
            if i < attempts - 1:
                time.sleep(delay)
    raise last_exc


def get_active_servers():
    """Получить список активных серверов из Supabase (sort_order ASC).
    Ретрай на транзитный обрыв соединения — под конкурентной нагрузкой (наплыв
    регистраций) Supabase иногда рвёт keep-alive соединение, без ретрая это
    роняет issue_subscription целиком с 'no active servers in DB'."""
    for attempt in range(2):
        try:
            r = sb.table("servers").select("*").eq("is_active", True).order("sort_order").execute()
            return r.data or []
        except Exception as e:
            if attempt == 0:
                time.sleep(0.3)
                continue
            print(f"get_active_servers error: {e}")
            return []


# Тарифы. Единственный источник — tariffs.py, бот импортирует его же.
from tariffs import price_rub as _price_rub, period_days as _period_days


def _tariff_rub(devices, months):
    price = _price_rub(devices, months)
    return float(price) if price is not None else None


def _tariff_days(months) -> int:
    return _period_days(months)

_CLIENT_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _parse_utc_naive(raw):
    """ISO-дата в наивный UTC. Пустое и битое значение — None.
    Python 3.10 не читает долю секунды из 5 знаков и склейку без разделителя."""
    if not raw:
        return None
    s = str(raw).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    if len(s) > 10 and s[10].isdigit():
        s = s[:10] + "T" + s[10:]
    if "." in s:
        head, rest = s.split(".", 1)
        digits = []
        tail = ""
        for i, ch in enumerate(rest):
            if ch.isdigit():
                digits.append(ch)
            else:
                tail = rest[i:]
                break
        if digits:
            s = head + "." + ("".join(digits) + "000000")[:6] + tail
    try:
        dt = datetime.fromisoformat(s)
    except Exception:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _expire_unix(raw) -> int:
    """Секунды Unix из даты подписки. В базе дата считается UTC, даже без пояса."""
    exp = _parse_utc_naive(raw)
    if not exp:
        return 0
    return int(exp.replace(tzinfo=timezone.utc).timestamp())


def subscription_is_live(row, now=None) -> bool:
    """Подписка ещё даёт доступ: status=active и expires_at в будущем.
    Статус в БД отстаёт от часа, когда бот выключает истёкшие — для счётчиков
    и рассылок смотрим срок, а не только колонку status."""
    if not row or row.get("status") != "active":
        return False
    exp = _parse_utc_naive(row.get("expires_at"))
    if exp is None:
        return False
    return exp > (now or datetime.utcnow())


def server_client_flow(server) -> str:
    """Пустая строка — не ставить xtls-flow. gRPC-обход и WS его не переносят."""
    if not server:
        return "xtls-rprx-vision"
    if (server.get("flow") or "") == "grpc":
        return ""
    if not (server.get("public_key") or "").strip():
        return ""
    return "xtls-rprx-vision"


def _expected_charge_rub(metadata):
    """Сколько должны были заплатить за тариф с учётом процентного промокода из БД.
    Промокод на дни цену не меняет. Неизвестный промокод — полная цена."""
    try:
        devices = int(metadata.get("devices") or 0)
        months = int(metadata.get("months") or 0)
    except (TypeError, ValueError):
        return None
    base = _tariff_rub(devices, months)
    if base is None:
        return None
    promo_id = metadata.get("promo_id")
    if not promo_id:
        return base
    try:
        promo = sb.table("promocodes").select("type,value").eq("id", int(promo_id)).limit(1).execute()
    except Exception as e:
        app.logger.error(f"promo lookup for price check: {e}")
        return base
    if not promo.data:
        return base
    p = promo.data[0]
    if p.get("type") != "percent":
        return base
    try:
        value = float(p.get("value") or 0)
    except (TypeError, ValueError):
        return base
    if value < 0 or value > 100:
        return base
    discount = round(base * value / 100, 2)
    return max(1.0, round(base - discount, 2))


def xui_session(server=None):
    """Логинится в 3X-UI и сохраняет CSRF-токен в session.headers для всех POST.

    Стратегия:
    1. GET / — получаем cookie + CSRF-токен из <meta name="csrf-token">
    2. POST /login с CSRF в заголовке + cookies
    3. Если успех — CSRF остаётся в session.headers, и все следующие POST его используют

    Совместимо со старой версией: если CSRF нет в HTML, идём напрямую с JSON.
    """
    import re as _re
    if server is None:
        servers = get_active_servers()
        if servers:
            server = servers[0]
        else:
            server = {
                "panel_url": PANEL_URL,
                "panel_login": PANEL_USER,
                "panel_password": PANEL_PASS,
                "inbound_id": INBOUND_ID,
                "country_name": "Finland",
            }
    session = requests.Session()
    session.verify = False
    url = server["panel_url"].rstrip("/")
    creds = {"username": server["panel_login"], "password": decrypt_panel_password(server["panel_password"])}

    # Получаем CSRF-токен (если новая версия) + cookies
    csrf = None
    try:
        get_resp = session.get(f"{url}/", timeout=10, headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"
        })
        if get_resp.status_code == 200:
            m = _re.search(r'name="csrf-token"\s+content="([^"]+)"', get_resp.text)
            if m:
                csrf = m.group(1)
                app.logger.info(f"xui_session({server.get('country_name')}): got CSRF token")
    except Exception as e:
        app.logger.warning(f"xui_session: GET / failed: {e}")

    # Базовые заголовки для всех запросов сессии
    base_headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
        "Origin": url.split("/", 3)[0] + "//" + url.split("/", 3)[2],
        "Referer": f"{url}/",
    }
    if csrf:
        base_headers["X-CSRF-Token"] = csrf

    # Применяем базовые заголовки к сессии — они будут шириться на все POST
    session.headers.update(base_headers)

    # Логинимся
    try:
        if csrf:
            # Новая версия — form-data POST
            resp = session.post(f"{url}/login", data=creds, timeout=10)
        else:
            # Старая версия — JSON POST
            resp = session.post(f"{url}/login", json=creds, timeout=10)
        if resp.status_code == 200:
            try:
                body = resp.json()
                if body.get("success"):
                    _xui_refresh_csrf(session, url)
                    return session, server
            except Exception:
                pass
        # Fallback: если первый способ упал, пробуем альтернативный
        if csrf:
            resp = session.post(f"{url}/login", json=creds, timeout=10)
        else:
            resp = session.post(f"{url}/login", data=creds, timeout=10)
        if resp.status_code == 200:
            try:
                body = resp.json()
                if body.get("success"):
                    _xui_refresh_csrf(session, url)
                    return session, server
            except Exception:
                pass
        raise Exception(f"Login failed on {server.get('country_name', 'server')}: HTTP {resp.status_code}, body={resp.text[:200]}")
    except Exception as e:
        raise Exception(f"Login failed on {server.get('country_name', 'server')}: {e}")


def _xui_refresh_csrf(session, url):
    """Новая панель после логина меняет CSRF. Старый токен со страницы входа даёт 403."""
    import re as _re
    try:
        page = session.get(f"{url}/", timeout=10)
        m = _re.search(r'name="csrf-token"\s+content="([^"]+)"', page.text or "")
        if m:
            session.headers["X-CSRF-Token"] = m.group(1)
    except Exception:
        pass
    for cookie in session.cookies:
        if "csrf" in cookie.name.lower() and cookie.value:
            session.headers["X-CSRF-Token"] = cookie.value


# Кэш v2-сессий (cookie-логин) на сервер. Без кэша каждый addClient/updateClient
# заново логинится в панель — под наплывом регистраций (рекламная кампания) это
# десятки параллельных логинов в секунду на один и тот же 3X-UI, чего legacy-панели
# на 1 vCPU не выдерживают (падают в "Server disconnected"/пустой ответ).
_v2_session_cache = {}
_v2_session_locks = defaultdict(threading.Lock)
_V2_SESSION_TTL = 300  # сек

# Ограничитель параллельных запросов к одной v2-панели. Логин теперь кэшируется,
# но сам addClient/updateClient всё ещё бьёт по легаси-панели (1 vCPU) — под наплывом
# 40 параллельных выдач это всё ещё кладёт слабый узел. 5 одновременных запросов —
# эмпирически найденный на нагрузочном тесте баланс (не роняет панель, не душит очередь).
_v2_server_semaphores = defaultdict(lambda: threading.Semaphore(5))


def _get_v2_session(server, force_relogin=False):
    """Логин в 3X-UI v2 с кэшем сессии на _V2_SESSION_TTL секунд.
    force_relogin=True — сессия оказалась протухшей, но если её только что (<2с назад)
    обновил другой параллельный поток — переиспользуем, а не логинимся заново хором."""
    key = server["panel_url"]
    fresh_window = 2 if force_relogin else _V2_SESSION_TTL
    cached = _v2_session_cache.get(key)
    if cached and (time.time() - cached["ts"] < fresh_window):
        return cached["session"], server
    with _v2_session_locks[key]:
        cached = _v2_session_cache.get(key)
        if cached and (time.time() - cached["ts"] < fresh_window):
            return cached["session"], server
        session, server = xui_session(server)
        _v2_session_cache[key] = {"session": session, "ts": time.time()}
        return session, server


def _v3_session(server):
    """Bearer-сессия для 3X-UI 3.x. Возвращает (session, url, inbound_id)."""
    session = requests.Session()
    session.verify = False
    token = (server.get("api_token") or "").strip()
    if not token:
        return None, None, None
    session.headers.update({
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    })
    url = server["panel_url"].rstrip("/")
    iid = int(server.get("inbound_id") or 1)
    return session, url, iid


def xui_v3_list_uuids(server):
    """Возвращает set UUID клиентов на сервере v3. None если не удалось."""
    session, url, iid = _v3_session(server)
    if not session:
        return None
    try:
        r = session.get(f"{url}/panel/api/inbounds/get/{iid}", timeout=15)
        if r.status_code != 200:
            return None
        obj = r.json().get("obj", {})
        st = obj.get("settings")
        st = json.loads(st) if isinstance(st, str) else (st or {})
        return set(c.get("id") for c in st.get("clients", []) if c.get("id"))
    except Exception:
        return None


def xui_v3_add_client(server, client_uuid, uid, devices, expire_ms, skip_check=False):
    """3.x: POST /panel/api/clients/add. Идемпотентно: проверяет дубликат."""
    session, url, iid = _v3_session(server)
    if not session:
        return False, "no api_token"
    if not skip_check:
        existing = xui_v3_list_uuids(server)
        if existing is not None and client_uuid in existing:
            return True, "already exists"
    client_obj = {
        "id": client_uuid,
        "email": f"user_{uid}",
        "limitIp": devices,
        "totalGB": 0,
        "expiryTime": expire_ms,
        "enable": True,
    }
    flow = server_client_flow(server)
    if flow:
        client_obj["flow"] = flow
    payload = {
        "inboundIds": [iid],
        "client": client_obj,
    }
    try:
        r = session.post(f"{url}/panel/api/clients/add", json=payload, timeout=15)
        try:
            jr = r.json()
        except Exception:
            return False, f"non-json {r.status_code}: {r.text[:100]}"
        if jr.get("success"):
            return True, "ok"
        msg = (jr.get("msg") or "").lower()
        if "already" in msg or "exists" in msg or "duplicate" in msg:
            return True, "already exists (by msg)"
        # Email занят другим UUID — нужна миграция через update_client
        if "email" in msg and ("in use" in msg or "already" in msg):
            return False, f"email_conflict: {jr.get('msg','?')}"
        return False, jr.get("msg", f"http {r.status_code}")
    except Exception as e:
        return False, str(e)[:150]


def xui_v3_del_client(server, client_uuid):
    """3.x: удалить клиента — пробует несколько вариантов API."""
    session, url, iid = _v3_session(server)
    if not session:
        return False, "no api_token"
    payload = {"inboundIds": [iid]}
    for method, path in [
        ("DELETE", f"/panel/api/clients/{client_uuid}"),
        ("POST", f"/panel/api/clients/delete/{client_uuid}"),
        ("POST", f"/panel/api/inbounds/{iid}/delClient/{client_uuid}"),
    ]:
        try:
            r = session.request(method, f"{url}{path}", json=payload, timeout=15)
            try:
                jr = r.json()
                if jr.get("success"):
                    return True, "ok"
            except Exception:
                pass
        except Exception:
            continue
    return False, "no working del endpoint"


def xui_v3_read_inbound(server):
    """Читает полный объект inbound. Возвращает (session, url, iid, obj) или (None,None,None,None)."""
    session, url, iid = _v3_session(server)
    if not session:
        return None, None, None, None
    try:
        r = session.get(f"{url}/panel/api/inbounds/get/{iid}", timeout=15)
        if r.status_code != 200:
            return None, None, None, None
        obj = r.json().get("obj") or {}
        return session, url, iid, obj
    except Exception:
        return None, None, None, None


def xui_v3_write_inbound(session, url, iid, obj):
    """Записывает обновлённый inbound. Возвращает (ok, msg)."""
    try:
        r = session.post(f"{url}/panel/api/inbounds/update/{iid}", json=obj, timeout=20)
        try:
            jr = r.json()
            if jr.get("success"):
                return True, "ok"
            return False, jr.get("msg", f"http {r.status_code}")
        except Exception:
            return False, f"non-json {r.status_code}"
    except Exception as e:
        return False, str(e)[:150]


def _reality_apply_to_stream_settings(stream_settings_obj, sni):
    """Патчит realitySettings внутри streamSettings: serverNames + донор (target).
    Донор пишем только в 'target'; legacy-поле 'dest' удаляем, если есть (на fi
    оно исторически указывало на другой домен, чем target/serverNames — чистый
    рассинхрон, тащить его дальше незачем).
    Важно: реальные клиенты всегда шлют ПРАВИЛЬНЫЙ SNI (он зашит в их конфиге),
    поэтому SNI-mismatch поведение Reality (проксировать на донора или рвать
    хендшейк) на них не сказывается — это влияет только на проверки/пробы с
    произвольным SNI (см. monitor_daemon.check_tls_handshake, который раньше
    ошибочно слал в SNI голый IP)."""
    if stream_settings_obj.get("security") != "reality":
        return False, "security != reality"
    rs = stream_settings_obj.get("realitySettings")
    if not isinstance(rs, dict):
        return False, "realitySettings не найдены в inbound"
    rs["serverNames"] = [sni]
    rs["target"] = f"{sni}:443"
    rs.pop("dest", None)
    return True, "ok"


def apply_reality_sni(server):
    """Записывает SNI из БД (server['sni']) в realitySettings инбаунда на сервере + рестарт xray.
    Возвращает (ok, message, restarted, restart_msg)."""
    sni = (server.get("sni") or "").strip()
    if not sni:
        return False, "SNI не задан в базе", False, None

    if server.get("api_token"):
        session, url, iid, obj = xui_v3_read_inbound(server)
        if not session or obj is None:
            return False, "не удалось подключиться к панели (v3)", False, None
        ss = obj.get("streamSettings")
        ss = json.loads(ss) if isinstance(ss, str) else (ss or {})
        changed, msg = _reality_apply_to_stream_settings(ss, sni)
        if not changed:
            return False, f"realitySettings: {msg}", False, None
        obj["streamSettings"] = json.dumps(ss)
        ok, wmsg = xui_v3_write_inbound(session, url, iid, obj)
        if not ok:
            return False, f"запись не удалась: {wmsg}", False, None
        try:
            r = session.post(f"{url}/panel/api/server/restartXrayService", timeout=20)
            rj = r.json()
            return True, f"SNI обновлён на {sni}", bool(rj.get("success")), rj.get("msg")
        except Exception as e:
            return True, f"SNI обновлён на {sni}, но рестарт не подтверждён", False, str(e)[:200]

    # v2: cookie-сессия
    session, srv = xui_session(server)
    url_s = srv["panel_url"].rstrip("/")
    iid_s = int(srv["inbound_id"])
    r = session.get(f"{url_s}/xui/API/inbounds/list", timeout=15)
    data = r.json()
    full_inbound = None
    for ib in data.get("obj", []):
        if int(ib.get("id", 0)) == iid_s:
            full_inbound = ib
            break
    if not full_inbound:
        return False, "инбаунд не найден на сервере", False, None
    ss = full_inbound.get("streamSettings", "{}")
    ss = json.loads(ss) if isinstance(ss, str) else (ss or {})
    changed, msg = _reality_apply_to_stream_settings(ss, sni)
    if not changed:
        return False, f"realitySettings: {msg}", False, None
    full_inbound["streamSettings"] = json.dumps(ss)
    r2 = session.post(f"{url_s}/panel/api/inbounds/update/{iid_s}", json=full_inbound, timeout=20)
    result2 = r2.json()
    if not result2.get("success"):
        return False, f"запись не удалась: {result2.get('msg', '?')}", False, None
    try:
        r3 = session.post(f"{url_s}/panel/api/server/restartXrayService", timeout=20)
        r3j = r3.json()
        return True, f"SNI обновлён на {sni}", bool(r3j.get("success")), r3j.get("msg")
    except Exception as e:
        return True, f"SNI обновлён на {sni}, но рестарт не подтверждён", False, str(e)[:200]


BYPASS_SNI = "www.microsoft.com"


def _bypass_label(name: str, enabled: bool) -> str:
    base = (name or "").replace(" · Обход", "").strip()
    return f"{base} · Обход" if enabled else base


def rewrite_inbound_for_profile(stream: dict, settings: dict, server: dict, profile: str):
    """Обычный режим — TCP+Vision. Обход — gRPC+Reality без Vision, как у рабочих конфигов."""
    if profile not in ("normal", "bypass"):
        raise ValueError("profile: normal или bypass")
    if stream.get("security") != "reality" and "realitySettings" not in stream:
        raise ValueError("на сервере не Reality, переключить нельзя")
    clients = settings.get("clients") or []
    stream.pop("xhttpSettings", None)
    if profile == "bypass":
        from subscription_generator import (
            grpc_service_name, BYPASS_FRONT_HOST, BYPASS_REALITY_TARGET,
        )
        stream["network"] = "grpc"
        stream["security"] = "reality"
        stream.pop("tcpSettings", None)
        stream["grpcSettings"] = {
            "serviceName": grpc_service_name(server),
            "authority": "",
            "multiMode": False,
        }
        reality = stream.setdefault("realitySettings", {})
        reality["serverNames"] = [BYPASS_FRONT_HOST]
        reality["target"] = BYPASS_REALITY_TARGET
        for client in clients:
            client.pop("flow", None)
    else:
        stream["network"] = "tcp"
        stream["security"] = "reality"
        stream.pop("grpcSettings", None)
        stream["tcpSettings"] = {"acceptProxyProtocol": False, "header": {"type": "none"}}
        name = server.get("sni") or "www.microsoft.com"
        reality = stream.setdefault("realitySettings", {})
        reality["serverNames"] = [name]
        reality["target"] = f"{name}:443"
        for client in clients:
            client["flow"] = "xtls-rprx-vision"
    settings["clients"] = clients
    return stream, settings


def _load_inbound(server):
    """Читает inbound. Возвращает (session, url, iid, obj) либо ошибку строкой."""
    if (server.get("api_token") or "").strip():
        session, url, iid, obj = xui_v3_read_inbound(server)
        if not session or obj is None:
            return None, "не удалось прочитать панель"
        return (session, url, iid, obj), None
    session, srv = xui_session(server)
    url = srv["panel_url"].rstrip("/")
    iid = int(srv["inbound_id"])
    r = session.get(f"{url}/panel/api/inbounds/get/{iid}", timeout=15)
    obj = None
    if r.status_code == 200:
        try:
            body = r.json()
        except Exception:
            body = {}
        if isinstance(body, dict) and isinstance(body.get("obj"), dict) and body["obj"].get("streamSettings") is not None:
            obj = body["obj"]
    if obj is None:
        r = session.get(f"{url}/panel/api/inbounds/list", timeout=15)
        if r.status_code != 200:
            r = session.get(f"{url}/xui/API/inbounds/list", timeout=15)
        data = r.json()
        for ib in data.get("obj") or []:
            if int(ib.get("id", 0)) == iid:
                obj = ib
                break
    if obj is None:
        return None, "инбаунд не найден"
    return (session, url, iid, obj), None


def _save_inbound(server, session, url, iid, obj):
    if (server.get("api_token") or "").strip():
        return xui_v3_write_inbound(session, url, iid, obj)
    r = session.post(f"{url}/panel/api/inbounds/update/{iid}", json=obj, timeout=25)
    try:
        jr = r.json()
    except Exception:
        return False, f"non-json {r.status_code}"
    if jr.get("success"):
        return True, "ok"
    return False, jr.get("msg") or f"http {r.status_code}"


def _render_bypass_snippet(servers) -> str:
    from subscription_generator import bypass_path
    from urllib.parse import urlparse
    lines = ["# Сгенерировано переключением профиля. Не править руками.\n"]
    for server in servers:
        host = urlparse(server.get("panel_url") or "").hostname
        path = bypass_path(server)
        if not host or not path.startswith("/b/"):
            continue
        lines.append(
            f"location {path} {{\n"
            f"    client_max_body_size 0;\n"
            f"    client_body_timeout 1h;\n"
            f"    proxy_pass http://{host}:443;\n"
            f"    proxy_http_version 1.1;\n"
            f"    proxy_set_header Host $host;\n"
            f"    proxy_buffering off;\n"
            f"    proxy_request_buffering off;\n"
            f"    proxy_read_timeout 1h;\n"
            f"    proxy_send_timeout 1h;\n"
            f"}}\n"
        )
    return "".join(lines)


def sync_bypass_front(servers) -> tuple:
    """Прозрачно пересылает 443 входного адреса на выходной сервер обхода."""
    import subprocess
    from urllib.parse import urlparse
    from subscription_generator import (
        BYPASS_FRONT_IP, BYPASS_SSH_PORT, BYPASS_SSH_USER, BYPASS_SSH_KEY,
    )
    dest = ""
    for server in servers:
        dest = urlparse(server.get("panel_url") or "").hostname or server.get("server_ip") or ""
    if not dest:
        remote = (
            "sudo iptables -t nat -F BYPASS 2>/dev/null || true; echo CLEARED"
        )
    else:
        remote = (
            "sudo sysctl -w net.ipv4.ip_forward=1 >/dev/null; "
            "sudo iptables -t nat -N BYPASS 2>/dev/null || sudo iptables -t nat -F BYPASS; "
            "sudo iptables -t nat -C PREROUTING -j BYPASS 2>/dev/null || sudo iptables -t nat -A PREROUTING -j BYPASS; "
            f"sudo iptables -t nat -A BYPASS -p tcp --dport 443 -j DNAT --to-destination {dest}:443; "
            f"sudo iptables -t nat -C POSTROUTING -p tcp -d {dest} --dport 443 -j MASQUERADE 2>/dev/null || "
            f"sudo iptables -t nat -A POSTROUTING -p tcp -d {dest} --dport 443 -j MASQUERADE; "
            f"sudo iptables -C FORWARD -p tcp -d {dest} --dport 443 -j ACCEPT 2>/dev/null || "
            f"sudo iptables -A FORWARD -p tcp -d {dest} --dport 443 -j ACCEPT; "
            "sudo iptables -C FORWARD -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT 2>/dev/null || "
            "sudo iptables -A FORWARD -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT; "
            "echo FORWARDED"
        )
    proc = subprocess.run(
        [
            "ssh", "-i", BYPASS_SSH_KEY, "-p", str(BYPASS_SSH_PORT),
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=12",
            "-o", "StrictHostKeyChecking=accept-new",
            f"{BYPASS_SSH_USER}@{BYPASS_FRONT_IP}", remote,
        ],
        capture_output=True, text=True, timeout=30,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "ssh")[-400:]
        return False, err
    return True, "front ok"


def _bypass_front_targets(server, profile: str):
    rows = sb.table("servers").select("id,panel_url,short_id,flow").eq("is_active", True).execute().data or []
    targets = []
    for row in rows:
        if row.get("id") == server.get("id"):
            continue
        if row.get("flow") == "grpc":
            targets.append(row)
    if profile == "bypass":
        targets.append(server)
    return targets


def apply_server_profile(server, profile: str):
    """Переключает живой сервер между обычным Reality и обходом глушилок.
    В обходе телефон подключается к яндексовскому IP, а выход остаётся этим сервером."""
    loaded, err = _load_inbound(server)
    if err:
        return False, err
    session, url, iid, obj = loaded
    ss = obj.get("streamSettings", "{}")
    st = obj.get("settings", "{}")
    ss = json.loads(ss) if isinstance(ss, str) else (ss or {})
    st = json.loads(st) if isinstance(st, str) else (st or {})
    try:
        ss, st = rewrite_inbound_for_profile(ss, st, server, profile)
    except ValueError as e:
        return False, str(e)
    obj["streamSettings"] = json.dumps(ss)
    obj["settings"] = json.dumps(st)
    ok, msg = _save_inbound(server, session, url, iid, obj)
    if not ok:
        return False, f"панель не записала изменения: {msg}"
    for client in st.get("clients") or []:
        email = client.get("email")
        if not email:
            continue
        try:
            session.post(
                f"{url}/panel/api/clients/update/{email}",
                json={"flow": "" if profile == "bypass" else "xtls-rprx-vision", "enable": True},
                timeout=15,
            )
        except Exception:
            pass
    try:
        session.post(f"{url}/panel/api/server/restartXrayService", timeout=20)
    except Exception as e:
        app.logger.error(f"restart after profile switch: {e}")
    front_ok, front_msg = sync_bypass_front(_bypass_front_targets(server, profile))
    if not front_ok:
        back = "normal" if profile == "bypass" else "bypass"
        try:
            ss, st = rewrite_inbound_for_profile(ss, st, server, back)
            obj["streamSettings"] = json.dumps(ss)
            obj["settings"] = json.dumps(st)
            _save_inbound(server, session, url, iid, obj)
            session.post(f"{url}/panel/api/server/restartXrayService", timeout=20)
        except Exception as e:
            app.logger.error(f"rollback after front failure: {e}")
        return False, f"релей не принял обход: {front_msg}"
    bypass = profile == "bypass"
    fields = {
        "flow": "grpc" if bypass else "xtls-rprx-vision",
        "country_name": _bypass_label(server.get("country_name") or "", bypass),
    }
    sb.table("servers").update(fields).eq("id", server["id"]).execute()
    title = "обход глушилок" if bypass else "обычный"
    return True, f"Сервер переключён: {title}. В Happ он сменится после обновления подписки."


def restart_xray_on_server(server) -> tuple:
    """Рестарт xray на сервере без изменения настроек (для кнопки «Рестарт» отдельно
    от «Применить SNI»). Возвращает (ok, message)."""
    try:
        if server.get("api_token"):
            session, url, _iid, obj = xui_v3_read_inbound(server)
            if not session or obj is None:
                return False, "не удалось подключиться к панели (v3)"
        else:
            session, srv = xui_session(server)
            url = srv["panel_url"].rstrip("/")
        r = session.post(f"{url}/panel/api/server/restartXrayService", timeout=20)
        rj = r.json()
        if rj.get("success"):
            return True, rj.get("msg") or "xray перезапущен"
        return False, rj.get("msg") or "панель вернула success=false"
    except Exception as e:
        return False, str(e)[:200]


@app.route('/admin-api/servers/<int:server_id>/restart_xray', methods=['POST', 'OPTIONS'])
@require_perm("manage_servers")
def admin_restart_xray(server_id):
    """Перезапустить xray на сервере (без изменения SNI/Reality-настроек)."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    server = get_server_by_id(server_id)
    if not server:
        return jsonify({"success": False, "error": "server not found"}), 404
    ok, message = restart_xray_on_server(server)
    return jsonify({"success": ok, "message": message})


@app.route('/admin-api/servers/<int:server_id>/profile', methods=['POST', 'OPTIONS'])
@require_perm("manage_servers")
def admin_set_server_profile(server_id):
    """Обычный Reality или обход глушилок на уже работающем сервере."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    server = get_server_by_id(server_id)
    if not server:
        return jsonify({"success": False, "error": "server not found"}), 404
    profile = ((request.json or {}).get("profile") or "").strip()
    if profile not in ("normal", "bypass"):
        return jsonify({"success": False, "error": "profile: normal или bypass"}), 400
    ok, message = apply_server_profile(server, profile)
    status = 200 if ok else 500
    return jsonify({"success": ok, "message": message, "error": None if ok else message}), status


def _v3_patch_client(c, client_uuid, devices, expire_ms, server=None):
    """Обновляет поля клиента в inbound-объекте.
    flow выставляем только для Reality-серверов (есть public_key) — на WS/XHTTP
    за Cloudflare (public_key пуст) XTLS-flow несовместим с транспортом."""
    c["id"] = client_uuid
    c["limitIp"] = devices
    c["expiryTime"] = expire_ms
    c["enable"] = True
    flow = server_client_flow(server) if server is not None else "xtls-rprx-vision"
    if flow:
        c["flow"] = flow
    else:
        c.pop("flow", None)


def xui_v3_update_client(server, client_uuid, uid, devices, expire_ms):
    """3.x: read-modify-write на inbound. Не использует delete.
    Fallback: если UUID не найден — ищет по email user_<uid> (миграция старого UUID)."""
    session, url, iid, obj = xui_v3_read_inbound(server)
    if obj is None:
        return xui_v3_add_client(server, client_uuid, uid, devices, expire_ms)

    settings_raw = obj.get("settings", "{}")
    try:
        settings = json.loads(settings_raw) if isinstance(settings_raw, str) else (settings_raw or {})
    except Exception:
        settings = {}
    clients = settings.get("clients", [])

    found = False
    # Сначала ищем по UUID (точное совпадение)
    for c in clients:
        if c.get("id") == client_uuid:
            _v3_patch_client(c, client_uuid, devices, expire_ms, server=server)
            found = True
            break

    if not found:
        # Ищем по email: user_<uid> — старый UUID с совпадающим email (миграция)
        expected_email = f"user_{uid}"
        for c in clients:
            if c.get("email") == expected_email:
                old_uuid = c.get("id", "?")[:8]
                _v3_patch_client(c, client_uuid, devices, expire_ms, server=server)
                print(f"[{server.get('country_name','?')}] v3 email-migrate {expected_email}: {old_uuid}→{client_uuid[:8]}")
                found = True
                break

    if not found:
        return xui_v3_add_client(server, client_uuid, uid, devices, expire_ms, skip_check=True)

    settings["clients"] = clients
    obj["settings"] = json.dumps(settings)
    return xui_v3_write_inbound(session, url, iid, obj)


def xui_v3_bulk_sync(server, subs_list):
    """
    Массовая синхронизация v3: читает inbound ОДИН раз, обновляет всех,
    пишет обратно ОДИН раз, потом добавляет отсутствующих.
    subs_list: list of {"uuid": str, "uid": int, "devices": int, "expire_ms": int}
    Возвращает {"ok": int, "failed": int, "failures": list}
    """
    session, url, iid, obj = xui_v3_read_inbound(server)
    if obj is None:
        # Fallback: поштучно через add
        ok = 0
        failed = 0
        failures = []
        for item in subs_list:
            res_ok, msg = xui_v3_add_client(server, item["uuid"], item["uid"], item["devices"], item["expire_ms"])
            if res_ok:
                ok += 1
            else:
                failed += 1
                failures.append({"user_id": item["uid"], "uuid": item["uuid"][:8], "error": msg})
        return {"ok": ok, "failed": failed, "failures": failures}

    settings_raw = obj.get("settings", "{}")
    try:
        settings = json.loads(settings_raw) if isinstance(settings_raw, str) else (settings_raw or {})
    except Exception:
        settings = {}
    clients = settings.get("clients", [])
    existing_by_uuid = {c.get("id"): c for c in clients if c.get("id")}
    # Email-индекс для миграции старых UUID (v3 требует unique email)
    existing_by_email = {c.get("email"): c for c in clients if c.get("email")}

    updated_uuids = set()
    missing_items = []
    # Миграции UUID: {new_uuid: old_uuid} для отката при UNIQUE constraint
    migrations = {}

    for item in subs_list:
        cuuid = item["uuid"]
        expected_email = f"user_{item['uid']}"

        if cuuid in existing_by_uuid:
            _v3_patch_client(existing_by_uuid[cuuid], cuuid, item["devices"], item["expire_ms"], server=server)
            updated_uuids.add(cuuid)
        elif expected_email in existing_by_email:
            # UUID нет, email совпадает — мигрируем старый UUID на актуальный
            old_c = existing_by_email[expected_email]
            old_uuid_full = old_c.get("id") or ""
            _v3_patch_client(old_c, cuuid, item["devices"], item["expire_ms"], server=server)
            existing_by_uuid.pop(old_uuid_full, None)
            existing_by_uuid[cuuid] = old_c
            existing_by_email[expected_email] = old_c
            updated_uuids.add(cuuid)
            migrations[cuuid] = {"old_uuid": old_uuid_full, **item}
            print(f"[{server.get('country_name','?')}] v3 bulk email-migrate {expected_email}: {old_uuid_full[:8]}→{cuuid[:8]}")
        else:
            missing_items.append(item)

    ok = 0
    failed = 0
    failures = []

    if updated_uuids:
        settings["clients"] = list(existing_by_uuid.values())
        obj["settings"] = json.dumps(settings)
        write_ok, write_msg = xui_v3_write_inbound(session, url, iid, obj)

        if not write_ok and "unique" in write_msg.lower() and migrations:
            # UNIQUE constraint — ghost UUID от предыдущей частичной записи мешает миграции.
            # Откатываем изменения UUID, пишем без миграций (чтобы остальные обновились).
            print(f"[{server.get('country_name','?')}] UNIQUE constraint — откат миграций UUID, retry без них")
            for new_uuid, mig in migrations.items():
                old_uuid_full = mig["old_uuid"]
                if new_uuid in existing_by_uuid:
                    c = existing_by_uuid.pop(new_uuid)
                    c["id"] = old_uuid_full
                    existing_by_uuid[old_uuid_full] = c
            settings["clients"] = list(existing_by_uuid.values())
            obj["settings"] = json.dumps(settings)
            write_ok2, write_msg2 = xui_v3_write_inbound(session, url, iid, obj)
            if write_ok2:
                ok += len(updated_uuids) - len(migrations)
            else:
                failed += len(updated_uuids)
                failures.append({"error": f"inbound update failed (after revert): {write_msg2}", "count": len(updated_uuids)})
            # Мигрированные — пробуем починить: удалить ghost → update снова
            for new_uuid, mig in migrations.items():
                # Пробуем удалить ghost UUID (может быть в DB без settings)
                xui_v3_del_client(server, new_uuid)
                # Retry update — теперь без ghost constraint должно работать
                res_ok_m, msg_m = xui_v3_update_client(server, new_uuid, mig["uid"], mig["devices"], mig["expire_ms"])
                if res_ok_m:
                    ok += 1
                    print(f"[{server.get('country_name','?')}] ghost-fix OK: {new_uuid[:8]}")
                else:
                    failed += 1
                    failures.append({"user_id": mig["uid"], "uuid": new_uuid[:8], "error": f"ghost-fix: {msg_m}"})
        elif write_ok:
            ok += len(updated_uuids)
        else:
            failed += len(updated_uuids)
            failures.append({"error": f"inbound update failed: {write_msg}", "count": len(updated_uuids)})

    for item in missing_items:
        res_ok, msg = xui_v3_add_client(server, item["uuid"], item["uid"], item["devices"], item["expire_ms"], skip_check=True)
        if res_ok:
            ok += 1
        else:
            failed += 1
            failures.append({"user_id": item["uid"], "uuid": item["uuid"][:8], "error": msg})

    return {"ok": ok, "failed": failed, "failures": failures}


def xui_add_client_on_server(server, client_uuid, uid, devices, expire_ms):
    """Создаёт клиента на одном сервере. True если успешно.
    Если UUID уже есть на панели, вторую запись не создаёт."""
    # v3 (Bearer-токен)
    if (server.get("api_token") or "").strip():
        ok, msg = xui_v3_add_client(server, client_uuid, uid, devices, expire_ms)
        if ok:
            print(f"[{server.get('country_name')}] addClient v3 {client_uuid[:8]} OK")
        else:
            print(f"[{server.get('country_name')}] addClient v3 {client_uuid[:8]} FAIL: {msg}")
        return ok
    # v2 (cookie-сессия). Ретрай на транзитные сбои (обрыв соединения, пустой ответ
    # под конкурентной нагрузкой) — legacy-панели (1 vCPU) не держат наплыв параллельных
    # логинов, без ретрая часть регистраций в пиковый час теряет этот сервер.
    for attempt in range(2):
        try:
            session, server = _get_v2_session(server, force_relogin=(attempt > 0))
            already, read_err = _fetch_panel_clients(server, session)
            if not read_err and any(c.get("id") == client_uuid for c in (already or [])):
                print(f"[{server.get('country_name')}] addClient {client_uuid[:8]} уже есть, вторую копию не создаю")
                return True
            ts = int(datetime.utcnow().timestamp())
            client_obj = {
                "id": client_uuid,
                "email": f"user_{uid}_{ts}",
                "limitIp": devices,
                "totalGB": 0,
                "expiryTime": expire_ms,
                "enable": True,
            }
            flow = server_client_flow(server)
            if flow:
                client_obj["flow"] = flow
            payload = {
                "id": int(server["inbound_id"]),
                "settings": json.dumps({"clients": [client_obj]}),
            }
            url = server["panel_url"].rstrip("/")
            with _v2_server_semaphores[url]:
                r = session.post(f"{url}/panel/api/inbounds/addClient", json=payload, timeout=15)
            if r.status_code == 404:
                with _v2_server_semaphores[url]:
                    r = session.post(
                        f"{url}/panel/api/clients/add",
                        json={"inboundIds": [int(server["inbound_id"])], "client": client_obj},
                        timeout=15,
                    )
            try:
                result = r.json()
            except Exception:
                print(f"[{server.get('country_name')}] addClient non-json {r.status_code}")
                return False
            if result.get("success"):
                print(f"[{server.get('country_name')}] addClient {client_uuid[:8]} OK")
                return True
            print(f"[{server.get('country_name')}] addClient failed: {result}")
            return False
        except Exception as e:
            if attempt == 0:
                time.sleep(0.4)
                continue
            print(f"[{server.get('country_name', '?')}] add_client error: {e}")
    return False


def xui_update_client_on_server(server, client_uuid, uid, devices, expire_ms):
    """Обновляет клиента на одном сервере. Если его нет — добавляет.
    Возвращает (ok, reason) — reason заполнен только при ok=False, иначе None."""
    # v3 (Bearer-токен)
    if (server.get("api_token") or "").strip():
        ok, msg = xui_v3_update_client(server, client_uuid, uid, devices, expire_ms)
        if ok:
            print(f"[{server.get('country_name')}] updateClient v3 {client_uuid[:8]} OK")
        else:
            print(f"[{server.get('country_name')}] updateClient v3 {client_uuid[:8]} FAIL: {msg}")
        return ok, (None if ok else msg)
    # v2 (cookie-сессия). Ретрай на транзитные сбои — см. комментарий в xui_add_client_on_server.
    last_err = None
    for attempt in range(2):
        try:
            session, server = _get_v2_session(server, force_relogin=(attempt > 0))
            already, read_err = _fetch_panel_clients(server, session)
            existing = next((c for c in (already or []) if c.get("id") == client_uuid and c.get("email")), None) if not read_err else None
            ts = int(datetime.utcnow().timestamp())
            client_obj = {
                "id": client_uuid,
                "email": (existing or {}).get("email") or f"user_{uid}_{ts}",
                "limitIp": devices,
                "totalGB": 0,
                "expiryTime": expire_ms,
                "enable": True,
            }
            flow = server_client_flow(server)
            if flow:
                client_obj["flow"] = flow
            payload = {
                "id": int(server["inbound_id"]),
                "settings": json.dumps({"clients": [client_obj]}),
            }
            url = server["panel_url"].rstrip("/")
            with _v2_server_semaphores[url]:
                r = session.post(f"{url}/panel/api/inbounds/updateClient/{client_uuid}", json=payload, timeout=15)
            if r.status_code == 404:
                add_ok = xui_add_client_on_server(server, client_uuid, uid, devices, expire_ms)
                return add_ok, (None if add_ok else "updateClient 404, clients/add тоже не сработал")
            try:
                result = r.json()
            except Exception:
                result = {}
            if result.get("success"):
                print(f"[{server.get('country_name')}] updateClient {client_uuid[:8]} OK")
                return True, None
            if existing:
                print(f"[{server.get('country_name')}] updateClient failed ({result.get('msg', '')}), клиент уже есть — новую копию не создаю")
                return False, result.get("msg") or "updateClient не записал существующего клиента"
            print(f"[{server.get('country_name')}] updateClient failed ({result.get('msg', '')}) — trying addClient")
            add_ok = xui_add_client_on_server(server, client_uuid, uid, devices, expire_ms)
            add_reason = None if add_ok else f"updateClient: {result.get('msg', '?')}; addClient тоже не сработал"
            return add_ok, add_reason
        except Exception as e:
            last_err = str(e)[:200]
            if attempt == 0:
                time.sleep(0.4)
                continue
            print(f"[{server.get('country_name', '?')}] update_client error: {e}")
    return False, last_err


def xui_disable_client_on_server(server, client_uuid, enable=False):
    """Включает или выключает клиента. Успех проверяется повторным чтением панели."""
    try:
        ok, err = _set_client_enabled(server, client_uuid, bool(enable))
        if not ok:
            print(f"[{server.get('country_name', '?')}] disable_client: {err}")
        return ok
    except Exception as e:
        print(f"[{server.get('country_name', '?')}] disable_client error: {e}")
        return False


def get_client_expire(client_uuid):
    """Получить дату истечения клиента в Unix timestamp (секунды).
    Берёт expiryTime с первого сервера где клиент найден."""
    servers = get_active_servers()
    if not servers:
        return 0
    for server in servers:
        try:
            session, _ = xui_session(server)
            url = server["panel_url"].rstrip("/")
            r = session.get(f"{url}/xui/API/inbounds/list", timeout=10)
            data = r.json()
            for inbound in data.get("obj", []):
                if int(inbound.get("id", 0)) != int(server["inbound_id"]):
                    continue
                settings_raw = inbound.get("settings", "{}")
                settings = settings_raw if isinstance(settings_raw, dict) else json.loads(settings_raw)
                for client in settings.get("clients", []):
                    if client.get("id") == client_uuid:
                        return client.get("expiryTime", 0) // 1000
        except Exception as e:
            print(f"get_client_expire on {server.get('country_name')}: {e}")
            continue
    return 0


def get_existing_client(uid):
    """Возвращает постоянный UUID пользователя и последнюю запись подписки.

    UUID берётся из users.client_uuid — задаётся один раз при первой выдаче
    и больше никогда не меняется, даже если подписка истекла и была возобновлена.
    sub_id — последняя запись в subscriptions (активная или нет) для UPDATE вместо INSERT.
    """
    try:
        # Постоянный canonical UUID хранится в users — не меняется после первой выдачи
        u = sb.table("users").select("client_uuid").eq("user_id", uid).limit(1).execute()
        canonical_uuid = (u.data[0].get("client_uuid") or None) if u.data else None

        # Последняя запись подписки (активная или нет) — чтобы UPDATE вместо INSERT
        r = (sb.table("subscriptions").select("*")
               .eq("user_id", uid)
               .order("created_at", desc=True)
               .limit(1).execute())

        if r.data:
            sub = r.data[0]
            # Фолбэк: если canonical_uuid ещё не задан — берём из sub_url
            if not canonical_uuid and "/sub/" in sub.get("sub_url", ""):
                canonical_uuid = sub["sub_url"].split("/sub/")[-1]
            return sub["id"], canonical_uuid, sub.get("devices", 1)

        return None, canonical_uuid, 1
    except Exception:
        pass
    return None, None, None


def detect_device_type(ua: str) -> str:
    """Парсит User-Agent и возвращает 'ios' / 'android' / 'pc' / 'unknown'."""
    if not ua:
        return "unknown"
    ua_low = ua.lower()
    if any(k in ua_low for k in ["iphone", "ipad", "ios", "darwin"]):
        return "ios"
    if "android" in ua_low:
        return "android"
    if any(k in ua_low for k in ["windows", "macintosh", "linux", "x11"]):
        return "pc"
    if "happ" in ua_low:
        return "ios"  # Happ Plus в основном iOS
    if "v2ray" in ua_low:
        return "android"
    return "unknown"


def make_device_name(ua: str, dtype: str, device_model: str = None) -> str:
    """Формирует читаемое имя устройства.
    Если есть реальная модель из заголовка Happ (x-device-model) — используем её.
    Иначе fallback на платформу + версию из UA.
    """
    icons = {"ios": "🍏", "android": "🤖", "pc": "💻", "unknown": "📱"}
    icon = icons.get(dtype, "📱")
    if device_model and device_model.strip():
        return f"{icon} {device_model.strip()}"
    # Fallback — старая логика
    labels = {"ios": "iPhone/iPad", "android": "Android", "pc": "ПК", "unknown": "Устройство"}
    name = f"{icon} {labels.get(dtype, 'Устройство')}"
    import re as _re
    m = _re.search(r"(iOS|Android|Windows|Mac OS X)[ /]?(\d+[\d._]*)", ua or "", _re.IGNORECASE)
    if m:
        name += f" · {m.group(1)} {m.group(2).replace('_', '.')}"
    return name


# === DEVICE TRACKING FIX 2026-05 ===
# Окно "активности" устройства: запись считается активной если last_seen в этом окне
DEVICE_ACTIVITY_WINDOW_DAYS = 7


def _is_preview_ua(ua: str) -> bool:
    """True если UA — это превью-бот/краулер (превью ссылки в чате, не реальный клиент)."""
    if not ua:
        return False
    low = ua.lower()
    preview_markers = (
        "telegrambot", "twitterbot", "vkshare", "facebookexternalhit",
        "whatsapp", "bot", "preview", "crawler", "spider",
    )
    vpn_markers = ("happ", "v2ray", "v2box", "streisand", "shadowrocket",
                   "nekobox", "hiddify", "sing-box", "clash")
    has_vpn = any(m in low for m in vpn_markers)
    if has_vpn:
        return False  # реальный VPN-клиент — не превью
    # голый Mozilla/браузер без VPN-клиента — это превью/браузерный заход
    if "mozilla" in low or any(m in low for m in preview_markers):
        return True
    return False


def _detect_platform(ua: str) -> str:
    """Извлекает платформу из UA в любом формате."""
    low = (ua or "").lower()
    if "ios" in low or "iphone" in low or "ipad" in low or "mac os" in low or "macos" in low:
        return "ios"
    if "android" in low:
        return "android"
    if "windows" in low or "win64" in low or "win32" in low or "nt 10" in low:
        return "win"
    if "linux" in low:
        return "linux"
    return "unknown"


def _detect_client(ua: str) -> str:
    """Извлекает имя клиента из UA."""
    low = (ua or "").lower()
    for c in ("happ", "v2raytun", "v2rayng", "v2box", "streisand",
              "shadowrocket", "nekobox", "hiddify", "sing-box", "clash"):
        if c in low:
            return c.replace("-", "")
    return "client"


def _normalize_ua(ua: str) -> str:
    """Стабильный идентификатор устройства: client/platform.
    Не зависит от версии приложения и внутреннего device-id, которые
    меняются при обновлении/переустановке. Один физический телефон с одним
    VPN-клиентом = один ключ.
    Примеры:
        Happ/3.20.4/Android/177...   -> happ/android
        Happ/4.10.1/ios/260...       -> happ/ios
        Happ/2.0 iPhone iOS 17.5     -> happ/ios
        v2raytun/android             -> v2raytun/android
        V2Box 9.8.9;IOS 26.4.2       -> v2box/ios
    """
    if not ua:
        return "unknown"
    client = _detect_client(ua)
    platform = _detect_platform(ua)
    return f"{client}/{platform}"


def _device_key(hwid: str, user_agent: str) -> str:
    """HWID, иначе стабильный хвост UA (Happ/.../<id>), иначе клиент/платформа.
    Без хвоста все Android одного приложения схлопывались в одно устройство."""
    hw = (hwid or "").strip()
    if hw:
        return hw[:100]
    ua = user_agent or ""
    parts = [p.strip() for p in ua.split("/") if p.strip()]
    token = parts[-1] if len(parts) >= 4 else ""
    base = _normalize_ua(ua)
    if token and token.isalnum() and len(token) >= 6 and not token.isalpha():
        return f"{base}|{token}"
    return base


# === HWID DEVICE TRACKING 2026-05 ===
def track_device(client_uuid: str, client_ip: str, user_agent: str,
                 hwid: str = None, device_model: str = None,
                 device_os: str = None, os_version: str = None) -> dict:
    """
    Регистрирует/обновляет устройство при обращении к подписке.
    Возвращает {"allowed": bool, "reason": str, "device_id": int|None}.

    Логика 2026-05:
    1. Устройство идентифицируется по (client_uuid, normalized_user_agent).
       IP может меняться (мобильный интернет, Wi-Fi/4G переключения) — НЕ считаем это новым устройством.
    2. Подсчёт активных устройств — только тех, у кого last_seen в последние
       DEVICE_ACTIVITY_WINDOW_DAYS дней. Старые записи остаются в БД, но не
       блокируют новых подключений.
    3. Игнорируем запросы от Telegram-бота (превью ссылки в чате).
    4. На любую ошибку — разрешаем (lose mode), чтобы не сломать сервис юзерам.
    """
    try:
        # Игнорируем preview-запросы (превью ссылки в чате/соцсетях, не реальный клиент).
        # X-Hwid присылают только реальные приложения (Happ/V2RayTun) — такое устройство
        # трекаем всегда, даже если UA нестандартный (кастомный UA в настройках подписки)
        if not (hwid or "").strip() and _is_preview_ua(user_agent):
            return {"allowed": True, "reason": "preview_ignored", "device_id": None}

        # Находим подписку. UUID проверяем целиком: LIKE по сырому хвосту
        # из URL принимал короткий суффикс и мог сесть на чужую запись.
        if not _CLIENT_UUID_RE.match(client_uuid or ""):
            return {"allowed": False, "reason": "subscription_not_found", "device_id": None}
        sub_q = (
            sb.table("subscriptions")
            .select("*").eq("status", "active")
            .like("sub_url", f"%/sub/{client_uuid}")
            .limit(1).execute()
        )
        if not sub_q.data:
            return {"allowed": False, "reason": "subscription_not_found", "device_id": None}
        sub = sub_q.data[0]
        if not subscription_is_live(sub):
            return {"allowed": False, "reason": "subscription_not_found", "device_id": None}
        user_id = sub["user_id"]
        device_limit = int(sub.get("devices") or 1)

        normalized_ua = _normalize_ua(user_agent)
        now_iso = datetime.utcnow().isoformat()

        # Идентификатор устройства: HWID (приоритет) → fallback на платформу (UA).
        # HWID стабилен (железо); платформа стабильна при обновлении приложения.
        device_key_ua_platform = normalized_ua  # = client/platform
        device_key = _device_key(hwid, user_agent)

        all_devs_q = (
            sb.table("user_devices").select("*")
            .eq("user_id", user_id)
            .eq("client_uuid", client_uuid)
            .execute()
        )
        all_devs = all_devs_q.data or []

        def _dev_key(d):
            return _device_key(d.get("hwid") or "", d.get("user_agent") or "")

        existing_dev = None
        for d in all_devs:
            if _dev_key(d) == device_key:
                existing_dev = d
                break

        if existing_dev and existing_dev.get("is_active"):
            # Знакомое устройство — обновляем (IP/модель/ОС могли уточниться).
            # Снятое админом (is_active=false) сюда не попадает: иначе следующий
            # запрос подписки снова включал его в обход лимита.
            upd = {
                "ip_address": client_ip,
                "last_seen": now_iso,
                "is_active": True,
                "user_agent": (user_agent or "")[:500],
            }
            if hwid: upd["hwid"] = hwid[:100]
            if device_model: upd["device_model"] = device_model[:100]
            if device_os: upd["device_os"] = device_os[:50]
            if os_version: upd["os_version"] = os_version[:50]
            # Обновим красивое имя если модель появилась
            if device_model:
                dtype = detect_device_type(user_agent) if not device_os else (
                    "ios" if "ios" in (device_os or "").lower() else
                    "android" if "android" in (device_os or "").lower() else
                    detect_device_type(user_agent))
                upd["device_name"] = make_device_name(user_agent, dtype, device_model)
            sb.table("user_devices").update(upd).eq("id", existing_dev["id"]).execute()
            return {"allowed": True, "reason": "refreshed", "device_id": existing_dev["id"]}

        # РЕКОНСИЛЯЦИЯ: пришёл hwid, точного матча нет, но есть осиротевшая
        # запись БЕЗ hwid той же платформы — это то же устройство (Happ обновился
        # и начал слать hwid). Обновляем её, а не плодим дубль.
        if hwid:
            for d in all_devs:
                if not d.get("is_active"):
                    continue
                if (d.get("hwid") or "").strip():
                    continue
                if _normalize_ua(d.get("user_agent") or "") == device_key_ua_platform:
                    upd2 = {
                        "hwid": hwid[:100],
                        "ip_address": client_ip,
                        "last_seen": now_iso,
                        "is_active": True,
                        "user_agent": (user_agent or "")[:500],
                    }
                    if device_model: upd2["device_model"] = device_model[:100]
                    if device_os: upd2["device_os"] = device_os[:50]
                    if os_version: upd2["os_version"] = os_version[:50]
                    if device_model:
                        _dt2 = ("ios" if "ios" in (device_os or "").lower() else
                                "android" if "android" in (device_os or "").lower() else
                                detect_device_type(user_agent))
                        upd2["device_name"] = make_device_name(user_agent, _dt2, device_model)
                    sb.table("user_devices").update(upd2).eq("id", d["id"]).execute()
                    return {"allowed": True, "reason": "reconciled_hwid", "device_id": d["id"]}

        # Новое устройство — проверим лимит, считая только активных за окно
        from datetime import timedelta
        cutoff = (datetime.utcnow() - timedelta(days=DEVICE_ACTIVITY_WINDOW_DAYS)).isoformat()

        active_recent_q = (
            sb.table("user_devices").select("user_agent,hwid")
            .eq("user_id", user_id)
            .eq("is_active", True)
            .gte("last_seen", cutoff)
            .execute()
        )
        # Уникальные устройства по device_key (HWID или нормализованный UA)
        unique_keys = set()
        for d in (active_recent_q.data or []):
            k = _device_key(d.get("hwid") or "", d.get("user_agent") or "")
            unique_keys.add(k)
        active_count = len(unique_keys)

        if active_count >= device_limit:
            app.logger.warning(
                f"Device limit exceeded: user={user_id} limit={device_limit} "
                f"unique_active={active_count} IP={client_ip} UA={normalized_ua}"
            )
            return {"allowed": False, "reason": "limit_exceeded", "device_id": None}

        # Снятое устройство возвращается только если под лимитом есть место.
        if existing_dev:
            sb.table("user_devices").update({
                "ip_address": client_ip,
                "last_seen": now_iso,
                "is_active": True,
                "user_agent": (user_agent or "")[:500],
                "hwid": ((hwid or "")[:100] or None),
            }).eq("id", existing_dev["id"]).execute()
            return {"allowed": True, "reason": "reactivated", "device_id": existing_dev["id"]}

        # Добавляем новое устройство
        if device_os:
            dtype = ("ios" if "ios" in device_os.lower() else
                     "android" if "android" in device_os.lower() else
                     detect_device_type(user_agent))
        else:
            dtype = detect_device_type(user_agent)
        dname = make_device_name(user_agent, dtype, device_model)
        new_dev = sb.table("user_devices").insert({
            "user_id": user_id,
            "device_name": dname,
            "device_type": dtype,
            "device_info": (user_agent or "")[:200],
            "client_uuid": client_uuid,
            "ip_address": client_ip,
            "user_agent": (user_agent or "")[:500],
            "hwid": (hwid or None) and hwid[:100],
            "device_model": (device_model or None) and device_model[:100],
            "device_os": (device_os or None) and device_os[:50],
            "os_version": (os_version or None) and os_version[:50],
            "connected_at": now_iso,
            "last_seen": now_iso,
            "is_active": True,
        }).execute()
        dev_id = new_dev.data[0]["id"] if new_dev.data else None
        app.logger.info(f"New device tracked: user={user_id} IP={client_ip} type={dtype} UA={normalized_ua} id={dev_id}")
        return {"allowed": True, "reason": "added", "device_id": dev_id}
    except Exception as e:
        app.logger.error(f"track_device error: {e}")
        # Lose mode: при любой ошибке — разрешаем, чтобы не блокировать юзеров
        return {"allowed": True, "reason": "error_allow_anyway", "device_id": None}


@app.route('/sub/<client_uuid>')
def subscription(client_uuid):
    """Отдать подписку клиенту — JSON-массив конфигов для всех активных серверов.
    Также регистрирует устройство по IP и проверяет лимит."""
    import json as _json
    import subscription_generator

    if not _CLIENT_UUID_RE.match(client_uuid or ""):
        return Response("Subscription not found", status=404)

    # IP клиента (учитываем nginx прокси)
    client_ip = (request.headers.get('X-Real-IP') or
                 request.headers.get('X-Forwarded-For', '').split(',')[0].strip() or
                 request.remote_addr or "unknown")
    user_agent = request.headers.get('User-Agent', '')
    # Заголовки Happ для идентификации устройства
    hwid = request.headers.get('X-Hwid', '') or request.headers.get('x-hwid', '')
    device_model = request.headers.get('X-Device-Model', '') or request.headers.get('x-device-model', '')
    device_os = request.headers.get('X-Device-Os', '') or request.headers.get('x-device-os', '')
    os_version = request.headers.get('X-Ver-Os', '') or request.headers.get('x-ver-os', '')

    # Внутренняя проверка аудита — не трекаем устройство, не проверяем лимит
    _INTERNAL_IPS = {"127.0.0.1", "188.214.107.107"}
    is_audit = (
        request.headers.get("X-Audit-Internal") == "1"
        and client_ip in _INTERNAL_IPS
    )

    if is_audit:
        # Просто убеждаемся что подписка существует, затем отдаём конфиги
        chk = (sb.table("subscriptions").select("user_id,status,expires_at")
               .eq("status", "active").like("sub_url", f"%/sub/{client_uuid}").limit(1).execute())
        if not chk.data or not subscription_is_live(chk.data[0]):
            return Response("Subscription not found", status=404)
    else:
        # Регистрация устройства / проверка лимита
        track_result = track_device(client_uuid, client_ip, user_agent,
                                    hwid=hwid, device_model=device_model,
                                    device_os=device_os, os_version=os_version)
        if not track_result["allowed"]:
            if track_result["reason"] == "limit_exceeded":
                app.logger.info(f"Subscription blocked (limit): {client_uuid} from {client_ip}")
                return Response("Device limit exceeded for this subscription", status=403)
            if track_result["reason"] == "subscription_not_found":
                # UUID от старой (истёкшей) подписки — ищем активную у того же пользователя
                old_sub_q = (sb.table("subscriptions").select("user_id")
                               .like("sub_url", f"%/sub/{client_uuid}").limit(1).execute())
                redirected = False
                if old_sub_q.data:
                    uid_owner = old_sub_q.data[0]["user_id"]
                    active_q = (sb.table("subscriptions").select("sub_url")
                                  .eq("user_id", uid_owner).eq("status", "active").limit(1).execute())
                    if active_q.data:
                        new_url = active_q.data[0].get("sub_url", "")
                        if "/sub/" in new_url:
                            new_uuid = new_url.split("/sub/")[-1]
                            app.logger.info(
                                f"sub redirect: old {client_uuid[:8]} → active {new_uuid[:8]} "
                                f"user={uid_owner}"
                            )
                            client_uuid = new_uuid
                            # повторно трекаем с новым UUID
                            track_result = track_device(client_uuid, client_ip, user_agent,
                                                        hwid=hwid, device_model=device_model,
                                                        device_os=device_os, os_version=os_version)
                            if not track_result["allowed"]:
                                if track_result["reason"] == "limit_exceeded":
                                    return Response("Device limit exceeded for this subscription", status=403)
                                return Response("Subscription not found", status=404)
                            redirected = True
                if not redirected:
                    return Response("Subscription not found", status=404)

    # Получаем активные серверы
    try:
        srv = sb.table("servers").select("*").eq("is_active", True).order("sort_order").execute()
        servers = srv.data or []
    except Exception as e:
        app.logger.error(f"Servers fetch error: {e}")
        servers = []
    if not servers:
        return Response("No active servers", status=503)

    # === РКН-блокировки 2026-11 === — доп. сервер за Cloudflare Tunnel (VLESS+WS+TLS,
    # не Reality) для обхода DPI-блокировки по сигнатуре протокола. Не в таблице servers —
    # отдельный raw-xray на релее, не управляется через 3X-UI (xui_* форсят XTLS-flow,
    # несовместимый с ws). Синхронизация клиентов — отдельным cron-скриптом на APP.
    # См. docs/vpn-servers-ip-block-runbook.md п.9.
    if CF_UNIVERSAL_ENABLED:
        servers = [CF_UNIVERSAL_SERVER] + servers

    expire_ts = 0
    try:
        exp_row = (sb.table("subscriptions").select("expires_at")
                   .like("sub_url", f"%/sub/{client_uuid}")
                   .order("expires_at", desc=True).limit(1).execute())
        if exp_row.data:
            expire_ts = _expire_unix(exp_row.data[0].get("expires_at"))
    except Exception as e:
        app.logger.error(f"sub expire header {client_uuid[:8]}: {e}")
    common_headers = {
        "profile-title": "TuVPN",
        "profile-update-interval": "1",
        "support-url": "https://t.me/MaxArtVPN_bot",
        "subscription-userinfo": f"upload=0; download=0; total=0; expire={expire_ts}",
    }

    # Happ определяется по своим кастомным заголовкам — только он присылает X-Hwid.
    # Happ ожидает полный JSON Xray-конфиг с правилами маршрутизации.
    # Все остальные клиенты (Изи VPN, Shadowrocket, V2RayNG и т.д.) используют
    # стандартный формат: base64-строка из vless:// URI.
    is_happ = bool(hwid)
    if is_happ:
        announcement_b64 = "4pqg77iPINCd0LUg0YDQsNCx0L7RgtCw0LXRgj8g0J3QsNC20LzQuCDwn5SEINC4INCy0YvQsdC10YDQuCDQtNGA0YPQs9GD0Y4g0LvQvtC60LDRhtC40Y4uIPCfk4Ug0J/RgNC+0LTQu9C10LLQsNC5INC30LDRgNCw0L3QtdC1IOKAlCBUZWxlZ3JhbSDQt9Cw0LzQtdC00LvRj9GO0YIh"
        configs = subscription_generator.build_subscription(servers, client_uuid)
        body = _json.dumps(configs, ensure_ascii=False, separators=(",", ":"))
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            **common_headers,
            "announce": "base64:" + announcement_b64,
        }
        return Response(body, headers=headers)

    body = subscription_generator.build_vless_subscription(servers, client_uuid)
    headers = {"Content-Type": "text/plain; charset=utf-8", **common_headers}
    return Response(body, headers=headers)




# === SERVER SYNC (backfill clients) ===
def get_server_by_id(server_id: int):
    """Получить сервер из Supabase по id (возвращает dict или None)."""
    try:
        r = sb.table("servers").select("*").eq("id", server_id).limit(1).execute()
        return r.data[0] if r.data else None
    except Exception as e:
        print(f"get_server_by_id error: {e}")
        return None


def backfill_server_clients(server: dict) -> dict:
    """
    Раскатать все активные подписки на указанный сервер.
    v3: один GET inbound + один POST inbound + отдельные add для новых — O(1) вместо O(n).
    v2: поштучно через updateClient/addClient.
    Возвращает {"total": N, "ok": K, "failed": F, "failures": [...]}.
    """
    code = server.get("code") or server.get("country_name") or f"id={server.get('id')}"
    print(f"[sync] Backfill начат для {code}")

    try:
        subs_r = sb.table("subscriptions").select("user_id,devices,sub_url,expires_at").eq("status", "active").execute()
        subs = subs_r.data or []
    except Exception as e:
        return {"total": 0, "ok": 0, "failed": 0, "failures": [], "error": f"db: {e}"}

    now = datetime.utcnow()
    total = len(subs)
    failures = []

    # Разбираем подписки — отделяем валидные от сломанных/просроченных
    valid_items = []
    for sub in subs:
        url_s = sub.get("sub_url") or ""
        if "/sub/" not in url_s:
            failures.append({"user_id": sub.get("user_id"), "error": "no uuid in sub_url"})
            continue
        client_uuid = url_s.split("/sub/")[-1].strip()
        uid = int(sub["user_id"])
        devices = int(sub.get("devices") or 1)
        exp_raw = sub.get("expires_at")
        try:
            exp_dt = datetime.fromisoformat(exp_raw.replace("Z", "+00:00")).replace(tzinfo=None) if exp_raw else (now + timedelta(days=30))
        except Exception:
            exp_dt = now + timedelta(days=30)
        if exp_dt <= now:
            failures.append({"user_id": uid, "error": "subscription expired"})
            continue
        expire_ms = int(exp_dt.timestamp() * 1000)
        valid_items.append({"uuid": client_uuid, "uid": uid, "devices": devices, "expire_ms": expire_ms})

    if not valid_items:
        print(f"[sync] Backfill {code}: нет активных подписок")
        return {"total": total, "ok": 0, "failed": len(failures), "failures": failures[:20]}

    # v3: bulk-операция (один GET + один POST inbound)
    is_v3 = bool((server.get("api_token") or "").strip())
    if is_v3:
        result = xui_v3_bulk_sync(server, valid_items)
        ok = result["ok"]
        failed_count = result["failed"]
        failures.extend(result.get("failures", []))
    else:
        # v2: поштучно
        ok = 0
        failed_count = 0
        for item in valid_items:
            success, reason = xui_update_client_on_server(server, item["uuid"], item["uid"], item["devices"], item["expire_ms"])
            if success:
                ok += 1
            else:
                failed_count += 1
                failures.append({"user_id": item["uid"], "uuid": item["uuid"][:8], "error": reason or "xui rejected"})

    total_failed = len(failures)
    print(f"[sync] Backfill {code}: {ok}/{total} OK, {total_failed} failed")
    return {"total": total, "ok": ok, "failed": total_failed, "failures": failures[:20]}


def _sync_job_run(job_id: str, fn, *args):
    """Запускает синк-задачу в фоне, сохраняет результат в _sync_jobs."""
    try:
        result = fn(*args)
        with _sync_jobs_lock:
            _sync_jobs[job_id]["status"] = "done"
            _sync_jobs[job_id].update(result)
    except Exception as e:
        with _sync_jobs_lock:
            _sync_jobs[job_id]["status"] = "error"
            _sync_jobs[job_id]["error"] = str(e)


def _sync_all_job(job_id: str, servers: list):
    """Синкает все серверы последовательно, накапливает per_server."""
    per_server = []
    for s in servers:
        try:
            res = backfill_server_clients(s)
            per_server.append({"server_id": s["id"], "code": s.get("code"),
                                "country_name": s.get("country_name"), **res})
        except Exception as e:
            per_server.append({"server_id": s["id"], "code": s.get("code"), "error": _err(e)})
        with _sync_jobs_lock:
            _sync_jobs[job_id]["progress"] = len(per_server)
    with _sync_jobs_lock:
        _sync_jobs[job_id]["status"] = "done"
        _sync_jobs[job_id]["servers"] = per_server


@app.route('/admin-api/servers/<int:server_id>/sync', methods=['POST', 'OPTIONS'])
@require_perm("manage_servers")
def admin_sync_server(server_id):
    """Запустить синхронизацию одного сервера асинхронно. Возвращает job_id для polling."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    server = get_server_by_id(server_id)
    if not server:
        return jsonify({"success": False, "error": "server not found"}), 404
    if not server.get("is_active"):
        return jsonify({"success": False, "error": "server is not active"}), 400
    job_id = str(uuid.uuid4())[:12]
    with _sync_jobs_lock:
        _sync_jobs[job_id] = {"status": "running", "server_id": server_id, "code": server.get("code")}
    threading.Thread(
        target=_sync_job_run, args=(job_id, backfill_server_clients, server), daemon=True
    ).start()
    return jsonify({"success": True, "job_id": job_id, "status": "running"})


@app.route('/admin-api/servers/sync_all', methods=['POST', 'OPTIONS'])
@require_perm("manage_servers")
def admin_sync_all_servers():
    """Запустить синхронизацию всех серверов асинхронно. Возвращает job_id для polling."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    servers = get_active_servers()
    if not servers:
        return jsonify({"success": False, "error": "no active servers"}), 400
    job_id = str(uuid.uuid4())[:12]
    with _sync_jobs_lock:
        _sync_jobs[job_id] = {"status": "running", "total_servers": len(servers), "progress": 0}
    threading.Thread(target=_sync_all_job, args=(job_id, servers), daemon=True).start()
    return jsonify({"success": True, "job_id": job_id, "status": "running", "total_servers": len(servers)})


@app.route('/admin-api/sync_status/<job_id>', methods=['GET'])
@require_perm("view_servers")
def sync_status(job_id):
    """Статус асинхронной синхронизации."""
    with _sync_jobs_lock:
        job = dict(_sync_jobs.get(job_id) or {})
    if not job:
        return jsonify({"status": "not_found"}), 404
    return jsonify(job)


def cleanup_stale_clients(server: dict) -> dict:
    """
    Удаляет из 3X-UI клиентов которых нет в активных подписках.
    v3: читает inbound, фильтрует, пишет обратно.
    v2: поштучно через updateClient с enable=False (disable, не delete).
    Возвращает {"total_on_server": N, "active_in_db": M, "removed": K, "failures": [...]}.
    """
    code = server.get("code") or server.get("country_name") or "?"
    print(f"[cleanup] Начат для {code}")

    try:
        subs_r = sb.table("subscriptions").select("sub_url,status,expires_at").eq("status", "active").execute()
        now_live = datetime.utcnow()
        active_uuids = set()
        for s in (subs_r.data or []):
            if not subscription_is_live(s, now_live):
                continue
            url_s = s.get("sub_url", "")
            if "/sub/" in url_s:
                active_uuids.add(url_s.split("/sub/")[-1].strip())
    except Exception as e:
        return {"error": f"db: {e}", "removed": 0, "failures": []}

    is_v3 = bool((server.get("api_token") or "").strip())
    failures = []
    removed = 0

    if is_v3:
        session, url, iid, obj = xui_v3_read_inbound(server)
        if obj is None:
            return {"error": "cannot read inbound", "removed": 0, "failures": []}
        settings_raw = obj.get("settings", "{}")
        try:
            settings = json.loads(settings_raw) if isinstance(settings_raw, str) else (settings_raw or {})
        except Exception:
            settings = {}
        clients = settings.get("clients", [])
        total_on_server = len(clients)
        keep = [c for c in clients if c.get("id") in active_uuids]
        stale = [c for c in clients if c.get("id") not in active_uuids]
        removed = len(stale)
        if removed > 0:
            settings["clients"] = keep
            obj["settings"] = json.dumps(settings)
            ok, msg = xui_v3_write_inbound(session, url, iid, obj)
            if not ok:
                return {"error": f"write failed: {msg}", "removed": 0, "failures": [], "total_on_server": total_on_server, "active_in_db": len(active_uuids)}
        print(f"[cleanup] {code}: удалено {removed} стейловых из {total_on_server}")
    else:
        # v2: получаем список, отключаем стейловых через updateClient enable=False
        try:
            sess, srv = xui_session(server)
            url_s = srv["panel_url"].rstrip("/")
            iid_s = int(srv["inbound_id"])
            r = sess.get(f"{url_s}/xui/API/inbounds/list", timeout=15)
            data = r.json()
            clients = []
            for ib in data.get("obj", []):
                if int(ib.get("id", 0)) == iid_s:
                    st = ib.get("settings", "{}")
                    st = json.loads(st) if isinstance(st, str) else st
                    clients = st.get("clients", [])
                    break
        except Exception as e:
            return {"error": f"v2 list failed: {e}", "removed": 0, "failures": []}
        total_on_server = len(clients)
        stale = [c for c in clients if c.get("id") not in active_uuids]
        keep = [c for c in clients if c.get("id") in active_uuids]
        removed = len(stale)
        if stale:
            # v2: находим полный inbound-объект и пишем обратно только с активными
            try:
                full_inbound = None
                for ib in data.get("obj", []):
                    if int(ib.get("id", 0)) == iid_s:
                        full_inbound = ib
                        break
                if full_inbound:
                    sess2, srv2 = xui_session(server)
                    # Патчим только clients — остальные поля settings (decryption и др.) сохраняем
                    st_full = full_inbound.get("settings", "{}")
                    st_full = json.loads(st_full) if isinstance(st_full, str) else (st_full or {})
                    st_full["clients"] = keep
                    full_inbound["settings"] = json.dumps(st_full)
                    r2 = sess2.post(f"{url_s}/panel/api/inbounds/update/{iid_s}", json=full_inbound, timeout=20)
                    result2 = r2.json()
                    if not result2.get("success"):
                        failures.append({"error": f"v2 update failed: {result2.get('msg','?')}"})
                        removed = 0
                else:
                    failures.append({"error": "inbound not found in list"})
                    removed = 0
            except Exception as e:
                failures.append({"error": _err(e)})
                removed = 0

    return {
        "total_on_server": total_on_server if 'total_on_server' in dir() else 0,
        "active_in_db": len(active_uuids),
        "removed": removed,
        "failures": failures[:10],
    }


@app.route('/admin-api/servers/<int:server_id>/cleanup', methods=['POST', 'OPTIONS'])
@require_perm("manage_servers")
def admin_cleanup_server(server_id):
    """Удалить стейловых клиентов с сервера (не в активных подписках)."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    server = get_server_by_id(server_id)
    if not server:
        return jsonify({"success": False, "error": "server not found"}), 404
    if not server.get("is_active"):
        return jsonify({"success": False, "error": "server is not active"}), 400
    job_id = str(uuid.uuid4())[:12]
    with _sync_jobs_lock:
        _sync_jobs[job_id] = {"status": "running", "server_id": server_id, "code": server.get("code"), "type": "cleanup"}
    def _run():
        try:
            result = cleanup_stale_clients(server)
            with _sync_jobs_lock:
                _sync_jobs[job_id].update({"status": "done", **result})
        except Exception as e:
            with _sync_jobs_lock:
                _sync_jobs[job_id].update({"status": "error", "error": _err(e)})
    threading.Thread(target=_run, daemon=True).start()
    return jsonify({"success": True, "job_id": job_id, "status": "running"})


@app.route('/admin-api/servers/cleanup_all', methods=['POST', 'OPTIONS'])
@require_perm("manage_servers")
def admin_cleanup_all_servers():
    """Удалить стейловых клиентов со всех серверов."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    servers = get_active_servers()
    if not servers:
        return jsonify({"success": False, "error": "no active servers"}), 400
    job_id = str(uuid.uuid4())[:12]
    with _sync_jobs_lock:
        _sync_jobs[job_id] = {"status": "running", "total_servers": len(servers), "progress": 0, "type": "cleanup_all"}
    def _run_all():
        per_server = []
        for s in servers:
            try:
                res = cleanup_stale_clients(s)
                per_server.append({"server_id": s["id"], "code": s.get("code"), **res})
            except Exception as e:
                per_server.append({"server_id": s["id"], "code": s.get("code"), "error": _err(e)})
            with _sync_jobs_lock:
                _sync_jobs[job_id]["progress"] = len(per_server)
        with _sync_jobs_lock:
            _sync_jobs[job_id].update({"status": "done", "servers": per_server})
    threading.Thread(target=_run_all, daemon=True).start()
    return jsonify({"success": True, "job_id": job_id, "status": "running", "total_servers": len(servers)})


@app.route('/admin-api/servers/<int:server_id>/apply_reality', methods=['POST', 'OPTIONS'])
@require_perm("manage_servers")
def admin_apply_reality(server_id):
    """Записать SNI/Reality-настройки из БД на сам VPN-сервер (serverNames + донор) + рестарт xray."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    server = get_server_by_id(server_id)
    if not server:
        return jsonify({"success": False, "error": "server not found"}), 404
    if not server.get("is_active"):
        return jsonify({"success": False, "error": "server is not active"}), 400
    try:
        ok, message, restarted, restart_msg = apply_reality_sni(server)
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)[:300]}), 500
    if not ok:
        return jsonify({"success": False, "error": message})
    return jsonify({"success": True, "message": message, "restarted": restarted, "restart_msg": restart_msg})


# === END SERVER SYNC ===

def issue_subscription(uid: int, devices: int, days: int) -> dict:
    """Выдать/продлить подписку на всех активных серверах.
    UUID пользователя неизменен с первой выдачи — хранится в users.client_uuid.
    При истечении/отзыве и повторной выдаче UUID тот же, sub_url не меняется.
    Применяет накопленные bonus_days.
    """
    try:
        # Учитываем bonus_days
        bonus_days = 0
        try:
            u_row = sb.table("users").select("bonus_days").eq("user_id", uid).limit(1).execute()
            bonus_days = (u_row.data[0].get("bonus_days") or 0) if u_row.data else 0
        except Exception:
            pass
        total_days = days + bonus_days

        # Получаем постоянный UUID и последнюю запись подписки (активную или нет)
        sub_id, existing_uuid, _ = get_existing_client(uid)
        now = datetime.utcnow()

        if existing_uuid:
            # Всегда реиспользуем UUID — UUID пользователя не меняется никогда
            client_uuid = existing_uuid
            # База для расчёта: текущая expires_at если активна, иначе now
            try:
                if sub_id:
                    cur_row = (sb.table("subscriptions")
                                 .select("expires_at,status").eq("id", sub_id).limit(1).execute())
                    if cur_row.data:
                        cur_exp_raw = cur_row.data[0]["expires_at"]
                        is_active = cur_row.data[0]["status"] == "active"
                        cur_exp = _parse_utc_naive(cur_exp_raw) if cur_exp_raw else now
                        if cur_exp is None:
                            cur_exp = now
                        # Продлеваем от текущей даты истечения только если подписка ещё действует
                        base = cur_exp if (is_active and cur_exp > now) else now
                    else:
                        base = now
                else:
                    base = now
            except Exception:
                base = now
            new_expires = base + timedelta(days=total_days)
            action = "extended"
        else:
            # Первая выдача — генерируем UUID один раз
            client_uuid = str(uuid.uuid4())
            new_expires = now + timedelta(days=total_days)
            action = "created"

        expire_ms = int(new_expires.timestamp() * 1000)

        # Применяем на всех активных серверах
        servers = get_active_servers()
        if not servers:
            return {"success": False, "error": "no active servers in DB"}

        success_count = 0
        failed_servers = []
        for server in servers:
            # При наличии existing_uuid обновляем (xui_update умеет add-if-missing)
            if existing_uuid:
                ok, _reason = xui_update_client_on_server(server, client_uuid, uid, devices, expire_ms)
            else:
                ok = xui_add_client_on_server(server, client_uuid, uid, devices, expire_ms)
            if ok:
                success_count += 1
            else:
                failed_servers.append(server.get("code") or server.get("country_name") or "?")

        if success_count == 0:
            return {"success": False, "error": "failed on all servers"}

        # Уведомляем суперадмина о частичном сбое (П.4)
        if failed_servers:
            try:
                fail_list = ", ".join(failed_servers)
                notify_user(SUPERADMIN_ID,
                    f"⚠️ <b>Подписка выдана частично!</b>\n\n"
                    f"👤 user_id: <code>{uid}</code>\n"
                    f"✅ {success_count}/{len(servers)} серверов\n"
                    f"❌ Сбой на: <b>{fail_list}</b>\n\n"
                    f"Что делать: откройте диагностику пользователя в панели и нажмите «🔧 Починить» напротив сбойных серверов.")
            except Exception:
                pass

        # Сохраняем в Supabase
        sub_url = f"{SUB_BASE_URL}/sub/{client_uuid}"
        sub_data = {
            "user_id": uid,
            "devices": devices,
            "status": "active",
            "sub_url": sub_url,
            "expires_at": new_expires.isoformat(),
            "notified_3d": False,
            "notified_1d": False,
            "notified_expired": False,
        }
        # Критично: клиенты уже созданы на VPN-панелях выше — если тут словим транзитный
        # обрыв связи с Supabase и не сохраним, юзер останется без sub_url при готовом VPN.
        # Ретраим, чтобы не терять успешную выдачу из-за случайного "Server disconnected".
        if sub_id:
            # Обновляем существующую запись (даже если была inactive) — не создаём дубли
            _sb_retry(lambda: sb.table("subscriptions").update(sub_data).eq("id", sub_id).execute())
        else:
            # Первая выдача — создаём запись
            sub_data["started_at"] = now.isoformat()
            _sb_retry(lambda: sb.table("subscriptions").insert(sub_data).execute())

        # users.client_uuid устанавливается ОДИН раз при первой выдаче, больше не меняется
        if not existing_uuid:
            _sb_retry(lambda: sb.table("users").update({"client_uuid": client_uuid}).eq("user_id", uid).execute())

        # Списываем bonus_days если применили
        if bonus_days > 0:
            try:
                sb.table("users").update({"bonus_days": 0}).eq("user_id", uid).execute()
                print(f"Применены {bonus_days} бонусных дней для user_id={uid}")
            except Exception:
                pass

        print(f"✅ {action} user_id={uid} uuid={client_uuid[:8]} on {success_count}/{len(servers)} servers, expires {new_expires}")
        return {
            "success": True,
            "uuid": client_uuid,
            "sub_url": sub_url,
            "action": action,
            "servers": success_count,
        }
    except Exception as e:
        print(f"❌ Ошибка issue_subscription: {e}")
        return {"success": False, "error": _err(e)}

def apply_referral_bonus(user_id: int, days: int, reason: str):
    """Начислить реферальный бонус (multi-server версия)"""
    try:
        print(f"🔄 Начисление реф. бонуса {days} дней для {user_id} ({reason})")
        
        servers = get_active_servers()
        if not servers:
            servers = [{"panel_url": PANEL_URL, "panel_login": PANEL_USER, "panel_password": PANEL_PASS, "country_name": "Finland"}]
        
        existing = sb.table("subscriptions").select("*").eq("user_id", user_id).eq("status", "active").execute()
        
        if existing.data:
            sub = existing.data[0]
            current = _parse_utc_naive(sub.get("expires_at"))
            if current is None:
                raise ValueError(f"не читается срок подписки: {sub.get('expires_at')}")
            new_expires = current + timedelta(days=days)
            expires_str = new_expires.isoformat()
            
            client_uuid = sub["sub_url"].split("/sub/")[-1] if "/sub/" in sub.get("sub_url", "") else str(uuid.uuid4())
            
            expire_ms = int(new_expires.replace(tzinfo=timezone.utc).timestamp() * 1000)
            devices_count = sub.get("devices", 1)
            for server in servers:
                xui_update_client_on_server(server, client_uuid, user_id, devices_count, expire_ms)  # fire-and-forget, (ok, reason) не нужны здесь
            
            sb.table("subscriptions").update({"expires_at": expires_str, "notified_3d": False, "notified_1d": False, "notified_expired": False}).eq("id", sub["id"]).execute()
        else:
            issue_subscription(user_id, 1, days)
        
        print(f"✅ Реферальный бонус успешно начислен пользователю {user_id}")
        return True
    except Exception as e:
        print(f"❌ Ошибка apply_referral_bonus: {e}")
        return False

def notify_user(user_id: int, text: str, reply_markup: dict = None) -> bool:
    """Отправляет сообщение пользователю в Telegram через HTTP API."""
    try:
        import requests
        from config import BOT_TOKEN
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
        payload = {
            "chat_id": user_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        r = requests.post(url, json=payload, timeout=10)
        return r.status_code == 200
    except Exception as e:
        app.logger.error(f"Не удалось отправить сообщение user_id={user_id}: {e}")
        return False


# ====================== ADMIN API: СЕРВЕРЫ ======================
@app.route('/admin-api/servers', methods=['GET', 'POST'])
def servers_api():
    """Получить список серверов или добавить новый"""
    tg_id = getattr(request, 'admin_tg_id', None)
    needed = 'view_servers' if request.method == 'GET' else 'manage_servers'
    if not has_permission(tg_id, needed):
        return jsonify({"success": False, "error": "forbidden", "required_permission": needed}), 403
    try:
        if request.method == 'GET':
            r = sb.table('servers').select('*').order('sort_order').execute()
            return jsonify({"success": True, "servers": [_mask_server_secrets(s) for s in (r.data or [])]})
        
        if request.method == 'POST':
            data = request.get_json()
            required = ['code', 'country_name', 'panel_url', 'panel_login', 'panel_password', 'server_ip']
            for field in required:
                if field not in data:
                    return jsonify({"success": False, "error": f"Поле {field} обязательно"}), 400
            
            new_server = {
                "code": data['code'],
                "country_name": data['country_name'],
                "country_flag": data.get('country_flag', ''),
                "country_code": data.get('country_code', data['code'].split('-')[0].upper()),
                "panel_url": data['panel_url'],
                "panel_login": data['panel_login'],
                "panel_password": encrypt_panel_password(data['panel_password']),
                "api_token": data.get('api_token', ''),
                "inbound_id": data.get('inbound_id', 1),
                "server_ip": data['server_ip'],
                "server_port": data.get('server_port', 443),
                "public_key": data.get('public_key', ''),
                "short_id": data.get('short_id', ''),
                "sni": data.get('sni', 'www.bing.com'),
                "flow": data.get('flow', 'xtls-rprx-vision'),
                "fingerprint": data.get('fingerprint', 'chrome'),
                "is_active": data.get('is_active', True),
                "sort_order": data.get('sort_order', 0),
                "created_at": datetime.utcnow().isoformat()
            }
            
            ins = sb.table('servers').insert(new_server).execute()

            
            new_id = ins.data[0]['id'] if ins.data else None

            
            # === AUTO-SYNC ON CREATE ===

            
            sync_started = False

            
            if new_id and new_server.get('is_active'):

            
                try:

            
                    created_server = get_server_by_id(new_id)

            
                    if created_server:

            
                        threading.Thread(

            
                            target=backfill_server_clients,

            
                            args=(created_server,),

            
                            daemon=True,

            
                        ).start()

            
                        sync_started = True

            
                        print(f'[auto-sync] backfill стартовал для нового сервера id={new_id}')

            
                except Exception as _e:

            
                    print(f'[auto-sync] failed to start on POST: {_e}')

            
            return jsonify({'success': True, 'message': 'Сервер добавлен', 'id': new_id, 'sync_started': sync_started})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500

@app.route('/admin-api/servers/<server_id>', methods=['PUT', 'DELETE'])
@require_perm("manage_servers")
def server_edit(server_id):
    """Обновить или удалить сервер"""
    try:
        if request.method == 'PUT':
            data = request.get_json()
            update_data = {}
            allowed_fields = ['code', 'country_name', 'country_flag', 'country_code',
                            'panel_url', 'panel_login', 'panel_password', 'inbound_id',
                            'server_ip', 'server_port', 'public_key', 'short_id',
                            'sni', 'flow', 'fingerprint', 'is_active', 'sort_order', 'api_token']
            for field in allowed_fields:
                if field not in data:
                    continue
                # panel_password/api_token приходят с фронта пустой строкой, когда админ
                # не трогал поле (GET /admin-api/servers отдаёт их замаскированными —
                # см. _mask_server_secrets). Пустое значение значит "не менять", а не "очистить".
                if field in ('panel_password', 'api_token') and not data[field]:
                    continue
                update_data[field] = data[field]
            if 'panel_password' in update_data:
                update_data['panel_password'] = encrypt_panel_password(update_data['panel_password'])
            update_data['updated_at'] = datetime.utcnow().isoformat()

            # === AUTO-SYNC ON ENABLE ===

            need_sync = False

            try:

                if data.get('is_active'):

                    cur = sb.table('servers').select('is_active').eq('id', server_id).limit(1).execute()

                    was_active = bool(cur.data[0].get('is_active')) if cur.data else False

                    if not was_active:

                        need_sync = True

            except Exception:

                pass

            sb.table('servers').update(update_data).eq('id', server_id).execute()

            if need_sync:

                try:

                    srv = get_server_by_id(int(server_id))

                    if srv:

                        threading.Thread(

                            target=backfill_server_clients,

                            args=(srv,),

                            daemon=True,

                        ).start()

                        print(f'[auto-sync] backfill стартовал после активации сервера id={server_id}')

                except Exception as _e:

                    print(f'[auto-sync] failed to start on PUT: {_e}')

            return jsonify({'success': True, 'message': 'Сервер обновлён', 'sync_started': need_sync})
        
        if request.method == 'DELETE':
            sb.table('servers').delete().eq('id', server_id).execute()
            return jsonify({"success": True, "message": "Сервер удалён"})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500
# =================================================================

def _client_port_tls(host, port, sni=None, timeout=6):
    """TLS до адреса, который видит клиент (релейный порт). Панель может быть жива,
    пока этот порт молчит."""
    import socket
    import ssl
    import time as _t
    t0 = _t.time()
    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with socket.create_connection((host, int(port)), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=(sni or host)) as ssock:
                ssock.version()
        return True, int((_t.time() - t0) * 1000), None
    except Exception as e:
        return False, int((_t.time() - t0) * 1000), str(e)[:160]


@app.route('/admin-api/servers/<server_id>/test', methods=['POST'])
@require_perm("view_servers")
def server_test(server_id):
    """Панель 3X-UI и TLS на клиентском порту. В базу пишется общий статус."""
    import time as _t
    try:
        srv_resp = sb.table("servers").select("*").eq("id", server_id).limit(1).execute()
        if not srv_resp.data:
            return jsonify({"success": False, "error": "server not found"}), 404
        server = srv_resp.data[0]
        start = _t.time()
        try:
            session, _ = xui_session(server)
            elapsed_ms = int((_t.time() - start) * 1000)
            panel_ok = True
            panel_err = None
        except Exception as e:
            elapsed_ms = int((_t.time() - start) * 1000)
            panel_ok = False
            panel_err = str(e)[:160]
        tls_ok, tls_ms, tls_err = _client_port_tls(
            server.get("server_ip"), server.get("server_port") or 443, server.get("sni")
        )
        if panel_ok and tls_ok:
            status = "up"
            error = None
            elapsed_ms = tls_ms or elapsed_ms
        else:
            status = "down"
            parts = []
            if not tls_ok:
                parts.append(f"порт клиента: {tls_err or 'нет TLS'}")
            if not panel_ok:
                parts.append(f"панель: {panel_err or 'не отвечает'}")
            error = "; ".join(parts)
        try:
            sb.table("servers").update({
                "last_check_at": datetime.utcnow().isoformat(),
                "last_check_status": status,
                "last_check_response_ms": elapsed_ms,
            }).eq("id", server_id).execute()
        except Exception:
            pass
        return jsonify({
            "success": status == "up",
            "status": status,
            "response_ms": elapsed_ms,
            "error": error,
        })
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/servers/encrypt_passwords', methods=['POST'])
@require_superadmin
def encrypt_server_passwords():
    """Зашифровать незашифрованные пароли серверов в БД. Только суперадмин. (П.6)"""
    try:
        if not _fernet:
            return jsonify({"success": False, "error": "PANEL_ENCRYPTION_KEY не задан в .env"}), 400
        servers_r = sb.table("servers").select("id,panel_password").execute()
        migrated = 0
        for s in (servers_r.data or []):
            pw = s.get("panel_password") or ""
            if pw and not pw.startswith('gAAAAA'):
                enc = encrypt_panel_password(pw)
                sb.table("servers").update({"panel_password": enc}).eq("id", s["id"]).execute()
                migrated += 1
        return jsonify({"success": True, "migrated": migrated})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/servers/<server_id>/clients', methods=['GET'])
@require_perm("view_servers")
def server_clients(server_id):
    """Получить список клиентов с конкретного сервера (из 3X-UI API)."""
    try:
        srv_resp = sb.table("servers").select("*").eq("id", server_id).limit(1).execute()
        if not srv_resp.data:
            return jsonify({"success": False, "error": "server not found"}), 404
        server = srv_resp.data[0]
        session, _ = xui_session(server)
        url = server["panel_url"].rstrip("/")
        r = session.get(f"{url}/xui/API/inbounds/list", timeout=10)
        data = r.json()
        clients = []
        for inbound in data.get("obj", []):
            if int(inbound.get("id", 0)) != int(server["inbound_id"]):
                continue
            settings_raw = inbound.get("settings", "{}")
            settings = settings_raw if isinstance(settings_raw, dict) else json.loads(settings_raw)
            for c in settings.get("clients", []):
                clients.append({
                    "uuid": c.get("id"),
                    "email": c.get("email"),
                    "limit_ip": c.get("limitIp"),
                    "expiry_ms": c.get("expiryTime"),
                    "expiry_human": (datetime.fromtimestamp(c["expiryTime"] / 1000).isoformat() if c.get("expiryTime") else None),
                    "enable": c.get("enable", True),
                })
        return jsonify({"success": True, "clients": clients, "total": len(clients)})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/servers/<server_id>/stats', methods=['GET'])
@require_perm("view_servers")
def server_stats(server_id):
    """Сколько активных подписок ссылается на этот сервер (по факту все, т.к. multi-server)."""
    try:
        srv_resp = sb.table("servers").select("*").eq("id", server_id).limit(1).execute()
        if not srv_resp.data:
            return jsonify({"success": False, "error": "server not found"}), 404
        # Живые подписки (срок не вышел), не просто status=active
        active = sb.table("subscriptions").select("status,expires_at").eq("status", "active").execute()
        now_live = datetime.utcnow()
        total_active = sum(1 for s in (active.data or []) if subscription_is_live(s, now_live))
        return jsonify({
            "success": True,
            "active_subscriptions": total_active,
        })
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


def healthcheck_loop():
    """Фоновая проверка всех активных серверов каждые 5 минут."""
    import time as _t
    while True:
        try:
            servers = get_active_servers()
            for s in servers:
                start = _t.time()
                try:
                    xui_session(s)
                    elapsed_ms = int((_t.time() - start) * 1000)
                    status = "up"
                except Exception:
                    elapsed_ms = int((_t.time() - start) * 1000)
                    status = "down"
                try:
                    sb.table("servers").update({
                        "last_check_at": datetime.utcnow().isoformat(),
                        "last_check_status": status,
                        "last_check_response_ms": elapsed_ms,
                    }).eq("id", s["id"]).execute()
                except Exception:
                    pass
        except Exception as e:
            print(f"healthcheck_loop error: {e}")
        _t.sleep(300)


@app.route('/admin-api/grant', methods=['POST', 'OPTIONS'])
def grant():
    if request.method == 'OPTIONS':
        return make_response('', 204)
    if not has_permission(getattr(request, 'admin_tg_id', None), 'edit_users'):
        return jsonify({"success": False, "error": "forbidden", "required_permission": "edit_users"}), 403
    try:
        data = request.get_json() or {}
        uid = int(data['user_id'])
        # Текущее кол-во устройств (если set_devices не передан — оставляем как есть)
        cur_r = sb.table("subscriptions").select("devices").eq("user_id", uid).eq("status", "active").limit(1).execute()
        cur_devices = cur_r.data[0].get("devices", 1) if cur_r.data else 1
        devices = int(data.get("set_devices") or cur_devices)
        days = int(data.get("extend_days") or 0)
        result = issue_subscription(uid, devices, days)
        if result.get("success"):
            result["devices"] = devices
            return jsonify(result)
        return jsonify({"success": False, "error": result.get("error", "unknown")})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)})


@app.route('/admin-api/revoke/<int:sub_id>', methods=['POST', 'OPTIONS'])
@require_perm("edit_users")
def revoke_subscription(sub_id):
    """Отозвать подписку: деактивировать клиента на всех 3X-UI серверах + обновить БД."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        sub_r = sb.table("subscriptions").select("*").eq("id", sub_id).limit(1).execute()
        if not sub_r.data:
            return jsonify({"success": False, "error": "subscription not found"}), 404
        sub = sub_r.data[0]
        client_uuid = sub.get("sub_url", "").split("/sub/")[-1] if "/sub/" in sub.get("sub_url", "") else None
        errors = []
        if client_uuid:
            servers = get_active_servers()
            for server in servers:
                try:
                    xui_disable_client_on_server(server, client_uuid, enable=False)
                except Exception as e:
                    errors.append(f"{server.get('code')}: {e}")
        sb.table("subscriptions").update({"status": "inactive"}).eq("id", sub_id).execute()
        return jsonify({"success": True, "sub_id": sub_id, "client_uuid": client_uuid, "server_errors": errors})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/notify_user', methods=['POST', 'OPTIONS'])
@require_perm("edit_users")
def admin_notify_user_endpoint():
    """Отправить сообщение пользователю от имени бота."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        data = request.get_json() or {}
        uid = int(data.get("user_id") or 0)
        text = (data.get("text") or "").strip()
        if not uid or not text:
            return jsonify({"success": False, "error": "user_id and text required"}), 400
        ok = notify_user(uid, text)
        return jsonify({"success": ok})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


def _parse_expiry_dt(exp_raw):
    """Дата из подписки. В базе иногда склеено «2026-05-2717:44:13» без разделителя."""
    if not exp_raw:
        return datetime.utcnow() + timedelta(days=30)
    s = str(exp_raw).strip().replace("Z", "")
    s = s.split("+")[0].strip()
    if len(s) > 10 and s[10] in " T":
        s = s[:10] + "T" + s[11:]
    elif len(s) > 10 and s[10].isdigit():
        s = s[:10] + "T" + s[10:]
    date_part, sep, time_part = s.partition("T")
    y, m, d = (int(x) for x in date_part.split("-"))
    if not sep or not time_part:
        return datetime(y, m, d)
    hh, mm, ss = (int(x) for x in time_part.split(".")[0].split(":"))
    return datetime(y, m, d, hh, mm, ss)


def _subscription_is_live(row, now=None) -> bool:
    """Действующая подписка: статус active и срок ещё не вышел."""
    if not row or row.get("status") != "active" or not row.get("expires_at"):
        return False
    now = now or datetime.utcnow()
    try:
        return _parse_expiry_dt(row.get("expires_at")) > now
    except Exception:
        return False


def _uuid_from_sub(row) -> str:
    url = (row or {}).get("sub_url") or ""
    return url.split("/sub/")[-1].strip() if "/sub/" in url else ""


def _uid_from_client_email(email):
    text = str(email or "")
    if not text.startswith("user_"):
        return None
    head = text[5:].split("_", 1)[0]
    return int(head) if head.isdigit() else None


def _non_live_enabled_copies(clients, live_uuids):
    """Включённые копии, чей UUID не принадлежит действующей подписке."""
    live = set(live_uuids or [])
    return [
        c for c in (clients or [])
        if c.get("id") and c.get("id") not in live and c.get("enable", True) is not False
    ]


def _disable_non_live_copies(session, server, copies):
    """Гасит переданные копии. На новых панелях один UUID записан несколько раз,
    поэтому выключение идёт по email каждой копии."""
    from urllib.parse import quote
    url = server["panel_url"].rstrip("/")
    iid = int(server["inbound_id"])
    turned = 0
    failed_uuids = []
    by_uuid = {}
    for copy in copies:
        by_uuid.setdefault(copy.get("id"), []).append(copy)
    for cid, group in by_uuid.items():
        pending = []
        for copy in group:
            email = copy.get("email")
            if not email:
                pending.append(copy)
                continue
            try:
                r = session.post(
                    f"{url}/panel/api/clients/update/{quote(email, safe='')}",
                    json={"enable": False},
                    timeout=15,
                )
                ok = r.status_code == 200 and (r.json() or {}).get("success", True) is not False
            except Exception:
                ok = False
            if ok:
                turned += 1
            else:
                pending.append(copy)
        if not pending:
            continue
        target = dict(group[0])
        target["enable"] = False
        payload = {"id": iid, "settings": json.dumps({"clients": [target]})}
        try:
            r = session.post(f"{url}/panel/api/inbounds/updateClient/{cid}", json=payload, timeout=15)
            if r.status_code == 200 and (r.json() or {}).get("success", True) is not False:
                turned += len(pending)
            else:
                failed_uuids.append(cid)
        except Exception:
            failed_uuids.append(cid)
    return turned, failed_uuids


def _pick_clients_to_keep(clients, live_uuids):
    """По одной включённой записи на каждый UUID действующей подписки.
    Остальные копии и чужие UUID в список не входят."""
    live = set(live_uuids or [])
    best = {}
    for client in clients or []:
        cid = client.get("id")
        if cid not in live:
            continue
        prev = best.get(cid)
        prev_on = bool(prev) and prev.get("enable", True) is not False
        cur_on = client.get("enable", True) is not False
        if prev is None or (cur_on and not prev_on):
            best[cid] = client
    kept = []
    for client in best.values():
        row = dict(client)
        row["enable"] = True
        kept.append(row)
    return kept


def _live_client_uuids():
    """UUID подписок, которым доступ положен прямо сейчас."""
    now = datetime.utcnow()
    uuids = set()
    for row in _load_subscription_rows():
        if not _subscription_is_live(row, now):
            continue
        uuid = _uuid_from_sub(row)
        if uuid:
            uuids.add(uuid)
    return uuids


def retain_live_clients_on_server(server, live_uuids, apply=False):
    """Оставляет на панели только клиентов с действующей подпиской, по одной копии.
    Пустой список действующих подписок панель не трогает."""
    name = server.get("country_name") or server.get("code") or "?"
    if not live_uuids:
        return {"server": name, "error": "нет действующих подписок, панель не трогаю"}
    session, server = xui_session(server)
    url = server["panel_url"].rstrip("/")
    iid = int(server["inbound_id"])
    clients, err = _fetch_panel_clients(server, session)
    if err:
        return {"server": name, "error": err}
    clients = clients or []
    kept = _pick_clients_to_keep(clients, live_uuids)
    present_live = {c.get("id") for c in clients if c.get("id") in live_uuids}
    kept_ids = {c.get("id") for c in kept}
    if present_live - kept_ids:
        return {"server": name, "error": "фильтр потерял действующего клиента"}
    if clients and not kept:
        return {"server": name, "error": "после фильтра не осталось клиентов", "before_rows": len(clients)}
    result = {
        "server": name,
        "before_rows": len(clients),
        "before_unique": len({c.get("id") for c in clients if c.get("id")}),
        "keep": len(kept),
        "remove_rows": len(clients) - len(kept),
    }
    if not apply or result["remove_rows"] == 0:
        result["applied"] = False
        return result
    # Новые панели не подхватывают clients из записи всего inbound и могут
    # вернуть старый список поверх удалений. Лишние записи снимаем по email.
    from urllib.parse import quote
    keep_emails = {c.get("email") for c in kept if c.get("email")}
    leftovers = [
        c for c in clients
        if c.get("email") and (c.get("id") not in live_uuids or c.get("email") not in keep_emails)
    ]
    deleted = 0
    for client in leftovers:
        email = quote(client["email"], safe="")
        try:
            resp = session.post(f"{url}/panel/api/clients/del/{email}", timeout=15)
            ok_del = resp.status_code == 200 and (resp.json() or {}).get("success")
        except Exception:
            ok_del = False
        if ok_del:
            deleted += 1
        else:
            result["delete_errors"] = result.get("delete_errors", 0) + 1
    fresh, read_err = _fetch_panel_clients(server, session)
    if read_err:
        result["error"] = read_err
        return result
    fresh_ids = {c.get("id") for c in (fresh or []) if c.get("id")}
    extra_left = [i for i in fresh_ids if i not in live_uuids]
    if extra_left and result.get("before_rows") == result.get("before_unique"):
        loaded, load_err = _load_inbound(server)
        if load_err:
            result["error"] = load_err
            return result
        session, url, iid, obj = loaded
        settings_raw = obj.get("settings", "{}")
        settings = json.loads(settings_raw) if isinstance(settings_raw, str) else (settings_raw or {})
        settings["clients"] = kept
        obj["settings"] = json.dumps(settings)
        ok, msg = _save_inbound(server, session, url, iid, obj)
        if not ok:
            result["error"] = msg
            return result
        fresh, read_err = _fetch_panel_clients(server)
        if read_err:
            result["error"] = read_err
            return result
        fresh_ids = {c.get("id") for c in (fresh or []) if c.get("id")}
        extra_left = [i for i in fresh_ids if i not in live_uuids]
    result["after_unique"] = len(fresh_ids)
    result["after_rows"] = len(fresh or [])
    result["extra_left"] = len(extra_left)
    result["live_missing"] = len([i for i in present_live if i not in fresh_ids])
    result["deleted_by_email"] = deleted
    result["applied"] = True
    return result


def _client_copies(clients, client_uuid):
    return [c for c in clients or [] if c.get("id") == client_uuid]


def _client_is_enabled(clients, client_uuid) -> bool:
    """Включён, если включена хотя бы одна копия. На новых панелях один UUID
    бывает записан несколько раз, и первая копия уже может быть выключена."""
    return any(c.get("enable", True) is not False for c in _client_copies(clients, client_uuid))


def _set_client_enabled(server, client_uuid, enabled=True):
    """Включает или выключает клиента. Успех только если повторное чтение это подтверждает.
    Выключение гасит каждую копию с этим UUID. Если копий нет — тоже успех."""
    session, server = xui_session(server)
    clients, err = _fetch_panel_clients(server, session)
    if err:
        return False, err
    copies = _client_copies(clients, client_uuid)
    if not copies:
        if not enabled:
            return True, None
        return False, "клиента нет на панели"
    if not enabled and not _client_is_enabled(clients, client_uuid):
        return True, None
    url = server["panel_url"].rstrip("/")
    iid = int(server["inbound_id"])
    targets = copies if not enabled else copies[:1]
    for target in targets:
        if not enabled and target.get("enable", True) is False:
            continue
        email = target.get("email")
        if email:
            try:
                session.post(
                    f"{url}/panel/api/clients/update/{email}",
                    json={"enable": bool(enabled)},
                    timeout=15,
                )
            except Exception:
                pass
    target = dict(copies[0])
    target["enable"] = bool(enabled)
    payload = {"id": iid, "settings": json.dumps({"clients": [target]})}
    try:
        r = session.post(f"{url}/panel/api/inbounds/updateClient/{client_uuid}", json=payload, timeout=15)
        if r.status_code == 404 and target.get("email"):
            r = session.post(
                f"{url}/panel/api/clients/update/{target['email']}",
                json={"enable": bool(enabled)},
                timeout=15,
            )
    except Exception as e:
        return False, str(e)[:120]
    fresh, read_err = _fetch_panel_clients(server)
    if read_err:
        return False, read_err
    turned = _client_is_enabled(fresh, client_uuid)
    if bool(enabled):
        return (True, None) if turned else (False, "панель не включила клиента")
    return (True, None) if not turned else (False, "панель не выключила клиента")


def _enable_client_on_panel(server, client_uuid):
    return _set_client_enabled(server, client_uuid, True)


def _clients_from_panel_body(data, inbound_id: int):
    """Достаёт клиентов inbound из ответа get или list. None — этого inbound в ответе нет."""
    if not isinstance(data, dict):
        return None
    obj = data.get("obj")
    if isinstance(obj, dict):
        inbounds = [obj]
    elif isinstance(obj, list):
        inbounds = [
            ib for ib in obj
            if isinstance(ib, dict) and int(ib.get("id") or 0) == int(inbound_id)
        ]
    else:
        return None
    for inb in inbounds:
        if isinstance(obj, dict) and int(inb.get("id") or 0) not in (0, int(inbound_id)):
            continue
        st = inb.get("settings")
        if isinstance(st, str):
            st = json.loads(st) if st.strip() else {}
        elif not isinstance(st, dict):
            st = {}
        return st.get("clients") or []
    return None


def _fetch_panel_clients(server, session=None):
    """Читает клиентов панели. Новые 3X-UI больше не отдают /xui/API/inbounds/list:
    пустой 404 ломает json() с «Expecting value: line 1 column 1»."""
    if session is None:
        session, server = xui_session(server)
    url = server["panel_url"].rstrip("/")
    iid = int(server["inbound_id"])
    last = "панель не ответила"
    for path in (f"/panel/api/inbounds/get/{iid}", "/panel/api/inbounds/list"):
        try:
            r = session.get(f"{url}{path}", timeout=12)
        except Exception as e:
            last = str(e)[:120]
            continue
        text = r.text or ""
        if r.status_code != 200 or not text.strip():
            last = f"HTTP {r.status_code}, пустой ответ"
            continue
        try:
            data = r.json()
        except Exception:
            last = f"HTTP {r.status_code}, не JSON"
            continue
        clients = _clients_from_panel_body(data, iid)
        if clients is not None:
            return clients, None
        last = "inbound не найден"
    return None, last


def _problems_for_subscription(client_uuid, server_states, expired: bool):
    """Сверяет UUID с уже скачанными списками клиентов. Панель с ошибкой сюда не входит:
    её сбой общий, а не проблема конкретного человека."""
    problems = []
    if expired:
        problems.append({"kind": "expired", "server_id": None, "server_name": None, "text": "Подписка просрочена"})
    if not client_uuid:
        problems.append({"kind": "no_uuid", "server_id": None, "server_name": None, "text": "В подписке нет UUID"})
        return problems
    for state in server_states:
        if state.get("error"):
            continue
        enabled = state["clients"].get(client_uuid)
        if enabled is None:
            problems.append({
                "kind": "missing",
                "server_id": state["id"],
                "server_name": state["name"],
                "text": "Клиент не найден",
            })
        elif enabled is False:
            problems.append({
                "kind": "disabled",
                "server_id": state["id"],
                "server_name": state["name"],
                "text": "Клиент отключён",
            })
    return problems


def _audit_reason(row, now) -> str:
    """Почему включённый клиент не должен иметь доступ."""
    if not row:
        return "На панели включён клиент, подписки с этим UUID нет"
    exp = None
    try:
        if row.get("expires_at"):
            exp = _parse_expiry_dt(row.get("expires_at"))
    except Exception:
        exp = None
    when = exp.strftime("%d.%m.%Y") if exp else "не читается"
    if row.get("status") == "active" and exp and exp <= now:
        return f"Срок вышел {when}, в базе подписка всё ещё активна"
    if row.get("status") == "active":
        return "Подписка числится активной, но срок не читается"
    return f"Подписка закрыта, срок был {when}, клиент на панели всё ещё включён"


def _load_subscription_rows():
    rows = []
    start = 0
    page = 1000
    while True:
        chunk = (sb.table("subscriptions").select("id,user_id,sub_url,expires_at,status")
                 .range(start, start + page - 1).execute().data or [])
        rows.extend(chunk)
        if len(chunk) < page:
            break
        start += page
    return rows


def _audit_all_active():
    """Две разные проверки.

    Действующая подписка (статус active и срок впереди) — клиент должен быть включён
    на каждом сервере. Если его нет, это чинится.

    Все остальные включённые клиенты и незакрытые просроченные записи — лишний доступ.
    Их чинить нельзя, их надо выключать.
    """
    now = datetime.utcnow()
    subs = _load_subscription_rows()
    by_uuid = {}
    live_by_user = {}
    for row in subs:
        uuid = _uuid_from_sub(row)
        if uuid:
            prev = by_uuid.get(uuid)
            if prev is None or _subscription_is_live(row, now) or (
                not _subscription_is_live(prev, now)
                and (row.get("expires_at") or "") > (prev.get("expires_at") or "")
            ):
                by_uuid[uuid] = row
        if _subscription_is_live(row, now):
            prev_live = live_by_user.get(row.get("user_id"))
            if prev_live is None or (row.get("expires_at") or "") > (prev_live.get("expires_at") or ""):
                live_by_user[row["user_id"]] = row

    server_states = []
    enabled_where = {}
    email_of = {}
    for server in get_active_servers():
        clients, err = _fetch_panel_clients(server)
        index = {}
        if not err:
            for client in clients or []:
                cid = client.get("id")
                if not cid:
                    continue
                on = client.get("enable", True) is not False
                index[cid] = on or index.get(cid, False)
                if index[cid]:
                    places = enabled_where.setdefault(cid, [])
                    sid = server.get("id")
                    if not any(p["id"] == sid for p in places):
                        places.append({
                            "id": sid,
                            "name": server.get("country_name") or server.get("code"),
                        })
                    if client.get("email"):
                        email_of.setdefault(cid, client.get("email"))
        server_states.append({
            "id": server.get("id"),
            "name": server.get("country_name") or server.get("code"),
            "code": server.get("code"),
            "error": err,
            "clients": index,
            "client_count": len(index),
        })

    live_uuids = {u for u in (_uuid_from_sub(s) for s in live_by_user.values()) if u}
    gaps = []
    for uid, sub in live_by_user.items():
        problems = _problems_for_subscription(_uuid_from_sub(sub), server_states, False)
        if problems:
            gaps.append({"user_id": uid, "problems": problems})

    unjustified = {}

    def _bucket(uid, uuid, reason):
        key = uid if uid else f"uuid:{uuid}"
        bucket = unjustified.get(key)
        if bucket is None:
            bucket = {"user_id": uid, "client_uuid": uuid, "reason": reason, "problems": []}
            unjustified[key] = bucket
        return bucket

    for uuid, places in enabled_where.items():
        if uuid in live_uuids:
            continue
        owner = by_uuid.get(uuid)
        uid = owner.get("user_id") if owner else _uid_from_client_email(email_of.get(uuid))
        reason = _audit_reason(owner, now)
        bucket = _bucket(uid, uuid, reason)
        for place in places:
            bucket["problems"].append({
                "kind": "still_enabled",
                "server_id": place["id"],
                "server_name": place["name"],
                "text": "Клиент включён",
            })

    for row in subs:
        if row.get("status") != "active" or _subscription_is_live(row, now):
            continue
        uid = row.get("user_id")
        if uid in live_by_user:
            continue
        uuid = _uuid_from_sub(row)
        bucket = _bucket(uid, uuid, _audit_reason(row, now))
        if not any(p.get("kind") == "db_open" for p in bucket["problems"]):
            bucket["problems"].insert(0, {
                "kind": "db_open",
                "server_id": None,
                "server_name": "База",
                "text": bucket["reason"],
            })

    uids = [u for u in {*(g["user_id"] for g in gaps), *(b["user_id"] for b in unjustified.values() if b["user_id"])}]
    briefs = {}
    for i in range(0, len(uids), 200):
        chunk_ids = uids[i:i + 200]
        if not chunk_ids:
            continue
        rows = (sb.table("users").select("user_id,username,first_name,last_name")
                .in_("user_id", chunk_ids).execute().data or [])
        for user in rows:
            briefs[user["user_id"]] = user

    def _with_name(item):
        user = briefs.get(item.get("user_id")) or {}
        item["username"] = user.get("username")
        item["first_name"] = user.get("first_name")
        item["last_name"] = user.get("last_name")
        return item

    gap_users = [_with_name(row) for row in gaps]
    extra_users = [_with_name(row) for row in unjustified.values() if row["problems"]]
    gap_users.sort(key=lambda row: (-len(row["problems"]), row["user_id"] or 0))
    extra_users.sort(key=lambda row: (-len(row["problems"]), row["user_id"] or 0))
    panels = [
        {"id": s["id"], "name": s["name"], "code": s["code"], "error": s["error"], "clients": s["client_count"]}
        for s in server_states
    ]
    return {
        "checked": len(live_by_user),
        "with_problems": len(gap_users),
        "unjustified_count": len(extra_users),
        "panels": panels,
        "gaps": gap_users,
        "unjustified": extra_users,
        "users": gap_users,
        "ts": now.isoformat() + "Z",
    }


@app.route('/admin-api/user_audit_all', methods=['GET', 'OPTIONS'])
@require_perm("view_users")
def user_audit_all():
    """Действующие подписки с дырами на серверах и клиенты, которым доступ уже не положен."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        return jsonify({"success": True, **_audit_all_active()})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


def _build_audit_report(uid):
    """Полная диагностика пользователя. Возвращает словарь report."""
    import requests as _req
    from concurrent.futures import ThreadPoolExecutor, as_completed
    now = datetime.utcnow()

    user_r = sb.table("users").select("*").eq("user_id", uid).limit(1).execute()
    if not user_r.data:
        raise ValueError("user not found")
    user = user_r.data[0]

    # Все подписки (история)
    all_subs_r = sb.table("subscriptions").select("*").eq("user_id", uid).order("created_at", desc=True).execute()
    all_subs = all_subs_r.data or []
    active_sub = next((s for s in all_subs if s.get("status") == "active"), None)

    # Устройства
    devs_r = sb.table("user_devices").select("*").eq("user_id", uid).order("last_seen", desc=True).execute()
    devices = devs_r.data or []

    # Платежи
    pays_r = sb.table("payments").select("*").eq("user_id", uid).order("created_at", desc=True).limit(20).execute()
    payments = pays_r.data or []

    # Рефералы
    refs_r = sb.table("referrals").select("referred_id").eq("referrer_id", uid).execute()
    referred_count = len(refs_r.data or [])

    ref_r = sb.table("referrals").select("referrer_id").eq("referred_id", uid).limit(1).execute()
    referrer = None
    if ref_r.data:
        ref_uid = ref_r.data[0]["referrer_id"]
        ref_user_r = sb.table("users").select("user_id,first_name,last_name,username").eq("user_id", ref_uid).limit(1).execute()
        if ref_user_r.data:
            referrer = ref_user_r.data[0]

    live = _subscription_is_live(active_sub, now)
    client_uuid = _uuid_from_sub(active_sub) if active_sub else ""
    if not client_uuid:
        client_uuid = (user.get("client_uuid") or "").strip()
    if not client_uuid and all_subs:
        client_uuid = _uuid_from_sub(all_subs[0])

    def _check_server(server):
        code = server.get("code", "?")
        name = server.get("country_name", code)
        check = {
            "server_id": server.get("id"),
            "server_name": name,
            "code": code,
            "country_flag": server.get("country_flag"),
            "found": False, "enabled": None,
            "expiry": None, "expiry_ms": 0, "expiry_human": None,
            "response_ms": 0, "error": None,
        }
        if not client_uuid:
            check["error"] = "нет client_uuid"
            return check
        try:
            t0 = datetime.utcnow()
            clients, err = _fetch_panel_clients(server)
            check["response_ms"] = int((datetime.utcnow() - t0).total_seconds() * 1000)
            if err:
                check["error"] = err[:100]
                return check
            for c in clients or []:
                if c.get("id") == client_uuid:
                    check["found"] = True
                    check["enabled"] = c.get("enable", True)
                    exp_ms = c.get("expiryTime", 0)
                    check["expiry_ms"] = exp_ms or 0
                    if exp_ms:
                        exp_dt = datetime.fromtimestamp(exp_ms / 1000)
                        check["expiry"] = exp_dt.isoformat()
                        check["expiry_human"] = "до " + exp_dt.strftime("%d.%m.%Y")
                    break
        except Exception as e:
            check["error"] = str(e)[:100]
        return check

    # Параллельная проверка серверов
    active_servers = get_active_servers()
    server_checks = []
    if active_servers:
        with ThreadPoolExecutor(max_workers=min(len(active_servers), 6)) as pool:
            futures = {pool.submit(_check_server, srv): srv for srv in active_servers}
            for fut in as_completed(futures):
                server_checks.append(fut.result())
        server_checks.sort(key=lambda c: c.get("server_id") or 0)

    # Проверка sub_url
    sub_url_check = None
    if active_sub and active_sub.get("sub_url"):
        sub_url = active_sub["sub_url"]
        try:
            t0 = datetime.utcnow()
            r = _req.get(sub_url, timeout=10, allow_redirects=True,
                         headers={"X-Audit-Internal": "1"})
            ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
            valid_json = (r.status_code == 200)
            note = "Лимит устройств достигнут" if r.status_code == 403 else None
            sub_url_check = {"url": sub_url, "status_code": r.status_code, "response_ms": ms, "valid_json": valid_json, "note": note}
        except Exception as e:
            sub_url_check = {"url": sub_url, "status_code": None, "response_ms": None, "valid_json": False, "error": _err(e)[:80]}

    still_on = [
        c["code"] for c in server_checks
        if c.get("found") and c.get("enabled") is not False and not c.get("error")
    ]
    issues = []
    if not live:
        if still_on:
            issues.append("Клиент всё ещё включён на серверах: " + ", ".join(still_on))
        if active_sub:
            issues.append("Срок подписки вышел, а запись в базе всё ещё активна")
    else:
        found_anywhere = any(c.get("found") for c in server_checks)
        if not found_anywhere and server_checks:
            issues.append("Клиент не найден ни на одном сервере")
        else:
            disabled = [c["code"] for c in server_checks if c.get("found") and c.get("enabled") is False]
            if disabled:
                issues.append(f"Клиент отключён на серверах: {', '.join(disabled)}")
            errors = [c["code"] for c in server_checks if c.get("error") and not c.get("found")]
            if errors:
                issues.append(f"Ошибка проверки серверов: {', '.join(errors)}")
        if sub_url_check and sub_url_check.get("status_code") not in (200, None) and not sub_url_check.get("valid_json"):
            issues.append(f"sub_url вернул HTTP {sub_url_check.get('status_code', '?')}")
        elif sub_url_check and sub_url_check.get("error"):
            issues.append(f"sub_url недоступен: {sub_url_check['error'][:60]}")
        try:
            exp = _parse_expiry_dt(active_sub.get("expires_at"))
            days_left = (exp - now).days
            if 0 <= days_left <= 3:
                issues.append(f"Подписка истекает через {days_left} дн.")
        except Exception:
            pass

    score = "ok" if not issues else ("warn" if len(issues) == 1 else "error")

    return {
        "uid": uid,
        "user": user,
        "active_sub": active_sub,
        "server_checks": server_checks,
        "sub_url_check": sub_url_check,
        "devices": devices,
        "payments": payments,
        "subscriptions": all_subs,
        "referred_count": referred_count,
        "referrer": referrer,
        "score": score,
        "issues": issues,
        "subscription_live": live,
        "can_cut": (not live) and bool(still_on or active_sub),
        "ts": now.isoformat() + "Z",
    }


@app.route('/admin-api/user_audit/<int:uid>', methods=['GET', 'OPTIONS'])
@require_perm("view_users")
def user_audit(uid):
    """Полная диагностика пользователя."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        report = _build_audit_report(uid)
        return jsonify({"success": True, "report": report})
    except ValueError as e:
        return jsonify({"success": False, "error": _err(e)}), 404
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


def _cut_unjustified_access(uid=None, only_uuid=None):
    """Выключает клиентов без действующей подписки и закрывает просроченные записи.
    UUID действующей подписки не трогает."""
    now = datetime.utcnow()
    live_uuids = set()
    stale_ids = []
    uuids = set()
    if only_uuid:
        uuids.add(only_uuid.strip())
    if uid:
        rows = sb.table("subscriptions").select("id,user_id,sub_url,expires_at,status").eq("user_id", uid).execute().data or []
        user_rows = sb.table("users").select("client_uuid").eq("user_id", uid).limit(1).execute().data or []
        if user_rows and user_rows[0].get("client_uuid"):
            uuids.add(user_rows[0]["client_uuid"])
        for row in rows:
            uuid = _uuid_from_sub(row)
            if uuid:
                uuids.add(uuid)
            if _subscription_is_live(row, now) and uuid:
                live_uuids.add(uuid)
            elif row.get("status") == "active":
                stale_ids.append(row["id"])
    to_disable = [u for u in uuids if u and u not in live_uuids]
    if only_uuid and only_uuid.strip() in live_uuids:
        return False, "Этот UUID принадлежит действующей подписке, отключать его нельзя", False
    turned_off = 0
    failed = []
    for server in get_active_servers():
        name = server.get("country_name") or server.get("code") or "?"
        clients, err = _fetch_panel_clients(server)
        if err:
            failed.append(f"{name}: {err}")
            continue
        for uuid in to_disable:
            if not _client_is_enabled(clients, uuid):
                continue
            ok, why = _set_client_enabled(server, uuid, False)
            if ok:
                turned_off += 1
            else:
                failed.append(f"{name}: {why}")
    closed = 0
    for sub_id in stale_ids:
        sb.table("subscriptions").update({"status": "inactive"}).eq("id", sub_id).execute()
        closed += 1
    if failed and turned_off == 0 and closed == 0:
        return False, failed[0][:180], False
    parts = []
    if turned_off:
        parts.append(f"выключено на серверах: {turned_off}")
    if closed:
        parts.append(f"закрыто просроченных подписок: {closed}")
    if live_uuids:
        parts.append("действующая подписка не тронута")
    if not parts:
        parts.append("лишнего доступа уже не было")
    if failed:
        parts.append("ошибки: " + "; ".join(failed)[:140])
    return True, ", ".join(parts), bool(turned_off or closed)


@app.route('/admin-api/user_cut_access', methods=['POST', 'OPTIONS'])
@require_perm("edit_users")
def user_cut_access():
    """Забрать VPN у того, кому он не положен: выключить клиента и закрыть просроченную подписку."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    data = request.get_json(silent=True) or {}
    uid = data.get("user_id")
    only_uuid = (data.get("client_uuid") or "").strip()
    try:
        uid = int(uid) if uid else None
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Некорректный user_id"}), 400
    if not uid and not only_uuid:
        return jsonify({"success": False, "error": "Нужен user_id или UUID клиента"}), 400
    try:
        ok, message, changed = _cut_unjustified_access(uid, only_uuid or None)
    except Exception as e:
        app.logger.exception("user_cut_access uid=%s", uid)
        return jsonify({"success": False, "error": "Не удалось отключить доступ. Подробности в журнале proxy."}), 500
    if not ok:
        return jsonify({"success": False, "error": message}), 400
    return jsonify({"success": True, "message": message, "changed": changed})


_cut_all_jobs = {}
_cut_all_lock = threading.Lock()


def _cut_all_unjustified(progress=None):
    """Выключает на всех панелях клиентов без действующей подписки и закрывает просроченные записи.
    UUID действующей подписки не трогает. Каждая панель читается один раз."""
    now = datetime.utcnow()
    subs = _load_subscription_rows()
    live_uuids = set()
    stale_ids = []
    for row in subs:
        if _subscription_is_live(row, now):
            uuid = _uuid_from_sub(row)
            if uuid:
                live_uuids.add(uuid)
        elif row.get("status") == "active":
            stale_ids.append(row["id"])

    servers = get_active_servers()
    turned_off = 0
    failed = []
    for index, server in enumerate(servers, start=1):
        name = server.get("country_name") or server.get("code") or "?"
        if progress:
            progress(f"{name} · {index}/{len(servers)}")
        try:
            session, server = xui_session(server)
            clients, err = _fetch_panel_clients(server, session)
        except Exception as e:
            failed.append(f"{name}: {e}")
            continue
        if err:
            failed.append(f"{name}: {err}")
            continue
        copies = _non_live_enabled_copies(clients, live_uuids)
        if not copies:
            continue
        turned, bad = _disable_non_live_copies(session, server, copies)
        turned_off += turned
        fresh, read_err = _fetch_panel_clients(server, session)
        if read_err:
            failed.append(f"{name}: не удалось перечитать панель")
            continue
        left = _non_live_enabled_copies(fresh, live_uuids)
        if left:
            failed.append(f"{name}: осталось включённых {len({c.get('id') for c in left})}")
        elif bad:
            failed.append(f"{name}: часть копий не выключилась")

    closed = 0
    for sub_id in stale_ids:
        sb.table("subscriptions").update({"status": "inactive"}).eq("id", sub_id).execute()
        closed += 1
    parts = []
    if turned_off:
        parts.append(f"выключено копий: {turned_off}")
    if closed:
        parts.append(f"закрыто просроченных подписок: {closed}")
    if not parts:
        parts.append("лишнего доступа уже не было")
    if failed:
        parts.append("ошибки: " + "; ".join(failed)[:180])
    return {
        "message": ", ".join(parts),
        "changed": bool(turned_off or closed),
        "turned_off": turned_off,
        "closed": closed,
        "failed": failed[:8],
    }


def _cut_all_job(job_id):
    def progress(text):
        with _cut_all_lock:
            job = _cut_all_jobs.get(job_id)
            if job and job.get("status") == "running":
                job["progress"] = text
    try:
        result = _cut_all_unjustified(progress)
        with _cut_all_lock:
            job = _cut_all_jobs.get(job_id)
            if job:
                job.update({"status": "done", **result})
    except Exception as e:
        app.logger.exception("user_cut_access_all")
        with _cut_all_lock:
            job = _cut_all_jobs.get(job_id)
            if job:
                job.update({"status": "error", "error": "Не удалось отключить список. Подробности в журнале proxy."})


@app.route('/admin-api/user_cut_access_all', methods=['POST', 'OPTIONS'])
@require_perm("edit_users")
def user_cut_access_all():
    """Отключить всех, кому VPN уже не положен. Действующие подписки не трогает."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    with _cut_all_lock:
        for job_id, job in _cut_all_jobs.items():
            if job.get("status") == "running":
                return jsonify({"success": True, "job_id": job_id, "status": "running"})
        job_id = uuid.uuid4().hex[:12]
        _cut_all_jobs[job_id] = {"status": "running", "progress": "Начинаем"}
        if len(_cut_all_jobs) > 20:
            for old in list(_cut_all_jobs)[:-20]:
                if _cut_all_jobs[old].get("status") != "running":
                    _cut_all_jobs.pop(old, None)
    threading.Thread(target=_cut_all_job, args=(job_id,), daemon=True).start()
    return jsonify({"success": True, "job_id": job_id, "status": "running"})


@app.route('/admin-api/user_cut_access_all/<job_id>', methods=['GET', 'OPTIONS'])
@require_perm("edit_users")
def user_cut_access_all_status(job_id):
    if request.method == 'OPTIONS':
        return make_response('', 204)
    with _cut_all_lock:
        job = dict(_cut_all_jobs.get(job_id) or {})
    if not job:
        return jsonify({"success": False, "error": "Задача не найдена"}), 404
    return jsonify({"success": True, **job})


@app.route('/admin-api/user_fix/<int:uid>/<int:srv_id>', methods=['POST', 'OPTIONS'])
@require_perm("edit_users")
def fix_user_on_server(uid, srv_id):
    """Восстановить клиента на конкретном сервере."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        rows = sb.table("subscriptions").select("*").eq("user_id", uid).eq("status", "active").execute().data or []
        sub = next((row for row in rows if _subscription_is_live(row)), None)
        if not sub:
            return jsonify({
                "success": False,
                "error": "Подписка не действует: срок вышел или она закрыта. Включать серверы такому пользователю нельзя.",
            }), 400
        client_uuid = sub.get("sub_url", "").split("/sub/")[-1] if "/sub/" in sub.get("sub_url", "") else None
        if not client_uuid:
            return jsonify({"success": False, "error": "no client_uuid"}), 400
        devices = int(sub.get("devices") or 1)
        exp_raw = sub.get("expires_at")
        try:
            exp_dt = _parse_expiry_dt(exp_raw)
        except Exception:
            return jsonify({
                "success": False,
                "error": "Не удалось прочитать дату окончания подписки. Открой пользователя и проверь срок.",
            }), 400
        expire_ms = int(exp_dt.timestamp() * 1000)
        srv_r = sb.table("servers").select("*").eq("id", srv_id).limit(1).execute()
        if not srv_r.data:
            return jsonify({"success": False, "error": "server not found"}), 404
        server = srv_r.data[0]
        ok, reason = xui_update_client_on_server(server, client_uuid, uid, devices, expire_ms)
        clients, read_err = _fetch_panel_clients(server)
        visible = (not read_err) and any(c.get("id") == client_uuid for c in (clients or []))
        if not visible:
            add_ok = xui_add_client_on_server(server, client_uuid, uid, devices, expire_ms)
            clients, read_err = _fetch_panel_clients(server)
            visible = (not read_err) and any(c.get("id") == client_uuid for c in (clients or []))
            if not visible:
                why = read_err or reason or ("добавление не удалось" if not add_ok and not ok else "клиент на панели не появился")
                return jsonify({"success": False, "error": (why or "клиент на панели не появился")[:160]})
        if not _client_is_enabled(clients, client_uuid):
            turned_on, enable_err = _enable_client_on_panel(server, client_uuid)
            if not turned_on:
                return jsonify({
                    "success": False,
                    "error": (enable_err or "Клиент есть на сервере, но панель оставила его выключенным")[:160],
                })
        return jsonify({"success": True, "message": "Клиент синхронизирован"})
    except Exception as e:
        app.logger.exception("user_fix uid=%s srv=%s", uid, srv_id)
        return jsonify({"success": False, "error": "Не удалось починить клиента на этом сервере. Подробности в журнале proxy."}), 500


@app.route('/admin-api/user_devices/<int:uid>/<int:dev_id>', methods=['DELETE', 'OPTIONS'])
def delete_user_device(uid, dev_id):
    """Удалить (деактивировать) устройство пользователя."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    if not has_permission(getattr(request, 'admin_tg_id', None), 'edit_users'):
        return jsonify({"success": False, "error": "forbidden", "required_permission": "edit_users"}), 403
    try:
        existing = sb.table("user_devices").select("id").eq("id", dev_id).eq("user_id", uid).limit(1).execute()
        if not existing.data:
            return jsonify({"success": False, "error": "device not found"}), 404
        sb.table("user_devices").update({"is_active": False}).eq("id", dev_id).eq("user_id", uid).execute()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


# ==================== MY-PERMISSIONS ====================

@app.route('/admin-api/my-permissions', methods=['GET', 'OPTIONS'])
def my_permissions():
    """Права текущего вошедшего администратора. Использует тот же _compute_admin_permissions,
    которым бэкенд реально проверяет права в require_perm() — фронт не может увидеть
    список прав, отличный от того, что на самом деле enforced."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    tg_id = request.admin_tg_id
    is_superadmin = (int(tg_id) == SUPERADMIN_ID)
    permissions = _compute_admin_permissions(tg_id)
    return jsonify({
        "user_id": tg_id,
        "is_superadmin": is_superadmin,
        "permissions": permissions,
        "sections": PERMISSION_SECTIONS,
        "all_permissions": ALL_PERMISSIONS,
    })


# ==================== TICKETS ====================

def _notify_user_support(user_id: int, text: str) -> bool:
    """Отправляет сообщение пользователю через support-бот."""
    try:
        import requests as _req
        from config import SUPPORT_BOT_TOKEN
        r = _req.post(
            f"https://api.telegram.org/bot{SUPPORT_BOT_TOKEN}/sendMessage",
            json={"chat_id": user_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=10,
        )
        return r.status_code == 200
    except Exception as e:
        app.logger.error(f"notify_support user={user_id}: {e}")
        return False


@app.route('/admin-api/tickets/<int:ticket_id>', methods=['GET', 'OPTIONS'])
@require_perm("view_tickets")
def get_ticket_api(ticket_id):
    """Тикет + все сообщения."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        t_r = sb.table("support_tickets").select("*").eq("id", ticket_id).limit(1).execute()
        if not t_r.data:
            return jsonify({"success": False, "error": "ticket not found"}), 404
        ticket = t_r.data[0]
        # Данные пользователя
        u_r = sb.table("users").select("user_id,first_name,last_name,username").eq("user_id", ticket["user_id"]).limit(1).execute()
        ticket["user"] = u_r.data[0] if u_r.data else {}
        # Данные назначенного админа
        if ticket.get("assigned_admin_id"):
            a_r = sb.table("support_admins").select("user_id,full_name,username").eq("user_id", ticket["assigned_admin_id"]).limit(1).execute()
            ticket["assigned_admin"] = a_r.data[0] if a_r.data else {"user_id": ticket["assigned_admin_id"]}
        msgs_r = sb.table("support_messages").select("*").eq("ticket_id", ticket_id).order("created_at").execute()
        return jsonify({"success": True, "ticket": ticket, "messages": msgs_r.data or []})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/tickets/<int:ticket_id>/messages', methods=['GET', 'OPTIONS'])
@require_perm("view_tickets")
def ticket_messages(ticket_id):
    """Новые сообщения в тикете после указанного id."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        after = int(request.args.get("after", 0))
        q = sb.table("support_messages").select("*").eq("ticket_id", ticket_id).order("id")
        if after:
            q = q.gt("id", after)
        r = q.execute()
        return jsonify({"success": True, "messages": r.data or []})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/tickets/<int:ticket_id>/take', methods=['POST', 'OPTIONS'])
@require_perm("manage_tickets")
def take_ticket(ticket_id):
    """Взять тикет в работу."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        admin_tg_id = request.admin_tg_id
        sb.table("support_tickets").update({
            "status": "in_progress",
            "assigned_admin_id": admin_tg_id,
        }).eq("id", ticket_id).execute()
        sb.table("support_messages").insert({
            "ticket_id": ticket_id, "sender_type": "system",
            "message_text": f"Тикет взят в работу администратором (id:{admin_tg_id})",
            "created_at": datetime.utcnow().isoformat(),
        }).execute()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/tickets/<int:ticket_id>/close', methods=['POST', 'OPTIONS'])
@require_perm("manage_tickets")
def close_ticket(ticket_id):
    """Закрыть тикет."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        sb.table("support_tickets").update({
            "status": "closed",
            "closed_at": datetime.utcnow().isoformat(),
        }).eq("id", ticket_id).execute()
        sb.table("support_messages").insert({
            "ticket_id": ticket_id, "sender_type": "system",
            "message_text": "Тикет закрыт администратором.",
            "created_at": datetime.utcnow().isoformat(),
        }).execute()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/tickets/<int:ticket_id>/reopen', methods=['POST', 'OPTIONS'])
@require_perm("manage_tickets")
def reopen_ticket(ticket_id):
    """Переоткрыть тикет."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        sb.table("support_tickets").update({
            "status": "open",
            "closed_at": None,
        }).eq("id", ticket_id).execute()
        sb.table("support_messages").insert({
            "ticket_id": ticket_id, "sender_type": "system",
            "message_text": "Тикет переоткрыт администратором.",
            "created_at": datetime.utcnow().isoformat(),
        }).execute()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/tickets/<int:ticket_id>/reply', methods=['POST', 'OPTIONS'])
@require_perm("manage_tickets")
def reply_ticket(ticket_id):
    """Ответить на тикет от имени поддержки."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        data = request.get_json() or {}
        text = (data.get("text") or "").strip()
        if not text:
            return jsonify({"success": False, "error": "text required"}), 400
        t_r = sb.table("support_tickets").select("user_id,status").eq("id", ticket_id).limit(1).execute()
        if not t_r.data:
            return jsonify({"success": False, "error": "ticket not found"}), 404
        ticket = t_r.data[0]
        user_id = ticket["user_id"]
        # Определяем имя/никнейм отправителя
        admin_tg_id = request.admin_tg_id
        a_r = sb.table("support_admins").select("full_name,username").eq("user_id", admin_tg_id).limit(1).execute()
        adm = a_r.data[0] if a_r.data else {}
        sender_name = adm.get("full_name") or adm.get("username") or f"Поддержка (id:{admin_tg_id})"
        sb.table("support_messages").insert({
            "ticket_id": ticket_id,
            "sender_type": "admin",
            "sender_id": admin_tg_id,
            "sender_name": sender_name,
            "message_text": text,
            "created_at": datetime.utcnow().isoformat(),
        }).execute()
        # Уведомить пользователя через support-бот
        msg = f"💬 <b>Ответ поддержки</b> (тикет #{ticket_id}):\n\n{text}"
        delivered = _notify_user_support(user_id, msg)
        # Если тикет открыт — переводим в in_progress
        if ticket.get("status") == "open":
            sb.table("support_tickets").update({
                "status": "in_progress",
                "assigned_admin_id": admin_tg_id,
            }).eq("id", ticket_id).execute()
        return jsonify({"success": True, "delivered": delivered})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


# ==================== WATCHLIST ====================

@app.route('/admin-api/watchlist', methods=['GET', 'POST', 'OPTIONS'])
def watchlist_api():
    """Список VIP-пользователей для мониторинга."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    needed = 'view_users' if request.method == 'GET' else 'edit_users'
    if not has_permission(getattr(request, 'admin_tg_id', None), needed):
        return jsonify({"success": False, "error": "forbidden", "required_permission": needed}), 403
    try:
        if request.method == 'GET':
            r = sb.table("watchlist").select("*").order("created_at", desc=True).execute()
            return jsonify({"watchlist": r.data or []})
        data = request.get_json() or {}
        uid = int(data.get("user_id") or 0)
        if not uid:
            return jsonify({"success": False, "error": "user_id required"}), 400
        # Проверяем что юзер существует
        u_r = sb.table("users").select("user_id").eq("user_id", uid).limit(1).execute()
        if not u_r.data:
            return jsonify({"success": False, "error": "user not found"}), 404
        # Идемпотентно — не добавляем дважды
        ex = sb.table("watchlist").select("id").eq("user_id", uid).limit(1).execute()
        if not ex.data:
            sb.table("watchlist").insert({
                "user_id": uid,
                "created_at": datetime.utcnow().isoformat(),
            }).execute()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/watchlist/<int:uid>', methods=['DELETE', 'OPTIONS'])
@require_perm("edit_users")
def watchlist_remove(uid):
    """Удалить пользователя из watchlist."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        existing = sb.table("watchlist").select("id").eq("user_id", uid).limit(1).execute()
        if not existing.data:
            return jsonify({"success": False, "error": "not in watchlist"}), 404
        sb.table("watchlist").delete().eq("user_id", uid).execute()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/watchlist_batch_audit', methods=['GET', 'OPTIONS'])
@require_perm("view_users")
def watchlist_batch_audit():
    """Запустить диагностику для всех пользователей из watchlist."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        wl_r = sb.table("watchlist").select("user_id").execute()
        uids = [row["user_id"] for row in (wl_r.data or [])]

        def _audit_one(uid):
            try:
                report = _build_audit_report(uid)
                return {
                    "user_id": uid,
                    "score": report["score"],
                    "issues": report["issues"],
                    "active_sub": report["active_sub"],
                    "server_checks": report["server_checks"],
                    "sub_url_check": report["sub_url_check"],
                    "ts": report["ts"],
                }
            except Exception as e:
                return {
                    "user_id": uid, "score": "error",
                    "issues": [str(e)], "active_sub": None,
                    "server_checks": [], "sub_url_check": None,
                    "ts": datetime.utcnow().isoformat() + "Z",
                }

        results = []
        if uids:
            with ThreadPoolExecutor(max_workers=min(len(uids), 4)) as pool:
                futures = {pool.submit(_audit_one, uid): uid for uid in uids}
                for fut in as_completed(futures):
                    results.append(fut.result())
            results.sort(key=lambda r: r["user_id"])

        return jsonify({"success": True, "results": results, "ts": datetime.utcnow().isoformat() + "Z"})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


# ==================== ЗАБЛОКИРОВАВШИЕ БОТА (тихая проверка + очистка) ====================

# Результаты последней проверки: uid → {"status", "detail", "checked_at"}
# Живут в памяти до рестарта сервиса; очистка всё равно перепроверяет каждого live.
_blocked_results: dict = {}
_blocked_meta: dict = {"checked_at": None, "total_checked": 0, "audience": None}
_blocked_lock = threading.Lock()

# Статусы, при которых пользователь считается недостижимым
_UNREACHABLE = ("blocked", "deactivated", "no_chat")


def tg_probe_user(uid):
    """Тихая проверка доступности через sendChatAction — сообщение НЕ отправляется,
    пользователь ничего не видит и не получает (chat action не доходит до заблокировавших,
    а для остальных максимум на секунды показывает «печатает», если чат открыт прямо сейчас).
    Возвращает (status, detail):
      ok          — бот не заблокирован, пользователь достижим
      blocked     — пользователь заблокировал бота (403 bot was blocked by the user)
      deactivated — аккаунт Telegram удалён (403 user is deactivated)
      no_chat     — чата не существует (400 chat not found)
      unknown     — сеть/лимиты/прочее; НЕ считается блокировкой
    """
    from config import BOT_TOKEN
    api_url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendChatAction"
    for attempt in range(3):
        try:
            r = requests.post(api_url, json={"chat_id": uid, "action": "typing"}, timeout=10)
            try:
                jr = r.json()
            except Exception:
                jr = {}
            if jr.get("ok"):
                return "ok", ""
            desc = jr.get("description") or ""
            dl = desc.lower()
            if r.status_code == 403:
                if "blocked" in dl:
                    return "blocked", desc
                if "deactivated" in dl:
                    return "deactivated", desc
                return "unknown", desc
            if r.status_code == 400 and "chat not found" in dl:
                return "no_chat", desc
            if r.status_code == 429:
                retry = int((jr.get("parameters") or {}).get("retry_after", 3))
                time.sleep(min(retry, 30) + 1)
                continue
            return "unknown", desc or f"http {r.status_code}"
        except Exception as e:
            if attempt < 2:
                time.sleep(2)
                continue
            return "unknown", str(e)[:120]
    return "unknown", "rate limited"


def xui_delete_client_on_server(server, client_uuid):
    """Удалить клиента с сервера — роутинг v2/v3. Отсутствие клиента считается успехом."""
    try:
        if (server.get("api_token") or "").strip():
            ok, msg = xui_v3_del_client(server, client_uuid)
            if not ok and any(t in (msg or "").lower() for t in ("not found", "no client", "not exist")):
                return True, "not present"
            return ok, msg
        sess, srv = xui_session(server)
        url_ = srv["panel_url"].rstrip("/")
        iid_ = int(srv["inbound_id"])
        r = sess.post(f"{url_}/panel/api/inbounds/{iid_}/delClient/{client_uuid}", timeout=15)
        try:
            jr = r.json()
        except Exception:
            return False, f"http {r.status_code}"
        if jr.get("success"):
            return True, "ok"
        msg = jr.get("msg") or ""
        if any(t in msg.lower() for t in ("not found", "no client", "not exist")):
            return True, "not present"
        return False, msg or f"http {r.status_code}"
    except Exception as e:
        return False, str(e)[:120]


def _blocked_protection_sets():
    """Множества защищённых пользователей: админы, watchlist."""
    from config import ADMIN_TG_IDS
    adm = set(ADMIN_TG_IDS or [])
    adm.add(SUPERADMIN_ID)
    try:
        r = sb.table("support_admins").select("user_id").eq("is_active", True).execute()
        adm |= {int(a["user_id"]) for a in (r.data or [])}
    except Exception:
        pass
    try:
        r = sb.table("watchlist").select("user_id").execute()
        wl = {int(w["user_id"]) for w in (r.data or [])}
    except Exception:
        wl = set()
    return adm, wl


def _blocked_hard_gates(uid, adm_set, wl_set):
    """Живая проверка гейтов безопасности по свежим данным из БД.
    Возвращает список причин, по которым удалять НЕЛЬЗЯ (пустой = можно)."""
    reasons = []
    if int(uid) == SUPERADMIN_ID:
        reasons.append("superadmin")
    if int(uid) in adm_set:
        reasons.append("admin")
    if int(uid) in wl_set:
        reasons.append("watchlist")
    now_iso = datetime.utcnow().isoformat()
    try:
        sub_r = sb.table("subscriptions").select("id").eq("user_id", uid).eq("status", "active").gte("expires_at", now_iso).limit(1).execute()
        if sub_r.data:
            reasons.append("active_sub")
    except Exception as e:
        reasons.append(f"db_error: {str(e)[:80]}")
    try:
        cutoff = (datetime.utcnow() - timedelta(days=DEVICE_ACTIVITY_WINDOW_DAYS)).isoformat()
        dev_r = sb.table("user_devices").select("id").eq("user_id", uid).gte("last_seen", cutoff).limit(1).execute()
        if dev_r.data:
            reasons.append("recent_device")
    except Exception as e:
        reasons.append(f"db_error: {str(e)[:80]}")
    return reasons


@app.route('/admin-api/blocked/check', methods=['POST', 'OPTIONS'])
@require_superadmin
def blocked_check():
    """Запустить тихую проверку доступности пользователей (кто заблокировал бота)."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        data = request.get_json() or {}
        audience = data.get("audience", "all")
        ids = _get_recipient_ids(audience, data.get("campaign_filter") or "all",
                                 data.get("target_user_id"), data.get("target_user_ids"))
        ids = [int(x) for x in ids if x]
        if not ids:
            return jsonify({"success": False, "error": "аудитория пуста"}), 400

        job_id = str(uuid.uuid4())[:12]
        with _sync_jobs_lock:
            _sync_jobs[job_id] = {"status": "running", "type": "blocked_check", "progress": 0, "total": len(ids)}

        def _run():
            counts = defaultdict(int)
            try:
                for i, uid in enumerate(ids):
                    status, detail = tg_probe_user(uid)
                    counts[status] += 1
                    with _blocked_lock:
                        _blocked_results[uid] = {
                            "status": status, "detail": detail,
                            "checked_at": datetime.utcnow().isoformat() + "Z",
                        }
                    with _sync_jobs_lock:
                        _sync_jobs[job_id]["progress"] = i + 1
                    time.sleep(0.08)  # ~12 запросов/сек — с запасом до лимитов Bot API
                with _blocked_lock:
                    _blocked_meta.update({
                        "checked_at": datetime.utcnow().isoformat() + "Z",
                        "total_checked": len(ids), "audience": audience,
                    })
                with _sync_jobs_lock:
                    _sync_jobs[job_id].update({"status": "done", "counts": dict(counts)})
                app.logger.info(f"[blocked_check] audience={audience} total={len(ids)} counts={dict(counts)}")
            except Exception as e:
                with _sync_jobs_lock:
                    _sync_jobs[job_id].update({"status": "error", "error": _err(e)})

        threading.Thread(target=_run, daemon=True).start()
        return jsonify({"success": True, "job_id": job_id, "total": len(ids)})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/blocked/results', methods=['GET', 'OPTIONS'])
@require_superadmin
def blocked_results():
    """Результаты последней проверки, обогащённые данными для решения об очистке."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        with _blocked_lock:
            res = {int(k): dict(v) for k, v in _blocked_results.items()}
            meta = dict(_blocked_meta)

        summary = defaultdict(int)
        for v in res.values():
            summary[v["status"]] += 1

        unreachable = [uid for uid, v in res.items() if v["status"] in _UNREACHABLE]
        rows = []
        if unreachable:
            adm_set, wl_set = _blocked_protection_sets()
            now = datetime.utcnow()
            cutoff_dev = (now - timedelta(days=DEVICE_ACTIVITY_WINDOW_DAYS)).isoformat()

            users_r = sb.table("users").select("user_id,username,first_name,last_name,campaign_code,created_at").in_("user_id", unreachable).execute()
            users_by_id = {int(u["user_id"]): u for u in (users_r.data or [])}
            subs_r = sb.table("subscriptions").select("user_id,status,expires_at,devices").in_("user_id", unreachable).execute()
            subs_by_uid = {}
            for s in (subs_r.data or []):
                subs_by_uid.setdefault(int(s["user_id"]), []).append(s)
            pays_r = sb.table("payments").select("user_id,amount").eq("status", "succeeded").in_("user_id", unreachable).execute()
            paid_by_uid = defaultdict(float)
            for p in (pays_r.data or []):
                paid_by_uid[int(p["user_id"])] += float(p.get("amount") or 0)
            devs_r = sb.table("user_devices").select("user_id,last_seen").in_("user_id", unreachable).execute()
            last_seen_by_uid = {}
            for d in (devs_r.data or []):
                u_, ls = int(d["user_id"]), d.get("last_seen") or ""
                if ls > (last_seen_by_uid.get(u_) or ""):
                    last_seen_by_uid[u_] = ls

            for uid in unreachable:
                v = res[uid]
                u = users_by_id.get(uid) or {}
                subs = subs_by_uid.get(uid) or []
                has_active = any(
                    s.get("status") == "active" and (s.get("expires_at") or "") >= now.isoformat()
                    for s in subs
                )
                last_seen = last_seen_by_uid.get(uid)
                blockers = []
                if uid == SUPERADMIN_ID:
                    blockers.append("superadmin")
                if uid in adm_set:
                    blockers.append("admin")
                if uid in wl_set:
                    blockers.append("watchlist")
                if has_active:
                    blockers.append("active_sub")
                if last_seen and last_seen >= cutoff_dev:
                    blockers.append("recent_device")
                rows.append({
                    "user_id": uid,
                    "username": u.get("username"),
                    "name": " ".join(filter(None, [u.get("first_name"), u.get("last_name")])).strip(),
                    "registered_at": u.get("created_at"),
                    "campaign_code": u.get("campaign_code"),
                    "status": v["status"],
                    "detail": v.get("detail"),
                    "checked_at": v.get("checked_at"),
                    "paid_total": round(paid_by_uid.get(uid, 0), 2),
                    "sub_status": ("active" if has_active else ("expired" if subs else "none")),
                    "sub_expires": max((s.get("expires_at") or "" for s in subs), default=None),
                    "last_device_seen": last_seen,
                    "blockers": blockers,
                    "deletable": not blockers,
                })
            rows.sort(key=lambda r: (bool(r["blockers"]), -(r["paid_total"] or 0), r["user_id"]))

        return jsonify({
            "success": True,
            "meta": meta,
            "summary": dict(summary),
            "unreachable": rows,
        })
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


def _purge_user_everywhere(uid, delete_payments, servers):
    """Полное удаление пользователя: клиенты на VPN-серверах + все таблицы БД.
    Вызывается ТОЛЬКО после прохождения гейтов и повторной live-проверки."""
    out = {"user_id": uid, "servers": [], "db": {}, "errors": []}

    # Все известные UUID клиента (users.client_uuid + из sub_url подписок)
    uuids = set()
    try:
        u_r = sb.table("users").select("client_uuid").eq("user_id", uid).limit(1).execute()
        cu = (u_r.data[0].get("client_uuid") if u_r.data else None)
        if cu:
            uuids.add(cu)
    except Exception as e:
        out["errors"].append(f"read client_uuid: {str(e)[:80]}")
    try:
        subs_r = sb.table("subscriptions").select("sub_url").eq("user_id", uid).execute()
        for s in (subs_r.data or []):
            su = s.get("sub_url") or ""
            if "/sub/" in su:
                uuids.add(su.split("/sub/")[-1].strip())
    except Exception as e:
        out["errors"].append(f"read sub_url: {str(e)[:80]}")

    # Снять клиента со всех активных серверов (недоступный сервер не блокирует
    # очистку БД: подписка исчезнет из активных и cleanup стейлов уберёт клиента позже)
    for srv in servers:
        for cu in uuids:
            ok, msg = xui_delete_client_on_server(srv, cu)
            out["servers"].append({"code": srv.get("code"), "ok": ok, "msg": msg})

    def _del(label, table, col, val):
        try:
            r = sb.table(table).delete().eq(col, val).execute()
            out["db"][label] = len(r.data or [])
        except Exception as e:
            out["errors"].append(f"{label}: {str(e)[:80]}")

    # Сообщения тикетов — по ticket_id
    try:
        t_r = sb.table("support_tickets").select("id").eq("user_id", uid).execute()
        ticket_ids = [t["id"] for t in (t_r.data or [])]
        if ticket_ids:
            r = sb.table("support_messages").delete().in_("ticket_id", ticket_ids).execute()
            out["db"]["support_messages"] = len(r.data or [])
    except Exception as e:
        out["errors"].append(f"support_messages: {str(e)[:80]}")

    _del("support_tickets", "support_tickets", "user_id", uid)
    _del("user_devices", "user_devices", "user_id", uid)
    _del("subscriptions", "subscriptions", "user_id", uid)
    _del("promocode_uses", "promocode_uses", "user_id", uid)
    _del("campaign_clicks", "campaign_clicks", "user_id", uid)
    _del("referrals_as_referrer", "referrals", "referrer_id", uid)
    _del("referrals_as_referred", "referrals", "referred_id", uid)
    _del("admin_login_attempts", "admin_login_attempts", "tg_id", uid)
    _del("admin_sessions", "admin_sessions", "tg_id", uid)
    if delete_payments:
        _del("payments", "payments", "user_id", uid)

    # Убрать ссылки referrer_id у других юзеров, чтобы не осталось висячих ссылок
    try:
        r = sb.table("users").update({"referrer_id": None}).eq("referrer_id", uid).execute()
        out["db"]["referrer_links_cleared"] = len(r.data or [])
    except Exception as e:
        out["errors"].append(f"referrer_links: {str(e)[:80]}")

    # Сам пользователь — последним
    try:
        r = sb.table("users").delete().eq("user_id", uid).execute()
        out["db"]["users"] = len(r.data or [])
        if not r.data:
            out["errors"].append("users: запись не удалена")
    except Exception as e:
        out["errors"].append(f"users: {str(e)[:80]}")

    return out


@app.route('/admin-api/blocked/cleanup', methods=['POST', 'OPTIONS'])
@require_superadmin
def blocked_cleanup():
    """Полная очистка выбранных пользователей. Каждый проходит повторную live-проверку
    блокировки и все гейты безопасности непосредственно перед удалением."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        data = request.get_json() or {}
        ids = [int(x) for x in (data.get("user_ids") or []) if x]
        delete_payments = bool(data.get("delete_payments"))
        if not ids:
            return jsonify({"success": False, "error": "user_ids пуст"}), 400
        if len(ids) > 500:
            return jsonify({"success": False, "error": "слишком много за раз (макс. 500)"}), 400

        job_id = str(uuid.uuid4())[:12]
        with _sync_jobs_lock:
            _sync_jobs[job_id] = {"status": "running", "type": "blocked_cleanup", "progress": 0, "total": len(ids)}

        def _run():
            deleted, skipped, errors = [], [], []
            try:
                servers = get_active_servers()
                adm_set, wl_set = _blocked_protection_sets()
                for i, uid in enumerate(ids):
                    try:
                        # Гейт 1: защищённые пользователи и живые данные из БД
                        reasons = _blocked_hard_gates(uid, adm_set, wl_set)
                        if reasons:
                            skipped.append({"user_id": uid, "reasons": reasons})
                            app.logger.warning(f"[blocked_cleanup] skip {uid}: {reasons}")
                            continue
                        # Гейт 2: повторная live-проверка прямо перед удалением
                        status, detail = tg_probe_user(uid)
                        if status not in _UNREACHABLE:
                            skipped.append({"user_id": uid, "reasons": [f"recheck: {status}"], "detail": detail})
                            app.logger.warning(f"[blocked_cleanup] skip {uid}: recheck={status} {detail}")
                            continue
                        res = _purge_user_everywhere(uid, delete_payments, servers)
                        if res["errors"]:
                            errors.append(res)
                        else:
                            deleted.append(res)
                        with _blocked_lock:
                            _blocked_results.pop(uid, None)
                        app.logger.info(f"[blocked_cleanup] purged {uid} status={status} db={res['db']} errors={res['errors']}")
                    except Exception as e:
                        errors.append({"user_id": uid, "errors": [str(e)[:150]]})
                    finally:
                        with _sync_jobs_lock:
                            _sync_jobs[job_id]["progress"] = i + 1
                    time.sleep(0.08)
                with _sync_jobs_lock:
                    _sync_jobs[job_id].update({
                        "status": "done",
                        "deleted": deleted, "skipped": skipped, "errors": errors,
                        "deleted_count": len(deleted), "skipped_count": len(skipped), "errors_count": len(errors),
                    })
                app.logger.info(f"[blocked_cleanup] done: deleted={len(deleted)} skipped={len(skipped)} errors={len(errors)}")
            except Exception as e:
                with _sync_jobs_lock:
                    _sync_jobs[job_id].update({"status": "error", "error": _err(e)})

        threading.Thread(target=_run, daemon=True).start()
        return jsonify({"success": True, "job_id": job_id, "total": len(ids)})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


# ==================== FINANCE ====================

@app.route('/admin-api/finance/summary', methods=['GET', 'OPTIONS'])
@require_perm("view_finance")
def finance_summary():
    """Суммарные показатели: доходы, расходы, вложения."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        pays_r = sb.table("payments").select("amount").eq("status", "succeeded").execute()
        total_income = sum(float(p.get("amount") or 0) for p in (pays_r.data or []))
        exp_r = sb.table("finance_expenses").select("amount").execute()
        total_expenses = sum(float(e.get("amount") or 0) for e in (exp_r.data or []))
        inv_r = sb.table("finance_investments").select("amount").execute()
        total_invested = sum(float(i.get("amount") or 0) for i in (inv_r.data or []))
        return jsonify({"summary": {
            "total_income": round(total_income, 2),
            "total_expenses": round(total_expenses, 2),
            "total_invested": round(total_invested, 2),
        }})
    except Exception as e:
        return jsonify({"error": _err(e)}), 500


@app.route('/admin-api/finance/expenses', methods=['GET', 'POST', 'OPTIONS'])
def finance_expenses():
    """Список расходов / добавить расход."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    needed = 'view_finance' if request.method == 'GET' else 'edit_finance'
    if not has_permission(getattr(request, 'admin_tg_id', None), needed):
        return jsonify({"success": False, "error": "forbidden", "required_permission": needed}), 403
    try:
        if request.method == 'GET':
            r = sb.table("finance_expenses").select("*").order("expense_date", desc=True).execute()
            return jsonify(r.data or [])
        data = request.get_json() or {}
        r = sb.table("finance_expenses").insert({
            "amount": float(data.get("amount") or 0),
            "category": data.get("category", ""),
            "description": data.get("description", ""),
            "expense_date": data.get("expense_date") or datetime.utcnow().date().isoformat(),
            "is_recurring": bool(data.get("is_recurring", False)),
            "recurring_period": data.get("recurring_period") or None,
            "created_at": datetime.utcnow().isoformat(),
            "created_by": request.admin_tg_id,
        }).execute()
        return jsonify({"success": True, "id": (r.data or [{}])[0].get("id")})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/finance/expenses/<int:exp_id>', methods=['PUT', 'DELETE', 'OPTIONS'])
@require_perm("edit_finance")
def finance_expense_item(exp_id):
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        existing = sb.table("finance_expenses").select("id").eq("id", exp_id).limit(1).execute()
        if not existing.data:
            return jsonify({"success": False, "error": "expense not found"}), 404
        if request.method == 'DELETE':
            sb.table("finance_expenses").delete().eq("id", exp_id).execute()
            return jsonify({"success": True})
        data = request.get_json() or {}
        upd = {k: data[k] for k in ("amount", "category", "description", "expense_date", "is_recurring", "recurring_period") if k in data}
        sb.table("finance_expenses").update(upd).eq("id", exp_id).execute()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/finance/investments', methods=['GET', 'POST', 'OPTIONS'])
def finance_investments():
    """Список вложений / добавить вложение."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    needed = 'view_finance' if request.method == 'GET' else 'edit_finance'
    if not has_permission(getattr(request, 'admin_tg_id', None), needed):
        return jsonify({"success": False, "error": "forbidden", "required_permission": needed}), 403
    try:
        if request.method == 'GET':
            r = sb.table("finance_investments").select("*").order("invested_at", desc=True).execute()
            return jsonify(r.data or [])
        data = request.get_json() or {}
        r = sb.table("finance_investments").insert({
            "amount": float(data.get("amount") or 0),
            "source_id": data.get("source_id"),
            "note": data.get("note", ""),
            "invested_at": data.get("invested_at") or datetime.utcnow().date().isoformat(),
            "created_at": datetime.utcnow().isoformat(),
            "created_by": request.admin_tg_id,
        }).execute()
        return jsonify({"success": True, "id": (r.data or [{}])[0].get("id")})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/finance/investments/<int:inv_id>', methods=['DELETE', 'OPTIONS'])
@require_perm("edit_finance")
def finance_investment_item(inv_id):
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        existing = sb.table("finance_investments").select("id").eq("id", inv_id).limit(1).execute()
        if not existing.data:
            return jsonify({"success": False, "error": "investment not found"}), 404
        sb.table("finance_investments").delete().eq("id", inv_id).execute()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/finance/planned', methods=['GET', 'POST', 'OPTIONS'])
def finance_planned():
    """Список плановых расходов / добавить."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    needed = 'view_finance' if request.method == 'GET' else 'edit_finance'
    if not has_permission(getattr(request, 'admin_tg_id', None), needed):
        return jsonify({"success": False, "error": "forbidden", "required_permission": needed}), 403
    try:
        if request.method == 'GET':
            r = sb.table("finance_planned").select("*").order("planned_date").execute()
            return jsonify(r.data or [])
        data = request.get_json() or {}
        r = sb.table("finance_planned").insert({
            "estimated_amount": float(data.get("estimated_amount") or 0) or None,
            "category": data.get("category", ""),
            "description": data.get("description", ""),
            "planned_date": data.get("planned_date") or None,
            "is_done": False,
            "created_at": datetime.utcnow().isoformat(),
            "created_by": request.admin_tg_id,
        }).execute()
        return jsonify({"success": True, "id": (r.data or [{}])[0].get("id")})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/finance/planned/<int:plan_id>', methods=['PUT', 'DELETE', 'OPTIONS'])
@require_perm("edit_finance")
def finance_planned_item(plan_id):
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        existing = sb.table("finance_planned").select("id").eq("id", plan_id).limit(1).execute()
        if not existing.data:
            return jsonify({"success": False, "error": "planned expense not found"}), 404
        if request.method == 'DELETE':
            sb.table("finance_planned").delete().eq("id", plan_id).execute()
            return jsonify({"success": True})
        data = request.get_json() or {}
        upd = {k: data[k] for k in ("estimated_amount", "category", "description", "planned_date", "is_done") if k in data}
        sb.table("finance_planned").update(upd).eq("id", plan_id).execute()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/finance/sources', methods=['GET', 'POST', 'OPTIONS'])
def finance_sources():
    """Список источников финансирования / добавить источник."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    needed = 'view_finance' if request.method == 'GET' else 'edit_finance'
    if not has_permission(getattr(request, 'admin_tg_id', None), needed):
        return jsonify({"success": False, "error": "forbidden", "required_permission": needed}), 403
    try:
        if request.method == 'GET':
            r = sb.table("finance_sources").select("*").order("id").execute()
            return jsonify(r.data or [])
        data = request.get_json() or {}
        name = (data.get("name") or "").strip()
        code = (data.get("code") or "").strip()
        if not name or not code:
            return jsonify({"success": False, "error": "name and code required"}), 400
        r = sb.table("finance_sources").insert({
            "name": name,
            "code": code,
            "kind": data.get("kind") or "person",
            "tg_id": data.get("tg_id"),
            "is_active": bool(data.get("is_active", True)),
            "created_at": datetime.utcnow().isoformat(),
        }).execute()
        return jsonify({"success": True, "id": (r.data or [{}])[0].get("id")})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/finance/sources/<int:src_id>', methods=['PUT', 'OPTIONS'])
@require_perm("edit_finance")
def finance_source_item(src_id):
    """Обновить источник финансирования (например, переключить is_active)."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        existing = sb.table("finance_sources").select("id").eq("id", src_id).limit(1).execute()
        if not existing.data:
            return jsonify({"success": False, "error": "source not found"}), 404
        data = request.get_json() or {}
        upd = {k: data[k] for k in ("name", "code", "kind", "tg_id", "is_active") if k in data}
        sb.table("finance_sources").update(upd).eq("id", src_id).execute()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/finance/breakdown', methods=['GET', 'OPTIONS'])
@require_perm("view_finance")
def finance_breakdown():
    """Финансовая раскладка по источникам."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        sources_r = sb.table("finance_sources").select("*").execute()
        sources = sources_r.data or []
        inv_r = sb.table("finance_investments").select("source_id,amount").execute()
        # У finance_expenses нет source_id — расходы живут по категориям, не по источникам.

        from collections import defaultdict
        inv_by_src = defaultdict(float)
        for i in (inv_r.data or []):
            if i.get("source_id"):
                inv_by_src[i["source_id"]] += float(i.get("amount") or 0)
        rows = []
        total_balance = 0.0
        for src in sources:
            sid = src["id"]
            contributed = round(inv_by_src.get(sid, 0), 2)
            spent = 0.0
            balance = round(contributed - spent, 2)
            total_balance += balance
            rows.append({"source": src, "contributed": contributed, "spent": spent, "balance": balance})

        return jsonify({"sources": rows, "total_balance": round(total_balance, 2)})
    except Exception as e:
        return jsonify({"error": _err(e)}), 500


# ==================== ROLES & ADMIN USERS ====================

@app.route('/admin-api/roles', methods=['GET', 'POST', 'OPTIONS'])
@require_superadmin
def admin_roles_list():
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        if request.method == 'GET':
            r = sb.table("admin_roles").select("*").order("id").execute()
            return jsonify(r.data or [])
        data = request.get_json() or {}
        r = sb.table("admin_roles").insert({
            "name": data.get("name", ""),
            "description": data.get("description", ""),
            "permissions": data.get("permissions", []),
            "created_by": request.admin_tg_id,
        }).execute()
        return jsonify({"success": True, "id": (r.data or [{}])[0].get("id")})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/roles/<int:role_id>', methods=['PUT', 'DELETE', 'OPTIONS'])
@require_superadmin
def admin_role_item(role_id):
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        existing = sb.table("admin_roles").select("id").eq("id", role_id).limit(1).execute()
        if not existing.data:
            return jsonify({"success": False, "error": "role not found"}), 404
        if request.method == 'DELETE':
            sb.table("admin_roles").delete().eq("id", role_id).execute()
            return jsonify({"success": True})
        data = request.get_json() or {}
        upd = {k: data[k] for k in ("name", "description", "permissions") if k in data}
        sb.table("admin_roles").update(upd).eq("id", role_id).execute()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/admin-users', methods=['GET', 'POST', 'OPTIONS'])
@require_superadmin
def admin_users_list():
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        if request.method == 'GET':
            r = sb.table("support_admins").select("*").order("added_at").execute()
            return jsonify(r.data or [])
        data = request.get_json() or {}
        uid = data.get("user_id")
        if not uid:
            return jsonify({"success": False, "error": "user_id required"}), 400
        fields = {
            "user_id": int(uid),
            "full_name": data.get("full_name", ""),
            "username": data.get("username", ""),
            "is_active": bool(data.get("is_active", True)),
            "role_id": data.get("role_id") or None,
            "added_permissions": data.get("added_permissions", []),
            "removed_permissions": data.get("removed_permissions", []),
        }
        existing_r = sb.table("support_admins").select("user_id").eq("user_id", int(uid)).limit(1).execute()
        if existing_r.data:
            sb.table("support_admins").update(fields).eq("user_id", int(uid)).execute()
        else:
            fields["added_at"] = datetime.utcnow().isoformat()
            sb.table("support_admins").insert(fields).execute()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/admin-users/<int:uid>', methods=['DELETE', 'OPTIONS'])
@require_superadmin
def admin_user_item(uid):
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        existing = sb.table("support_admins").select("user_id").eq("user_id", uid).limit(1).execute()
        if not existing.data:
            return jsonify({"success": False, "error": "admin not found"}), 404
        sb.table("support_admins").update({"is_active": False}).eq("user_id", uid).execute()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/payments/<int:pay_id>/register_receipt', methods=['POST', 'OPTIONS'])
@require_perm("edit_finance")
def register_receipt(pay_id):
    """Пометить чек оформленным + опционально уведомить пользователя."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        body = request.get_json(silent=True) or {}
        receipt_url = (body.get('receipt_url') or '').strip() or None
        send_notif = bool(body.get('send_sms') or body.get('send_notification'))

        pay_r = sb.table("payments").select("*").eq("id", pay_id).limit(1).execute()
        if not pay_r.data:
            return jsonify({"success": False, "error": "payment not found"}), 404
        p = pay_r.data[0]

        upd = {
            "receipt_status": "registered",
            "receipt_registered_at": datetime.utcnow().isoformat(),
        }
        if receipt_url:
            upd["receipt_url"] = receipt_url

        sb.table("payments").update(upd).eq("id", pay_id).execute()

        delivered = False
        if send_notif and p.get("user_id"):
            paid_date = (p.get("paid_at") or p.get("created_at") or "")[:10]
            amount = p.get("amount", "")
            msg = f"✅ Чек за подписку TuVPN оформлен!\n\nСумма: {amount}₽, дата: {paid_date}."
            if receipt_url:
                msg += f"\n\n📄 Ссылка на чек: {receipt_url}"
            msg += "\n\nСпасибо, что с нами! ❤️"
            delivered = notify_user(int(p["user_id"]), msg)

        return jsonify({"success": True, "delivered": delivered})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


def _user_id_match_parts(digits: str) -> list:
    """Точный id и все id, которые начинаются с набранных цифр."""
    digits = digits.strip()
    if not digits.isdigit():
        return []
    parts = [f"user_id.eq.{digits}"]
    for extra in range(1, max(0, 13 - len(digits))):
        lo = int(digits + ("0" * extra))
        hi = int(digits + ("9" * extra))
        parts.append(f"and(user_id.gte.{lo},user_id.lte.{hi})")
    return parts


def _search_or_clause(fields, search: str) -> str:
    """OR: имя, фамилия, ник (с @ и без) и Telegram ID, включая начало ID."""
    raw = search.strip()
    if raw.startswith("@"):
        raw = raw[1:]
    safe = raw.replace(",", " ").replace("%", "").replace("(", "").replace(")", "").strip()
    parts = [f"{f}.ilike.%{safe}%" for f in fields]
    if raw.isdigit():
        parts = _user_id_match_parts(raw) + parts
    return ",".join(parts)


@app.route('/admin-api/users_list', methods=['GET', 'OPTIONS'])
@require_perm("view_users")
def users_list():
    """Серверная пагинация/фильтрация/поиск для страницы «Пользователи» —
    раньше весь список грузился целиком и листался на фронте. limit/offset
    + фильтры считаются на бэке; кросс-табличные фильтры (активная подписка,
    платили ли, есть ли устройство, привёл ли рефералов) по очереди достают
    id-множество из нужной таблицы и сужают запрос .in_()/.not_.in_().
    При текущем масштабе проекта (не миллионы юзеров) это достаточно быстро;
    если вырастет — см. AUDIT.md, напрашивается Postgres VIEW/RPC."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        page = max(0, int(request.args.get('page', 0)))
        limit = min(200, max(1, int(request.args.get('limit', 50))))
        search = (request.args.get('search') or '').strip()
        filt = request.args.get('filter', 'all')
        campaign = request.args.get('campaign', 'all')
        now_iso = datetime.utcnow().isoformat()

        q = sb.table('users').select('*', count='exact')

        if campaign == 'direct':
            q = q.is_('campaign_code', 'null')
        elif campaign != 'all':
            q = q.eq('campaign_code', campaign)

        if filt == 'new_7d':
            q = q.gte('created_at', (datetime.utcnow() - timedelta(days=7)).isoformat())
        elif filt == 'referred':
            q = q.not_.is_('referrer_id', 'null')
        elif filt == 'bonus':
            q = q.gt('bonus_days', 0)
        elif filt == 'active':
            r = sb.table('subscriptions').select('user_id').eq('status', 'active').gt('expires_at', now_iso).execute()
            ids = list({row['user_id'] for row in (r.data or [])})
            if not ids:
                return jsonify({"success": True, "data": [], "total": 0})
            q = q.in_('user_id', ids)
        elif filt == 'none':
            r = sb.table('subscriptions').select('user_id').eq('status', 'active').gt('expires_at', now_iso).execute()
            ids = list({row['user_id'] for row in (r.data or [])})
            if ids:
                q = q.not_.in_('user_id', ids)
        elif filt == 'paid':
            r = sb.table('payments').select('user_id').eq('status', 'succeeded').execute()
            ids = list({row['user_id'] for row in (r.data or [])})
            if not ids:
                return jsonify({"success": True, "data": [], "total": 0})
            q = q.in_('user_id', ids)
        elif filt == 'trial_only':
            r = sb.table('payments').select('user_id').eq('status', 'succeeded').execute()
            ids = list({row['user_id'] for row in (r.data or [])})
            if ids:
                q = q.not_.in_('user_id', ids)
        elif filt == 'no_device':
            r = sb.table('user_devices').select('user_id').eq('is_active', True).execute()
            ids = list({row['user_id'] for row in (r.data or [])})
            if ids:
                q = q.not_.in_('user_id', ids)
        elif filt == 'is_referrer':
            r = sb.table('referrals').select('referrer_id').execute()
            ids = list({row['referrer_id'] for row in (r.data or [])})
            if not ids:
                return jsonify({"success": True, "data": [], "total": 0})
            q = q.in_('user_id', ids)

        if search:
            q = q.or_(_search_or_clause(['username', 'first_name', 'last_name'], search))

        q = q.order('created_at', desc=True).range(page * limit, page * limit + limit - 1)
        r = q.execute()
        return jsonify({"success": True, "data": r.data or [], "total": r.count or 0})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/subs_list', methods=['GET', 'OPTIONS'])
@require_perm("view_users")
def subs_list():
    """Серверная пагинация для страницы «Подписки» — тот же принцип, что и
    users_list. Поиск по имени идёт через users (у subscriptions нет текстовых
    полей для имени), остальное — прямые колонки subscriptions."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        page = max(0, int(request.args.get('page', 0)))
        limit = min(200, max(1, int(request.args.get('limit', 50))))
        search = (request.args.get('search') or '').strip()
        f = request.args.get('filter', 'active')
        dev = request.args.get('devices', 'all')
        extra = request.args.get('extra', 'all')
        now = datetime.utcnow()
        now_iso = now.isoformat()
        today = now.strftime('%Y-%m-%d')

        q = sb.table('subscriptions').select('*', count='exact')

        if f == 'active':
            q = q.eq('status', 'active').gt('expires_at', now_iso)
        elif f == 'today':
            q = q.eq('status', 'active').gte('expires_at', today + 'T00:00:00').lt('expires_at', today + 'T23:59:59.999999')
        elif f == 'expiring':
            q = q.eq('status', 'active').gte('expires_at', now_iso).lte('expires_at', (now + timedelta(days=3)).isoformat())
        elif f == 'expired':
            q = q.or_(f'status.neq.active,expires_at.lte.{now_iso}')

        if dev != 'all':
            q = q.eq('devices', int(dev))

        if extra == 'long_term':
            q = q.gte('expires_at', (now + timedelta(days=90)).isoformat())
        elif extra == 'no_device':
            r = sb.table('user_devices').select('user_id').eq('is_active', True).execute()
            ids = list({row['user_id'] for row in (r.data or [])})
            if ids:
                q = q.not_.in_('user_id', ids)
        elif extra == 'multi':
            # Считаем, у кого 2+ записей в subscriptions — SDK не делает GROUP BY,
            # собираем счётчик в Python по всем id (таблица подписок, не вся БД).
            all_r = sb.table('subscriptions').select('user_id').execute()
            counts = {}
            for row in (all_r.data or []):
                counts[row['user_id']] = counts.get(row['user_id'], 0) + 1
            ids = [uid for uid, c in counts.items() if c >= 2]
            if not ids:
                return jsonify({"success": True, "data": [], "total": 0})
            q = q.in_('user_id', ids)

        if search:
            su = sb.table('users').select('user_id').or_(_search_or_clause(['username', 'first_name', 'last_name'], search)).execute()
            ids = [row['user_id'] for row in (su.data or [])]
            if search.strip().isdigit():
                ids.append(int(search.strip()))
            if not ids:
                return jsonify({"success": True, "data": [], "total": 0})
            q = q.in_('user_id', list(set(ids)))

        q = q.order('expires_at', desc=False).range(page * limit, page * limit + limit - 1)
        r = q.execute()
        return jsonify({"success": True, "data": r.data or [], "total": r.count or 0})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/payments_list', methods=['GET', 'OPTIONS'])
@require_perm("view_finance")
def payments_list():
    """Серверная пагинация для страницы «Платежи». Все фильтры — прямые
    колонки payments, join не нужен (в отличие от users_list/subs_list)."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        page = max(0, int(request.args.get('page', 0)))
        limit = min(200, max(1, int(request.args.get('limit', 50))))
        search = (request.args.get('search') or '').strip()
        f = request.args.get('filter', 'all')
        rf = request.args.get('receipt_filter', 'all')

        q = sb.table('payments').select('*', count='exact')
        if f != 'all':
            q = q.eq('status', f)
        if rf == 'pending':
            q = q.eq('status', 'succeeded').not_.in_('receipt_status', ['registered', 'not_required'])
        elif rf == 'registered':
            q = q.eq('receipt_status', 'registered')
        if search:
            safe = search.replace(",", " ").replace("%", "").strip()
            if safe.startswith("@"):
                safe = safe[1:]
            parts = [f'email.ilike.%{safe}%', f'provider_payment_id.ilike.%{safe}%']
            su = sb.table('users').select('user_id').or_(
                _search_or_clause(['username', 'first_name', 'last_name'], search)
            ).limit(200).execute()
            ids = [row['user_id'] for row in (su.data or [])]
            if ids:
                parts.append("user_id.in.(" + ",".join(str(i) for i in ids) + ")")
            elif safe.isdigit():
                parts.extend(_user_id_match_parts(safe))
            q = q.or_(",".join(parts))

        q = q.order('created_at', desc=True).range(page * limit, page * limit + limit - 1)
        r = q.execute()
        return jsonify({"success": True, "data": r.data or [], "total": r.count or 0})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/export/csv', methods=['GET', 'OPTIONS'])
@require_perm("view_users")
def export_csv():
    """Экспорт данных в CSV: ?type=payments|users|subscriptions"""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    import csv, io
    t = request.args.get("type", "payments")
    try:
        if t == "payments":
            r = sb.table("payments").select("*").order("created_at", desc=True).limit(5000).execute()
            fields = ["id", "created_at", "user_id", "amount", "currency", "status", "devices", "months", "email", "provider_payment_id", "receipt_status", "campaign_code"]
        elif t == "users":
            r = sb.table("users").select("*").order("created_at", desc=True).limit(5000).execute()
            fields = ["user_id", "username", "first_name", "last_name", "created_at", "bonus_days", "referrer_id", "campaign_code"]
        elif t == "subscriptions":
            r = sb.table("subscriptions").select("*").order("created_at", desc=True).limit(5000).execute()
            fields = ["id", "user_id", "devices", "status", "started_at", "expires_at", "sub_url"]
        else:
            return jsonify({"success": False, "error": "unknown type"}), 400

        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        for row in (r.data or []):
            writer.writerow({f: row.get(f, "") for f in fields})
        csv_bytes = output.getvalue().encode("utf-8-sig")
        return Response(
            csv_bytes,
            mimetype="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{t}_{datetime.utcnow().strftime("%Y%m%d")}.csv"'},
        )
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


def _rollback_granted_days(payment_row: dict, meta: dict):
    """Забирает дни, которые дала эта оплата. Если срок ушёл в прошлое — выключает VPN."""
    uid = payment_row.get("user_id") or (meta or {}).get("user_id")
    if not uid:
        return
    uid = int(uid)
    days = 0
    try:
        days = int((meta or {}).get("granted_days") or 0)
    except (TypeError, ValueError):
        days = 0
    if days <= 0:
        months = payment_row.get("months") or (meta or {}).get("months") or 0
        days = _tariff_days(months)
        try:
            days += int((meta or {}).get("bonus_days_from_promo") or 0)
        except (TypeError, ValueError):
            pass
    sub_r = sb.table("subscriptions").select("*").eq("user_id", uid).eq("status", "active").limit(1).execute()
    now = datetime.utcnow()
    if sub_r.data:
        sub = sub_r.data[0]
        exp = _parse_utc_naive(sub.get("expires_at")) or now
        new_exp = exp - timedelta(days=max(days, 0))
        url_s = sub.get("sub_url") or ""
        client_uuid = url_s.split("/sub/")[-1].strip() if "/sub/" in url_s else ""
        if new_exp <= now:
            if client_uuid:
                for server in get_active_servers():
                    try:
                        xui_disable_client_on_server(server, client_uuid, enable=False)
                    except Exception as e:
                        app.logger.error(f"refund disable {server.get('code')}: {e}")
            sb.table("subscriptions").update({
                "status": "inactive",
                "expires_at": now.isoformat(),
            }).eq("id", sub["id"]).execute()
        else:
            expire_ms = int(new_exp.timestamp() * 1000)
            devices = int(sub.get("devices") or 1)
            if client_uuid:
                for server in get_active_servers():
                    try:
                        xui_update_client_on_server(server, client_uuid, uid, devices, expire_ms)
                    except Exception as e:
                        app.logger.error(f"refund update {server.get('code')}: {e}")
            sb.table("subscriptions").update({"expires_at": new_exp.isoformat()}).eq("id", sub["id"]).execute()
    done = dict(meta or {})
    done["refunded"] = True
    sb.table("payments").update({
        "status": "refunded",
        "metadata": done,
        "updated_at": datetime.now().isoformat(),
    }).eq("provider_payment_id", payment_row.get("provider_payment_id")).execute()


def _handle_yookassa_refund(body: dict):
    obj = body.get("object") or {}
    payment_id = obj.get("payment_id")
    if not payment_id:
        return jsonify({"error": "no payment_id"}), 400
    row_r = sb.table("payments").select("*").eq("provider_payment_id", payment_id).limit(1).execute()
    if not row_r.data:
        return jsonify({"ok": True}), 200
    row = row_r.data[0]
    meta = row.get("metadata") or {}
    if not isinstance(meta, dict):
        meta = {}
    if meta.get("fulfilled") and not meta.get("refunded"):
        _rollback_granted_days(row, meta)
        app.logger.info(f"[refund] Откат подписки по возврату {payment_id}")
    return jsonify({"ok": True}), 200


@app.route('/yookassa/webhook', methods=['POST'])
def yookassa_webhook():
    """Обработка уведомлений от ЮКассы об оплате."""
    import yookassa_client
    from datetime import datetime
    client_ip = request.headers.get('X-Real-IP') or request.headers.get('X-Forwarded-For', '').split(',')[0].strip() or request.remote_addr
    if not yookassa_client.is_yookassa_ip(client_ip):
        app.logger.warning(f"Webhook от не-ЮКасса IP: {client_ip}")
        return jsonify({"error": "forbidden"}), 403

    body = request.json or {}
    if (body.get("event") or "") == "refund.succeeded":
        return _handle_yookassa_refund(body)
    parsed = yookassa_client.parse_webhook(body)
    if not parsed:
        return jsonify({"error": "bad_payload"}), 400

    payment_id = parsed["payment_id"]
    event = parsed["event"]
    metadata = parsed["metadata"] or {}
    app.logger.info(f"Webhook ЮКассы: event={event}, payment_id={payment_id}")

    # === YOOKASSA WEBHOOK SECURITY ===
    # 1) Двойная сверка через API ЮКассы — нельзя доверять только webhook body
    verified = yookassa_client.get_payment_info(payment_id)
    if not verified:
        app.logger.error(f"[SECURITY] Не удалось верифицировать платёж {payment_id} через API ЮКассы — отклоняем")
        return jsonify({"error": "verification_failed"}), 403
    # Сверяем что статус, сумма и metadata совпадают
    if verified.get("status") != parsed.get("status"):
        app.logger.error(f"[SECURITY] Status mismatch для {payment_id}: webhook={parsed.get('status')}, api={verified.get('status')}")
        return jsonify({"error": "status_mismatch"}), 403
    try:
        if abs(float(verified.get("amount") or 0) - float(parsed.get("amount") or 0)) > 0.01:
            app.logger.error(f"[SECURITY] Amount mismatch для {payment_id}: webhook={parsed.get('amount')}, api={verified.get('amount')}")
            return jsonify({"error": "amount_mismatch"}), 403
    except Exception:
        pass
    verified_meta = verified.get("metadata") or {}
    if str(verified_meta.get("user_id") or "") != str(metadata.get("user_id") or ""):
        app.logger.error(f"[SECURITY] user_id mismatch для {payment_id}: webhook={metadata.get('user_id')}, api={verified_meta.get('user_id')}")
        return jsonify({"error": "user_id_mismatch"}), 403
    # Используем metadata из API, не из webhook — API source of truth
    metadata = verified_meta or metadata

    # 2) Повтор вебхука пропускаем только если подписка уже выдана.
    # paid_at сам по себе не доказательство: раньше его писали до выдачи,
    # и сбой issue_subscription навсегда оставлял оплату без VPN.
    existing = sb.table("payments").select("*").eq("provider_payment_id", payment_id).limit(1).execute()
    existing_row = existing.data[0] if existing.data else None
    existing_meta = (existing_row or {}).get("metadata") or {}
    if not isinstance(existing_meta, dict):
        existing_meta = {}
    legacy_done = (
        existing_row
        and existing_row.get("status") == "succeeded"
        and existing_row.get("paid_at")
        and "fulfilled" not in existing_meta
    )
    if existing_meta.get("fulfilled") or legacy_done:
        if (
            existing_meta.get("fulfilled")
            and not existing_meta.get("refunded")
            and (event in ("payment.canceled", "payment.failed") or parsed.get("status") == "canceled")
        ):
            _rollback_granted_days(existing_row, existing_meta)
            app.logger.info(f"[refund] Откат выданных дней по отмене {payment_id}")
        else:
            app.logger.info(f"[idempotency] Payment {payment_id} уже выдан — повтор без выдачи")
        return jsonify({"ok": True}), 200

    # 3) Сумма не ниже тарифа минус процентный промокод из БД.
    # Порог «50% от цены» отрезал честные скидки и при этом не был подключён:
    # PRICES искали в config.py, где их нет.
    if parsed.get("status") == "succeeded":
        expected_price = _expected_charge_rub(metadata)
        if expected_price is not None:
            paid = float(verified.get("amount") or 0)
            if paid + 0.01 < expected_price:
                app.logger.error(
                    f"[SECURITY] Price too low for {payment_id}: paid={paid}, expected={expected_price}"
                )
                return jsonify({"error": "price_below_minimum"}), 403
    # === END YOOKASSA WEBHOOK SECURITY ===


    # Платёж пишем сразу, но succeeded/paid_at — только после успешной выдачи.
    pay_status = parsed["status"]
    if pay_status == "succeeded":
        pay_status = "processing"
    payment_row = {
        "provider": "yookassa",
        "provider_payment_id": payment_id,
        "user_id": int(metadata.get("user_id")) if metadata.get("user_id") else None,
        "amount": parsed["amount"],
        "currency": parsed["currency"],
        "status": pay_status,
        "payment_method": parsed.get("payment_method"),
        "email": metadata.get("email"),
        "devices": int(metadata.get("devices")) if metadata.get("devices") else None,
        "months": int(metadata.get("months")) if metadata.get("months") else None,
        "metadata": metadata,
        "updated_at": datetime.now().isoformat(),
    }
    if existing_row:
        sb.table("payments").update(payment_row).eq("provider_payment_id", payment_id).execute()
    else:
        sb.table("payments").insert(payment_row).execute()

    # Обработка отмены платежа (П.13)
    if event in ("payment.canceled", "payment.failed") or parsed.get("status") == "canceled":
        uid_str = metadata.get("user_id")
        if uid_str:
            try:
                notify_user(int(uid_str),
                    "❌ <b>Платёж не прошёл</b>\n\n"
                    "Оплата была отменена или произошла ошибка. "
                    "Попробуйте ещё раз или выберите другой способ оплаты.",
                    reply_markup={"inline_keyboard": [[{"text": "🛒 Попробовать снова", "callback_data": "buy"}]]})
            except Exception as e:
                app.logger.error(f"Не удалось уведомить о cancel payment: {e}")
        return jsonify({"ok": True}), 200

    # Статус waiting_for_capture — просто обновили запись в БД, ничего не делаем
    if parsed.get("status") == "waiting_for_capture":
        return jsonify({"ok": True}), 200

    if event == "payment.succeeded" and parsed["status"] == "succeeded":
        try:
            uid = int(metadata.get("user_id"))
            # Campaign attribution: copy campaign_code from user to payment
            campaign_code = None
            try:
                user_r = sb.table("users").select("campaign_code").eq("user_id", uid).limit(1).execute()
                if user_r.data and user_r.data[0].get("campaign_code"):
                    campaign_code = user_r.data[0]["campaign_code"]
                    # Update payment record with campaign attribution
                    sb.table("payments").update({"campaign_code": campaign_code}).eq("provider_payment_id", payment_id).execute()
                    app.logger.info(f"Payment {payment_id} attributed to campaign {campaign_code}")
            except Exception as e:
                app.logger.error(f"Campaign attribution error: {e}")
            devices = int(metadata.get("devices"))
            months = int(metadata.get("months"))
            if _tariff_rub(devices, months) is None:
                app.logger.error(f"Неизвестный тариф {devices} уст. / {months} мес. для {payment_id}")
                return jsonify({"error": "unknown_tariff"}), 400
            email = metadata.get("email", "—")
            days = _tariff_days(months)
            from tariffs import month_label
            months_label = month_label(months)

            # Промокод — добавляем бонусные дни (если type=days)
            promo_id = metadata.get("promo_id")
            promo_code = metadata.get("promo_code")
            promo_type = metadata.get("promo_type")
            promo_value = metadata.get("promo_value")
            try:
                bonus_days_from_promo = int(metadata.get("bonus_days_from_promo", 0) or 0)
            except (TypeError, ValueError):
                bonus_days_from_promo = 0
            if bonus_days_from_promo > 0:
                days += bonus_days_from_promo
                app.logger.info(f"Промокод {promo_code} даёт +{bonus_days_from_promo} дн. user_id={uid}")

            result = issue_subscription(uid, devices, days)
            app.logger.info(f"Выдача подписки по платежу {payment_id}: {result}")
            if not result.get("success"):
                app.logger.error(f"Выдача не удалась для {payment_id}: {result}")
                return jsonify({"error": "issue_failed"}), 500
            done_meta = dict(metadata)
            done_meta["fulfilled"] = True
            done_meta["granted_days"] = days
            sb.table("payments").update({
                "status": "succeeded",
                "paid_at": datetime.now().isoformat(),
                "metadata": done_meta,
                "updated_at": datetime.now().isoformat(),
            }).eq("provider_payment_id", payment_id).execute()

            # Записываем использование промокода (после успешной выдачи)
            if promo_id and result.get("success"):
                try:
                    promo_id_int = int(promo_id)
                    # Получаем internal payment_id из нашей таблицы
                    pay_row = sb.table("payments").select("id, amount").eq("provider_payment_id", payment_id).limit(1).execute()
                    internal_pay_id = pay_row.data[0]["id"] if pay_row.data else None

                    # applied_value — что фактически дал промокод
                    if promo_type == "percent":
                        # Скидка в рублях = base_price - final_price (final_price = amount платежа)
                        try:
                            base_price = float(parsed["amount"]) / (1 - int(promo_value) / 100)
                            applied_value = round(base_price - float(parsed["amount"]), 2)
                        except Exception:
                            applied_value = None
                    else:  # days
                        applied_value = bonus_days_from_promo

                    # Проверяем allow_multiple_uses для правила идемпотентности
                    promo_flags = sb.table("promocodes").select("allow_multiple_uses").eq("id", promo_id_int).limit(1).execute()
                    allow_multiple = (promo_flags.data[0].get("allow_multiple_uses") if promo_flags.data else False) or False

                    # Идемпотентность: не дублируем запись в рамках одного платежа (П.5)
                    # Если allow_multiple_uses=True — проверяем только по payment_id (дублирование webhook)
                    # Если allow_multiple_uses=False — проверяем по user_id (одна запись на пользователя)
                    pay_row_check = sb.table("payments").select("id").eq("provider_payment_id", payment_id).limit(1).execute()
                    internal_pay_id_check = pay_row_check.data[0]["id"] if pay_row_check.data else None
                    if allow_multiple:
                        already_used = sb.table("promocode_uses").select("id").eq("promocode_id", promo_id_int).eq("payment_id", internal_pay_id_check).limit(1).execute() if internal_pay_id_check else type('', (), {'data': []})()
                    else:
                        already_used = sb.table("promocode_uses").select("id").eq("promocode_id", promo_id_int).eq("user_id", uid).limit(1).execute()

                    if already_used.data:
                        app.logger.info(f"Промокод {promo_code} уже был записан для user_id={uid} — пропускаем")
                    else:
                        # Атомарная проверка лимита: читаем текущее состояние + условное обновление
                        promo_cur = sb.table("promocodes").select("uses_count, max_uses").eq("id", promo_id_int).limit(1).execute()
                        if promo_cur.data:
                            pc = promo_cur.data[0]
                            cur_uses = (pc.get("uses_count") or 0)
                            max_uses = pc.get("max_uses")
                            if max_uses and cur_uses >= max_uses:
                                app.logger.warning(f"Промокод {promo_code} уже исчерпан (race condition): {cur_uses}/{max_uses}")
                            else:
                                sb.table("promocode_uses").insert({
                                    "promocode_id": promo_id_int,
                                    "user_id": uid,
                                    "payment_id": internal_pay_id,
                                    "applied_value": applied_value,
                                }).execute()
                                # Условное обновление: только если uses_count не изменился (оптимистичная блокировка)
                                upd = sb.table("promocodes").update({"uses_count": cur_uses + 1}).eq("id", promo_id_int).eq("uses_count", cur_uses).execute()
                                if not upd.data:
                                    # Другой webhook успел обновить — просто логируем
                                    app.logger.warning(f"Промокод {promo_code}: race condition при инкременте, проверьте вручную")
                                app.logger.info(f"Промокод {promo_code} зафиксирован для user_id={uid}")
                except Exception as e:
                    app.logger.error(f"Не удалось записать использование промокода: {e}")

            # Реферальный бонус — рефереру +7 дней за оплату другом
            try:
                user_row = sb.table("users").select("referrer_id, username").eq("user_id", uid).limit(1).execute()
                referrer_id = (user_row.data[0].get("referrer_id") if user_row.data else None)
                username = (user_row.data[0].get("username") if user_row.data else None)
                if referrer_id and referrer_id != uid:
                    apply_referral_bonus(referrer_id, 7, f"Друг оплатил подписку")
                    app.logger.info(f"Реф.бонус 7 дней начислен реферу {referrer_id} за оплату user_id={uid}")
            except Exception as e:
                app.logger.error(f"Ошибка начисления реф.бонуса: {e}")
                username = None

            if result.get("success"):
                # Короткое уведомление пользователю — без ссылки, она в боте
                user_text = (
                    f"✅ <b>Оплата прошла!</b>\n\n"
                    f"Подписка активирована. Откройте раздел «Подключиться» в боте — там ваша ссылка и инструкция."
                )
                notify_user(uid, user_text)

                # Какой по счёту это успешный платёж у юзера (считаем вместе с текущим)
                try:
                    pay_count_r = sb.table("payments").select("id", count="exact").eq("user_id", uid).eq("status", "succeeded").execute()
                    payment_no = pay_count_r.count or 1
                except Exception:
                    payment_no = None

                # Уведомление админам о новой оплате + напоминание про чек
                username_line = f"🏷 Username: @{_html.escape(str(username))}\n" if username else ""
                payment_no_line = f"🔢 Платёж по счёту: <b>{_ru_ordinal(payment_no)}</b>\n" if payment_no else ""
                admin_text = (
                    f"💰 <b>Новая оплата!</b>\n\n"
                    f"👤 user_id: <code>{uid}</code>\n"
                    f"{username_line}"
                    f"📦 {months_label}, {devices} уст.\n"
                    f"💵 Сумма: <b>{parsed['amount']} ₽</b>\n"
                    f"📧 Email: <code>{_html.escape(str(email))}</code>\n"
                    f"🆔 Платёж: <code>{_html.escape(str(payment_id))}</code>\n"
                    f"{payment_no_line}"
                    f"\n⚠️ Не забудь сформировать чек в «Мой налог»"
                )
                try:
                    notify_user(SUPERADMIN_ID, admin_text)
                except Exception as e:
                    app.logger.error(f"Не удалось уведомить суперадмина: {e}")
        except Exception as e:
            app.logger.error(f"Ошибка выдачи подписки по {payment_id}: {e}")
            # 500 — ЮКасса повторит вебхук. fulfilled ещё не стоит, выдача произойдёт снова.
            return jsonify({"error": "issue_failed"}), 500

    return jsonify({"ok": True}), 200



# ──────────────────────────────────────────────────────────────────────
# AUTO-INSTALL SERVER ENDPOINTS
# ──────────────────────────────────────────────────────────────────────

_CODE_SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,30}[a-z0-9]$')

# Страны для кнопки «Добавить сервер». Клиент шлёт только код.
_INSTALL_COUNTRIES = {
    "FI": ("Финляндия", "🇫🇮"), "NL": ("Нидерланды", "🇳🇱"), "DE": ("Германия", "🇩🇪"),
    "SE": ("Швеция", "🇸🇪"), "FR": ("Франция", "🇫🇷"), "GB": ("Великобритания", "🇬🇧"),
    "US": ("США", "🇺🇸"), "CA": ("Канада", "🇨🇦"), "ES": ("Испания", "🇪🇸"),
    "IT": ("Италия", "🇮🇹"), "PL": ("Польша", "🇵🇱"), "CH": ("Швейцария", "🇨🇭"),
    "AT": ("Австрия", "🇦🇹"), "NO": ("Норвегия", "🇳🇴"), "DK": ("Дания", "🇩🇰"),
    "IE": ("Ирландия", "🇮🇪"), "BE": ("Бельгия", "🇧🇪"), "CZ": ("Чехия", "🇨🇿"),
    "LV": ("Латвия", "🇱🇻"), "LT": ("Литва", "🇱🇹"), "EE": ("Эстония", "🇪🇪"),
    "TR": ("Турция", "🇹🇷"), "AE": ("ОАЭ", "🇦🇪"), "JP": ("Япония", "🇯🇵"),
    "SG": ("Сингапур", "🇸🇬"), "HK": ("Гонконг", "🇭🇰"), "KR": ("Ю.Корея", "🇰🇷"),
    "IN": ("Индия", "🇮🇳"), "BR": ("Бразилия", "🇧🇷"), "AU": ("Австралия", "🇦🇺"),
    "KZ": ("Казахстан", "🇰🇿"), "AM": ("Армения", "🇦🇲"), "GE": ("Грузия", "🇬🇪"),
    "RU": ("Россия", "🇷🇺"), "UA": ("Украина", "🇺🇦"), "RS": ("Сербия", "🇷🇸"),
    "RO": ("Румыния", "🇷🇴"), "BG": ("Болгария", "🇧🇬"), "HU": ("Венгрия", "🇭🇺"),
    "PT": ("Португалия", "🇵🇹"), "GR": ("Греция", "🇬🇷"), "IS": ("Исландия", "🇮🇸"),
}


@app.route('/admin-api/install_server', methods=['POST', 'OPTIONS'])
@require_superadmin
def install_server_start():
    """Стартует автоматическую установку нового сервера.
    Body JSON:
      server_ip, ssh_password, country_name, country_flag, country_code, code_slug,
      [ssh_port=22], [sort_order=99]
    Returns: {success, install_uuid}
    """
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        data = request.json or {}
        if not data.get("server_ip") or not data.get("ssh_password"):
            return jsonify({"success": False, "error": "Нужны IP и пароль root"}), 400
        # code_slug идёт в shell-команду (hostnamectl). Префикс by- — сервер обхода (gRPC).
        if data.get("code_slug"):
            if not data.get("country_name") or not data.get("country_flag") or not data.get("country_code"):
                return jsonify({"success": False, "error": "missing country fields"}), 400
            if not _CODE_SLUG_RE.match(data["code_slug"]):
                return jsonify({"success": False, "error": "code_slug: только a-z, 0-9, дефис, 2-32 символа"}), 400
        else:
            cc = str(data.get("country_code") or "").upper()
            country = _INSTALL_COUNTRIES.get(cc)
            if not country:
                return jsonify({"success": False, "error": "Выберите страну"}), 400
            profile = (data.get("profile") or "normal").strip()
            if profile not in ("normal", "bypass"):
                return jsonify({"success": False, "error": "profile: normal или bypass"}), 400
            name, flag = country
            if profile == "bypass":
                name = f"{name} · Обход"
            suffix = uuid.uuid4().hex[:4]
            slug = f"by-{cc.lower()}-{suffix}" if profile == "bypass" else f"{cc.lower()}-{suffix}"
            data = dict(data)
            data.update({
                "country_code": cc,
                "country_name": name,
                "country_flag": flag,
                "code_slug": slug,
            })

        # Создаём запись в БД
        install_uuid = create_installation(
            sb_client=sb,
            server_ip=data["server_ip"],
            country_name=data["country_name"],
            country_flag=data["country_flag"],
            country_code=data["country_code"],
            code_slug=data["code_slug"],
            sort_order=int(data.get("sort_order") or 99),
            ssh_port=int(data.get("ssh_port") or 22),
        )

        # Стартуем поток установки
        start_installation_thread(
            sb_client=sb,
            install_uuid=install_uuid,
            ssh_password=data["ssh_password"],
            logger=app.logger,
        )

        return jsonify({"success": True, "install_uuid": install_uuid})
    except Exception as e:
        app.logger.error(f"install_server_start error: {e}")
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/install_server/<install_uuid>/status', methods=['GET', 'OPTIONS'])
@require_superadmin
def install_server_status(install_uuid):
    """Возвращает текущее состояние установки.
    Для polling фронтом каждые 1-2 сек.
    """
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        r = sb.table("server_installations").select("*").eq("install_uuid", install_uuid).limit(1).execute()
        if not r.data:
            return jsonify({"success": False, "error": "not found"}), 404
        row = _strip_install_secrets(r.data[0])

        return jsonify({"success": True, "data": row})
    except Exception as e:
        app.logger.error(f"install_server_status error: {e}")
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/install_server/<install_uuid>/select_target', methods=['POST', 'OPTIONS'])
@require_superadmin
def install_server_select_target(install_uuid):
    """Админ выбрал Reality target. Сохраняем выбор и перезапускаем поток установки.
    Body JSON: { target: "chat.deepseek.com", ssh_password: "..." }
    """
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        data = request.json or {}
        target = data.get("target")
        ssh_password = data.get("ssh_password")
        if not target:
            return jsonify({"success": False, "error": "target is required"}), 400
        # target идёт в shell-команду на сервере (_apply_reality_target) — разрешаем
        # только проверенные кандидаты из REALITY_TARGET_CANDIDATES, никогда произвольную строку.
        if target not in REALITY_TARGET_CANDIDATES:
            return jsonify({"success": False, "error": "target не из списка проверенных кандидатов"}), 400
        if not ssh_password:
            return jsonify({"success": False, "error": "ssh_password is required for continuation"}), 400

        # Проверяем что установка существует и в правильном статусе
        r = sb.table("server_installations").select("*").eq("install_uuid", install_uuid).limit(1).execute()
        if not r.data:
            return jsonify({"success": False, "error": "installation not found"}), 404
        row = r.data[0]
        if row.get("status") != "awaiting_target":
            return jsonify({"success": False, "error": f"wrong status: {row.get('status')}"}), 400

        # Сохраняем выбор и перезапускаем установку
        sb.table("server_installations").update({
            "selected_target": target,
            "status": "pending",
        }).eq("install_uuid", install_uuid).execute()

        start_installation_thread(
            sb_client=sb,
            install_uuid=install_uuid,
            ssh_password=ssh_password,
            logger=app.logger,
        )

        return jsonify({"success": True, "message": "Установка продолжена"})
    except Exception as e:
        app.logger.error(f"install_server_select_target error: {e}")
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/installations', methods=['GET', 'OPTIONS'])
@require_superadmin
def installations_list():
    """Список последних установок (для отображения истории/активных)."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        r = sb.table("server_installations").select(
            "id, install_uuid, server_ip, country_name, country_flag, code_slug, "
            "status, current_step, progress_percent, error_message, "
            "started_at, completed_at, final_server_id"
        ).order("started_at", desc=True).limit(20).execute()
        return jsonify({"success": True, "data": r.data or []})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/reality_target_candidates', methods=['GET', 'OPTIONS'])
@require_superadmin
def reality_target_candidates():
    """Возвращает справочный список Reality target кандидатов."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    return jsonify({"success": True, "data": REALITY_TARGET_CANDIDATES})




# === ADMIN AUTH BLOCK ===
import secrets as _secrets
import time as _time
from threading import Lock as _LockCls

try:
    from config import ADMIN_TG_IDS, ADMIN_SESSION_DAYS, ADMIN_LOGIN_TOKEN_MINUTES
except ImportError:
    ADMIN_TG_IDS = [784871620, 1027228622]
    ADMIN_SESSION_DAYS = 7
    ADMIN_LOGIN_TOKEN_MINUTES = 10

# --- OTP store (in-memory, Flask single-process) ---
_otp_store: dict = {}   # {tg_id: {code, expires, attempts, next_allowed}}
_otp_mutex = _LockCls()
OTP_TTL_SEC = 300        # 5 минут
OTP_MAX_ATTEMPTS = 5
OTP_COOLDOWN_SEC = 60    # 1 минута между запросами кода


def _now_utc():
    return datetime.utcnow()


def _iso(dt):
    return dt.isoformat()


def _get_client_ip():
    # Берём X-Forwarded-For если есть (nginx), иначе remote_addr
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.remote_addr or ""


def get_session_by_token(session_token: str):
    """Вернуть валидную (не отозванную, не истёкшую) сессию или None."""
    if not session_token:
        return None
    try:
        r = sb.table("admin_sessions").select("*").eq("session_token", session_token).limit(1).execute()
        if not r.data:
            return None
        s = r.data[0]
        if s.get("is_revoked"):
            return None
        exp_raw = s.get("expires_at")
        try:
            exp = datetime.fromisoformat(exp_raw.replace("Z", "+00:00")).replace(tzinfo=None)
        except Exception:
            return None
        if exp <= _now_utc():
            return None
        # Проверяем что tg_id всё ещё в whitelist (если убрали из конфига — выкидываем)
        if int(s.get("tg_id") or 0) not in ADMIN_TG_IDS:
            return None
        return s
    except Exception as e:
        print(f"get_session_by_token error: {e}")
        return None


def touch_session(session_id: int):
    """Обновляет last_used_at."""
    try:
        sb.table("admin_sessions").update({"last_used_at": _iso(_now_utc())}).eq("id", session_id).execute()
    except Exception:
        pass


# Кэш проверки admin-сессии в памяти процесса. Раньше КАЖДЫЙ /admin-api/* запрос
# делал 2 похода в Supabase (SELECT сессии + UPDATE last_used_at) ещё до самого
# запроса данных — при параллельной загрузке нескольких таблиц (и фоновом
# автообновлении в панели) это заметно тормозило админку. Короткий TTL держит
# правильность (логаут/протухание отражаются с задержкой не больше TTL).
_admin_session_cache = {}
_admin_session_touch = {}
_ADMIN_SESSION_CACHE_TTL = 5       # сек — доверяем кэшу валидности сессии
_ADMIN_SESSION_TOUCH_INTERVAL = 60  # сек — не пишем last_used_at чаще этого


def _get_session_cached(token: str):
    now = time.time()
    cached = _admin_session_cache.get(token)
    if cached and (now - cached["ts"] < _ADMIN_SESSION_CACHE_TTL):
        return cached["session"]
    s = get_session_by_token(token)
    _admin_session_cache[token] = {"session": s, "ts": now}
    return s


def _invalidate_session_cache(token: str):
    _admin_session_cache.pop(token, None)
    _admin_session_touch.pop(token, None)


# --- Middleware: на все /admin-api/* требуем cookie, кроме /auth/* и OPTIONS ---
@app.before_request
def _admin_auth_gate():
    p = request.path or ""
    if not p.startswith("/admin-api/"):
        return None
    if request.method == "OPTIONS":
        return None
    # Auth endpoints — без проверки
    if p.startswith("/admin-api/auth/"):
        return None
    # Дальше проверка cookie (с коротким in-memory кэшем — см. _get_session_cached)
    token = request.cookies.get("admin_session")
    s = _get_session_cached(token) if token else None
    if not s:
        if token:
            _invalidate_session_cache(token)
        resp = jsonify({"success": False, "error": "unauthorized", "code": "AUTH_REQUIRED"})
        resp.status_code = 401
        origin = request.headers.get("Origin", "")
        if origin in _ALLOWED_ADMIN_ORIGINS:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Access-Control-Allow-Credentials"] = "true"
        return resp
    # last_used_at пишем не чаще раза в минуту — не на каждый запрос
    last_touch = _admin_session_touch.get(token, 0)
    now = time.time()
    if now - last_touch > _ADMIN_SESSION_TOUCH_INTERVAL:
        touch_session(s["id"])
        _admin_session_touch[token] = now
    # Прокидываем в request для возможного логирования
    request.admin_tg_id = int(s.get("tg_id"))
    request.admin_username = s.get("tg_username") or ""
    return None


# --- /admin-api/auth/start ---
@app.route("/admin-api/auth/start", methods=["POST", "OPTIONS"])
def auth_start():
    if request.method == "OPTIONS":
        return make_response("", 204)
    login_token = _secrets.token_urlsafe(32)
    expires_at = _now_utc() + timedelta(minutes=ADMIN_LOGIN_TOKEN_MINUTES)
    try:
        sb.table("admin_login_attempts").insert({
            "login_token": login_token,
            "status": "pending",
            "expires_at": _iso(expires_at),
            "ip_address": _get_client_ip(),
            "user_agent": (request.headers.get("User-Agent") or "")[:500],
        }).execute()
    except Exception as e:
        return jsonify({"success": False, "error": f"db: {e}"}), 500

    # Готовим deeplink в бот
    try:
        from config import MAIN_BOT_USERNAME
    except Exception:
        MAIN_BOT_USERNAME = "MaxArtVPN_bot"
    deeplink = f"https://t.me/{MAIN_BOT_USERNAME}?start=login_admin_{login_token}"

    return jsonify({
        "success": True,
        "login_token": login_token,
        "deeplink": deeplink,
        "expires_in_minutes": ADMIN_LOGIN_TOKEN_MINUTES,
    })


# --- /admin-api/auth/request_code ---
@app.route("/admin-api/auth/request_code", methods=["POST", "OPTIONS"])
def auth_request_code():
    """Запросить OTP-код: генерируем 6 цифр и отправляем в Telegram."""
    if request.method == "OPTIONS":
        return make_response("", 204)
    data = request.get_json() or {}
    try:
        tg_id = int(data.get("tg_id") or 0)
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "not_found"}), 400

    now = _time.time()
    with _otp_mutex:
        existing = _otp_store.get(tg_id, {})
        next_allowed = existing.get("next_allowed", 0)
        if now < next_allowed:
            wait = int(next_allowed - now)
            return jsonify({"success": False, "error": "too_soon", "wait_seconds": wait}), 429
        if tg_id not in ADMIN_TG_IDS:
            return jsonify({"success": False, "error": "not_found"}), 400
        code = f"{_secrets.randbelow(1000000):06d}"
        _otp_store[tg_id] = {
            "code": code,
            "expires": now + OTP_TTL_SEC,
            "attempts": 0,
            "next_allowed": now + OTP_COOLDOWN_SEC,
        }

    # Отправляем через HTTP API бота
    try:
        from config import BOT_TOKEN as _bt
        import requests as _rq
        _rq.post(
            f"https://api.telegram.org/bot{_bt}/sendMessage",
            json={
                "chat_id": tg_id,
                "text": (
                    "🔐 <b>Код для входа в админку TuVPN</b>\n\n"
                    f"<code>{code}</code>\n\n"
                    "Действует 5 минут. Если вы не запрашивали вход — проигнорируйте."
                ),
                "parse_mode": "HTML",
            },
            timeout=10,
        )
    except Exception as e:
        app.logger.error(f"OTP send error for {tg_id}: {e}")

    return jsonify({"success": True})


# --- /admin-api/auth/verify_code ---
@app.route("/admin-api/auth/verify_code", methods=["POST", "OPTIONS"])
def auth_verify_code():
    """Проверить OTP-код и выдать сессию."""
    if request.method == "OPTIONS":
        return make_response("", 204)
    data = request.get_json() or {}
    try:
        tg_id = int(data.get("tg_id") or 0)
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "invalid_code"}), 400
    code = str(data.get("code") or "").strip()

    now = _time.time()
    with _otp_mutex:
        entry = _otp_store.get(tg_id)
        if not entry or not entry.get("code"):
            return jsonify({"success": False, "error": "invalid_code"}), 400
        if now > entry["expires"]:
            del _otp_store[tg_id]
            return jsonify({"success": False, "error": "expired"}), 400
        entry["attempts"] += 1
        if entry["attempts"] > OTP_MAX_ATTEMPTS:
            del _otp_store[tg_id]
            return jsonify({"success": False, "error": "too_many_attempts"}), 400
        if code != entry["code"] or tg_id not in ADMIN_TG_IDS:
            remaining = max(0, OTP_MAX_ATTEMPTS - entry["attempts"])
            return jsonify({"success": False, "error": "invalid_code", "remaining": remaining}), 400
        # Код верный — удаляем запись
        del _otp_store[tg_id]

    # Создаём сессию
    session_token = _secrets.token_urlsafe(48)
    session_exp = _now_utc() + timedelta(days=ADMIN_SESSION_DAYS)
    try:
        sb.table("admin_sessions").insert({
            "session_token": session_token,
            "tg_id": tg_id,
            "tg_username": "",
            "expires_at": _iso(session_exp),
            "ip_address": _get_client_ip(),
            "user_agent": (request.headers.get("User-Agent") or "")[:500],
        }).execute()
        # Аудит-лог попытки
        sb.table("admin_login_attempts").insert({
            "login_token": f"otp_{tg_id}_{int(now)}",
            "status": "confirmed",
            "tg_id": tg_id,
            "tg_username": "",
            "session_token": session_token,
            "expires_at": _iso(_now_utc() + timedelta(minutes=5)),
            "ip_address": _get_client_ip(),
            "user_agent": (request.headers.get("User-Agent") or "")[:500],
            "confirmed_at": _iso(_now_utc()),
        }).execute()
    except Exception as e:
        app.logger.error(f"OTP session create error: {e}")
        return jsonify({"success": False, "error": "db_error"}), 500

    resp = make_response(jsonify({"success": True, "tg_id": tg_id}))
    resp.set_cookie(
        "admin_session", session_token,
        max_age=ADMIN_SESSION_DAYS * 86400,
        httponly=True, secure=True, samesite="Lax", path="/",
    )
    return resp


# --- /admin-api/auth/poll ---
@app.route("/admin-api/auth/poll", methods=["GET", "OPTIONS"])
def auth_poll():
    """Опрашивается фронтом каждые 2 сек. Если бот подтвердил вход — выдаём cookie."""
    if request.method == "OPTIONS":
        return make_response("", 204)
    token = request.args.get("token") or ""
    if not token:
        return jsonify({"success": False, "error": "token required"}), 400
    try:
        r = sb.table("admin_login_attempts").select("*").eq("login_token", token).limit(1).execute()
        if not r.data:
            return jsonify({"success": False, "status": "not_found"}), 404
        att = r.data[0]
        # Проверим истечение
        try:
            exp = datetime.fromisoformat(att["expires_at"].replace("Z", "+00:00")).replace(tzinfo=None)
        except Exception:
            exp = _now_utc()
        if att["status"] == "pending" and exp <= _now_utc():
            sb.table("admin_login_attempts").update({"status": "expired"}).eq("login_token", token).execute()
            return jsonify({"success": False, "status": "expired"})

        if att["status"] == "pending":
            return jsonify({"success": True, "status": "pending"})

        if att["status"] == "rejected":
            return jsonify({"success": False, "status": "rejected"})

        if att["status"] != "confirmed":
            return jsonify({"success": False, "status": att["status"]})

        # confirmed → выдаём cookie
        session_token = att.get("session_token")
        if not session_token:
            return jsonify({"success": False, "error": "no session_token in attempt"}), 500

        resp = make_response(jsonify({
            "success": True,
            "status": "confirmed",
            "tg_id": att.get("tg_id"),
            "tg_username": att.get("tg_username"),
        }))
        # Cookie на ADMIN_SESSION_DAYS дней, HttpOnly, Secure (через https), SameSite=Lax
        max_age = ADMIN_SESSION_DAYS * 86400
        resp.set_cookie(
            "admin_session",
            session_token,
            max_age=max_age,
            httponly=True,
            secure=True,
            samesite="Lax",
            path="/",
        )
        return resp
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


# --- /admin-api/auth/me ---
@app.route("/admin-api/auth/me", methods=["GET", "OPTIONS"])
def auth_me():
    if request.method == "OPTIONS":
        return make_response("", 204)
    token = request.cookies.get("admin_session")
    s = get_session_by_token(token)
    if not s:
        return jsonify({"success": False, "error": "not_authenticated"}), 401
    return jsonify({
        "success": True,
        "tg_id": s.get("tg_id"),
        "tg_username": s.get("tg_username"),
        "created_at": s.get("created_at"),
        "expires_at": s.get("expires_at"),
    })


# --- /admin-api/auth/logout ---
@app.route("/admin-api/auth/logout", methods=["POST", "OPTIONS"])
def auth_logout():
    if request.method == "OPTIONS":
        return make_response("", 204)
    token = request.cookies.get("admin_session")
    if token:
        try:
            sb.table("admin_sessions").update({"is_revoked": True}).eq("session_token", token).execute()
        except Exception:
            pass
        _invalidate_session_cache(token)
    resp = make_response(jsonify({"success": True}))
    resp.set_cookie("admin_session", "", max_age=0, path="/")
    return resp


# === END ADMIN AUTH BLOCK ===





# === GENERIC DB PROXY ===
# Generic CRUD для админки: фронт ходит сюда вместо прямого Supabase
# Защищено auth middleware /admin-api/* + cookie + whitelist админов

# Whitelist таблиц и разрешённых методов
# methods: 'r' = read, 'w' = write (insert/update/delete)
_DB_PROXY_TABLES = {
    "users": "rw",
    "subscriptions": "rw",
    "payments": "rw",
    "promocodes": "rw",
    "promocode_uses": "r",
    "referrals": "rw",
    "support_tickets": "rw",
    "support_messages": "rw",
    # support_admins — только "r": запись назначает права, обходя RBAC.
    # Писать можно только через профильный /admin-api/admin-users (require_superadmin).
    "support_admins": "r",
    "servers": "rw",
    "campaigns": "rw",
    "campaign_clicks": "r",
    "user_devices": "rw",
    "server_installations": "r",
    "broadcasts": "r",
    "admin_roles": "r",
    # Не добавлены намеренно: admin_sessions, admin_login_attempts
    # (они никогда не должны быть доступны через generic API)
}

# Право, требуемое для чтения ('r') / записи ('w') каждой таблицы через generic-proxy.
# None на 'w' у таблицы, для которой whitelist и так не разрешает запись — просто
# для единообразия; реальная блокировка записи там — через _DB_PROXY_TABLES выше.
_DB_PROXY_PERMS = {
    "users": {"r": "view_users", "w": "edit_users"},
    "subscriptions": {"r": "view_users", "w": "edit_users"},
    "payments": {"r": "view_finance", "w": "edit_finance"},
    "promocodes": {"r": "view_users", "w": "edit_users"},
    "promocode_uses": {"r": "view_users", "w": None},
    "referrals": {"r": "view_users", "w": "edit_users"},
    "support_tickets": {"r": "view_tickets", "w": "manage_tickets"},
    "support_messages": {"r": "view_tickets", "w": "manage_tickets"},
    "support_admins": {"r": "manage_roles", "w": None},
    "servers": {"r": "view_servers", "w": "manage_servers"},
    "campaigns": {"r": "view_analytics", "w": "send_broadcast"},
    "campaign_clicks": {"r": "view_analytics", "w": None},
    "user_devices": {"r": "view_users", "w": "edit_users"},
    "server_installations": {"r": "view_servers", "w": None},
    "broadcasts": {"r": "send_broadcast", "w": None},
    "admin_roles": {"r": "manage_roles", "w": None},
}

_DB_PROXY_MAX_LIMIT = 5000  # защита от случайных тяжёлых запросов


def _db_proxy_check(table: str, mode: str):
    """Проверка whitelist'а. Возвращает (allowed, error_response)."""
    if table not in _DB_PROXY_TABLES:
        return False, (jsonify({"success": False, "error": "table_not_allowed", "table": table}), 403)
    allowed_modes = _DB_PROXY_TABLES[table]
    if mode == "r" and "r" not in allowed_modes:
        return False, (jsonify({"success": False, "error": "read_not_allowed"}), 403)
    if mode == "w" and "w" not in allowed_modes:
        return False, (jsonify({"success": False, "error": "write_not_allowed"}), 403)
    return True, None


# ==================== BROADCASTS ====================

def _get_recipient_ids(audience, campaign_filter=None, target_user_id=None, target_user_ids=None):
    """Возвращает список user_id для указанной аудитории рассылки."""
    if audience == "single":
        return [target_user_id] if target_user_id else []
    if audience == "custom_list":
        return [int(x) for x in (target_user_ids or []) if x]

    users_r = sb.table("users").select("user_id,campaign_code").execute()
    all_users = users_r.data or []

    if campaign_filter and campaign_filter != "all":
        all_users = [u for u in all_users if u.get("campaign_code") == campaign_filter]

    all_ids = [u["user_id"] for u in all_users]

    if audience == "active":
        subs_r = sb.table("subscriptions").select("user_id,status,expires_at").eq("status", "active").execute()
        now_live = datetime.utcnow()
        active_set = {s["user_id"] for s in (subs_r.data or []) if subscription_is_live(s, now_live)}
        return [uid for uid in all_ids if uid in active_set]
    elif audience == "inactive":
        subs_r = sb.table("subscriptions").select("user_id,status,expires_at").eq("status", "active").execute()
        now_live = datetime.utcnow()
        active_set = {s["user_id"] for s in (subs_r.data or []) if subscription_is_live(s, now_live)}
        return [uid for uid in all_ids if uid not in active_set]
    elif audience == "expires_6h":
        from datetime import timedelta
        now = datetime.utcnow()
        cutoff = (now + timedelta(hours=6)).isoformat()
        subs_r = sb.table("subscriptions").select("user_id").eq("status", "active").lte("expires_at", cutoff).gte("expires_at", now.isoformat()).execute()
        exp_set = {s["user_id"] for s in (subs_r.data or [])}
        return [uid for uid in all_ids if uid in exp_set]
    elif audience == "expired_unpaid_14d":
        from datetime import timedelta
        cutoff_from = (datetime.utcnow() - timedelta(days=14)).isoformat()
        subs_r = sb.table("subscriptions").select("user_id").eq("status", "inactive").gte("expires_at", cutoff_from).execute()
        exp_ids = {s["user_id"] for s in (subs_r.data or [])}
        pay_r = sb.table("payments").select("user_id").eq("status", "succeeded").gte("paid_at", cutoff_from).execute()
        paid_ids = {p["user_id"] for p in (pay_r.data or [])}
        return [uid for uid in all_ids if uid in exp_ids and uid not in paid_ids]
    elif audience == "utm_no_device":
        dev_r = sb.table("user_devices").select("user_id").eq("is_active", True).execute()
        dev_set = {d["user_id"] for d in (dev_r.data or [])}
        camp_users = [u["user_id"] for u in all_users if u.get("campaign_code")]
        return [uid for uid in camp_users if uid not in dev_set]
    elif audience == "utm_never_paid":
        # UTM-пользователи, у которых нет ни одного успешного платежа
        camp_users = [u["user_id"] for u in all_users if u.get("campaign_code")]
        if not camp_users:
            return []
        pay_r = sb.table("payments").select("user_id").eq("status", "succeeded").execute()
        paid_set = {p["user_id"] for p in (pay_r.data or [])}
        return [uid for uid in camp_users if uid not in paid_set]
    elif audience == "utm_expired":
        # UTM-пользователи, у которых подписка была но сейчас неактивна
        camp_users = [u["user_id"] for u in all_users if u.get("campaign_code")]
        if not camp_users:
            return []
        subs_r = sb.table("subscriptions").select("user_id,status,expires_at").execute()
        now_live = datetime.utcnow()
        active_set = {s["user_id"] for s in (subs_r.data or []) if subscription_is_live(s, now_live)}
        had_sub_set = {s["user_id"] for s in (subs_r.data or [])}
        return [uid for uid in camp_users if uid in had_sub_set and uid not in active_set]
    else:  # all
        return all_ids


@app.route('/admin-api/broadcasts', methods=['GET', 'OPTIONS'])
@require_perm("send_broadcast")
def list_broadcasts():
    """История рассылок."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        r = sb.table("broadcasts").select("*").order("created_at", desc=True).limit(100).execute()
        return jsonify({"broadcasts": r.data or []})
    except Exception as e:
        return jsonify({"error": _err(e)}), 500


@app.route('/admin-api/broadcast/preview', methods=['POST', 'OPTIONS'])
@require_perm("send_broadcast")
def broadcast_preview():
    """Предпросмотр: сколько пользователей получат рассылку."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        data = request.get_json() or {}
        audience = data.get("audience", "all")
        campaign_filter = data.get("campaign_filter") or "all"
        target_user_id = data.get("target_user_id")
        target_user_ids = data.get("target_user_ids")
        ids = _get_recipient_ids(audience, campaign_filter, target_user_id, target_user_ids)
        return jsonify({"success": True, "count": len(ids)})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/broadcast/send', methods=['POST', 'OPTIONS'])
@require_perm("send_broadcast")
def broadcast_send():
    """Отправить рассылку с сохранением в историю."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        data = request.get_json() or {}
        audience = data.get("audience", "all")
        message_text = (data.get("message_text") or "").strip()
        campaign_filter = data.get("campaign_filter") or "all"
        target_user_id = data.get("target_user_id")
        target_user_ids = data.get("target_user_ids")
        bonus_days = int(data.get("bonus_days") or 0)
        button_action = data.get("button_action") or ""

        if not message_text:
            return jsonify({"success": False, "error": "message_text required"}), 400

        _bc_buttons = {
            "buy":     {"text": "💳 Продлить подписку", "callback_data": "buy"},
            "connect": {"text": "🔌 Подключиться",       "callback_data": "connect"},
            "back":    {"text": "🏠 Главное меню",        "callback_data": "back"},
            "howto":   {"text": "📘 Инструкция",          "callback_data": "howto"},
        }
        reply_markup = None
        if button_action and button_action in _bc_buttons:
            btn = _bc_buttons[button_action]
            reply_markup = {"inline_keyboard": [[{"text": btn["text"], "callback_data": btn["callback_data"]}]]}

        ids = _get_recipient_ids(audience, campaign_filter, target_user_id, target_user_ids)

        sent = 0
        blocked = 0
        for uid in ids:
            if notify_user(uid, message_text, reply_markup):
                sent += 1
                if bonus_days > 0:
                    try:
                        issue_subscription(uid, None, bonus_days)
                    except Exception:
                        pass
            else:
                blocked += 1

        try:
            sb.table("broadcasts").insert({
                "audience": audience,
                "campaign_filter": campaign_filter if campaign_filter != "all" else None,
                "target_user_id": target_user_id,
                "message_text": message_text,
                "recipients_count": len(ids),
                "sent_count": sent,
                "blocked_count": blocked,
                "bonus_days": bonus_days,
                "status": "completed" if blocked == 0 else ("partial" if sent > 0 else "failed"),
                "created_at": datetime.utcnow().isoformat(),
            }).execute()
        except Exception as e:
            app.logger.error(f"broadcast history insert failed: {e}")

        return jsonify({"success": True, "sent": sent, "total": len(ids)})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


# ==================== MONITOR ====================

@app.route('/admin-api/monitor/settings', methods=['GET', 'POST', 'OPTIONS'])
def monitor_settings():
    """Настройки демона мониторинга (интервал проверок)."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    needed = 'view_servers' if request.method == 'GET' else 'manage_servers'
    if not has_permission(getattr(request, 'admin_tg_id', None), needed):
        return jsonify({"success": False, "error": "forbidden", "required_permission": needed}), 403
    try:
        if request.method == 'GET':
            r = sb.table("monitor_settings").select("*").eq("id", 1).limit(1).execute()
            settings = r.data[0] if r.data else {"interval_sec": 300, "enabled": True}
            return jsonify({"settings": settings})
        else:
            body = request.get_json() or {}
            interval = int(body.get("interval_sec", 300))
            # upsert записи с id=1
            try:
                sb.table("monitor_settings").update({"interval_sec": interval}).eq("id", 1).execute()
            except Exception:
                sb.table("monitor_settings").insert({"id": 1, "interval_sec": interval, "enabled": True}).execute()
            return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/monitor/latest', methods=['GET', 'OPTIONS'])
@require_perm("view_servers")
def monitor_latest():
    """Последнее состояние каждого сервера."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        servers_r = sb.table("servers").select("*").eq("is_active", True).order("sort_order").execute()
        servers = servers_r.data or []

        from datetime import timedelta
        cutoff_24h = (datetime.utcnow() - timedelta(hours=24)).isoformat()

        result = []
        for srv in servers:
            code = srv["code"]
            # последняя запись здоровья
            h_r = sb.table("server_health").select("*").eq("server_code", code).order("checked_at", desc=True).limit(1).execute()
            health = h_r.data[0] if h_r.data else {}

            # uptime за 24 часа
            all_r = sb.table("server_health").select("is_up").eq("server_code", code).gte("checked_at", cutoff_24h).execute()
            all_checks = all_r.data or []
            uptime_24h = None
            if all_checks:
                up_count = sum(1 for c in all_checks if c.get("is_up"))
                uptime_24h = round(up_count / len(all_checks) * 100, 1)

            result.append({
                "code": code,
                "name": srv.get("country_name", code),
                "flag": srv.get("country_flag", ""),
                "country_code": srv.get("country_code", ""),
                "ip": srv.get("server_ip", ""),
                "sni": srv.get("sni", ""),
                "health": health,
                "uptime_24h": uptime_24h,
            })

        return jsonify({"servers": result})
    except Exception as e:
        return jsonify({"error": _err(e)}), 500


@app.route('/admin-api/monitor/health', methods=['GET', 'OPTIONS'])
@require_perm("view_servers")
def monitor_health():
    """История проверок серверов за N часов."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        hours = int(request.args.get("hours", 6))
        from datetime import timedelta
        cutoff = (datetime.utcnow() - timedelta(hours=hours)).isoformat()
        r = sb.table("server_health").select("server_code,checked_at,is_up,latency_ms,clients_count,target_ok").gte("checked_at", cutoff).order("checked_at").execute()
        return jsonify({"health": r.data or []})
    except Exception as e:
        return jsonify({"error": _err(e)}), 500


@app.route('/admin-api/monitor/incidents', methods=['GET', 'OPTIONS'])
@require_perm("view_servers")
def monitor_incidents():
    """Журнал инцидентов: непрерывные периоды is_up=False по каждому серверу,
    склеенные из истории проверок. Не отдельная таблица — считается на лету
    из server_health, чтобы не заводить лишнюю схему под то, что легко вывести."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        days = int(request.args.get("days", 7))
        from datetime import timedelta
        cutoff = (datetime.utcnow() - timedelta(days=days)).isoformat()

        servers_r = sb.table("servers").select("code,country_name,country_flag,country_code").eq("is_active", True).execute()
        servers = {s["code"]: s for s in (servers_r.data or [])}

        incidents = []
        for code in servers:
            rows = (sb.table("server_health").select("is_up,checked_at,error")
                      .eq("server_code", code).gte("checked_at", cutoff)
                      .order("checked_at").execute().data or [])
            cur = None
            for row in rows:
                up = bool(row.get("is_up"))
                ts = row["checked_at"]
                if not up and cur is None:
                    cur = {"server_code": code, "started_at": ts, "ended_at": None, "last_error": row.get("error")}
                elif up and cur is not None:
                    cur["ended_at"] = ts
                    incidents.append(cur)
                    cur = None
                elif not up and cur is not None:
                    cur["last_error"] = row.get("error") or cur["last_error"]
            if cur is not None:
                incidents.append(cur)  # ещё не закончился на момент запроса

        def _parse_ts(raw):
            # Postgres отдаёт микросекунды переменной длины (0-6 цифр) — Python 3.10
            # fromisoformat() требует ровно 6 или ни одной, иначе падает. Дополняем нулями.
            import re as _re_ts
            s = raw.replace("Z", "+00:00")
            s = _re_ts.sub(r"\.(\d+)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), s, count=1)
            return datetime.fromisoformat(s).replace(tzinfo=None)

        def _dur_min(inc):
            start = _parse_ts(inc["started_at"])
            end = _parse_ts(inc["ended_at"]) if inc["ended_at"] else datetime.utcnow()
            return round((end - start).total_seconds() / 60, 1)

        for inc in incidents:
            inc["duration_min"] = _dur_min(inc)
            s = servers.get(inc["server_code"], {})
            inc["server_name"] = s.get("country_name")
            inc["flag"] = s.get("country_flag")
            inc["country_code"] = s.get("country_code")
            inc["ongoing"] = inc["ended_at"] is None

        incidents.sort(key=lambda i: i["started_at"], reverse=True)
        return jsonify({"incidents": incidents[:100]})
    except Exception as e:
        return jsonify({"error": _err(e)}), 500


# ==================== ANALYTICS ====================

@app.route('/admin-api/analytics/funnel', methods=['GET', 'OPTIONS'])
@require_perm("view_analytics")
def analytics_funnel():
    """Воронка конверсии: регистрации → триал → покупка → активная."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        from datetime import timedelta
        campaign = request.args.get("campaign", "all")
        # Поддерживаем как period так и from_date/to_date (П.23)
        from_date = request.args.get("from_date")
        to_date = request.args.get("to_date")
        if from_date and to_date:
            cutoff = from_date
            cutoff_end = to_date + "T23:59:59"
        else:
            period = int(request.args.get("period", 30))
            cutoff = (datetime.utcnow() - timedelta(days=period)).isoformat()
            cutoff_end = None

        users_q = sb.table("users").select("user_id,campaign_code").gte("created_at", cutoff)
        if cutoff_end:
            users_q = users_q.lte("created_at", cutoff_end)
        if campaign != "all":
            users_q = users_q.eq("campaign_code", campaign)
        users_r = users_q.execute()
        user_ids = [u["user_id"] for u in (users_r.data or [])]
        total_reg = len(user_ids)

        if not user_ids:
            return jsonify({"success": True, "funnel": [
                {"step": "Зарегистрировались", "count": 0, "pct": 100},
                {"step": "Получили триал", "count": 0, "pct": 0},
                {"step": "Оформили подписку", "count": 0, "pct": 0},
                {"step": "Активная подписка", "count": 0, "pct": 0},
            ]})

        uid_set = set(user_ids)

        # триал = есть запись в subscriptions (status не важен)
        subs_q = sb.table("subscriptions").select("user_id").gte("created_at", cutoff)
        if cutoff_end:
            subs_q = subs_q.lte("created_at", cutoff_end)
        subs_r = subs_q.execute()
        trialed = len({s["user_id"] for s in (subs_r.data or []) if s["user_id"] in uid_set})

        # оформили = есть успешный платёж
        pay_q = sb.table("payments").select("user_id").eq("status", "succeeded").gte("paid_at", cutoff)
        if cutoff_end:
            pay_q = pay_q.lte("paid_at", cutoff_end)
        pay_r = pay_q.execute()
        paid = len({p["user_id"] for p in (pay_r.data or []) if p["user_id"] in uid_set})

        # активная подписка сейчас — срок ещё не вышел
        act_r = sb.table("subscriptions").select("user_id,status,expires_at").eq("status", "active").execute()
        now_live = datetime.utcnow()
        active_now = len({
            s["user_id"] for s in (act_r.data or [])
            if s["user_id"] in uid_set and subscription_is_live(s, now_live)
        })

        def pct(n):
            return round(n / total_reg * 100, 1) if total_reg else 0

        funnel = [
            {"step": "Зарегистрировались", "count": total_reg, "pct": 100},
            {"step": "Получили триал", "count": trialed, "pct": pct(trialed)},
            {"step": "Оформили подписку", "count": paid, "pct": pct(paid)},
            {"step": "Активная подписка", "count": active_now, "pct": pct(active_now)},
        ]
        return jsonify({"success": True, "funnel": funnel})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/analytics/cohorts', methods=['GET', 'OPTIONS'])
@require_perm("view_analytics")
def analytics_cohorts():
    """Когортный анализ: конверсия и LTV по месяцам регистрации."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        users_r = sb.table("users").select("user_id,created_at,campaign_code").execute()
        users = users_r.data or []

        pay_r = sb.table("payments").select("user_id,amount,paid_at").eq("status", "succeeded").execute()
        payments = pay_r.data or []

        # группировка пользователей по месяцу
        from collections import defaultdict
        cohorts_map = defaultdict(list)
        for u in users:
            if not u.get("created_at"):
                continue
            month = u["created_at"][:7]  # "YYYY-MM"
            cohorts_map[month].append(u["user_id"])

        pay_by_user = defaultdict(float)
        for p in payments:
            pay_by_user[p["user_id"]] += float(p.get("amount") or 0)

        cohorts = []
        for month in sorted(cohorts_map.keys(), reverse=True)[:12]:
            uid_list = cohorts_map[month]
            new_users = len(uid_list)
            paid_users = sum(1 for uid in uid_list if pay_by_user.get(uid, 0) > 0)
            total_ltv = sum(pay_by_user.get(uid, 0) for uid in uid_list)
            cohorts.append({
                "month": month,
                "new_users": new_users,
                "paid_users": paid_users,
                "paid_pct": round(paid_users / new_users * 100, 1) if new_users else 0,
                "ltv_per_user": round(total_ltv / new_users, 2) if new_users else 0,
            })

        # UTM-когорты
        camps_r = sb.table("campaigns").select("code,name,cost").execute()
        camps = {c["code"]: c for c in (camps_r.data or [])}

        utm_map = defaultdict(list)
        for u in users:
            code = u.get("campaign_code")
            if code:
                utm_map[code].append(u["user_id"])

        utm_cohorts = []
        for code, uid_list in utm_map.items():
            new_users = len(uid_list)
            total_ltv = sum(pay_by_user.get(uid, 0) for uid in uid_list)
            ltv_per_user = round(total_ltv / new_users, 2) if new_users else 0
            camp = camps.get(code, {})
            cost = float(camp.get("cost") or 0)
            cac = round(cost / new_users, 2) if new_users and cost else 0
            roi_pct = round((total_ltv - cost) / cost * 100) if cost > 0 else None
            utm_cohorts.append({
                "name": camp.get("name") or code,
                "new_users": new_users,
                "ltv_per_user": ltv_per_user,
                "cac": cac,
                "roi_pct": roi_pct,
            })
        utm_cohorts.sort(key=lambda x: x["new_users"], reverse=True)

        return jsonify({"success": True, "cohorts": cohorts, "utm_cohorts": utm_cohorts})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/analytics/calendar', methods=['GET', 'OPTIONS'])
@require_perm("view_analytics")
def analytics_calendar():
    """Календарь истечений подписок на ближайшие 30 дней."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        from datetime import timedelta
        now = datetime.utcnow()
        cutoff = (now + timedelta(days=30)).isoformat()
        subs_r = sb.table("subscriptions").select("user_id,expires_at,devices").eq("status", "active").gte("expires_at", now.isoformat()).lte("expires_at", cutoff).execute()
        subs = subs_r.data or []

        # загрузим имена юзеров
        if subs:
            uid_list = list({s["user_id"] for s in subs})
            # Supabase ограничивает in() — разобьём если нужно
            users_r = sb.table("users").select("user_id,first_name,last_name,username").in_("user_id", uid_list[:500]).execute()
            user_map = {u["user_id"]: u for u in (users_r.data or [])}
        else:
            user_map = {}

        from collections import defaultdict
        days_map = defaultdict(list)
        for s in subs:
            exp = s["expires_at"]
            day = exp[:10]
            days_left = (datetime.fromisoformat(exp[:19]) - now).days
            u = user_map.get(s["user_id"], {})
            days_map[day].append({
                "user_id": s["user_id"],
                "username": u.get("username"),
                "first_name": u.get("first_name"),
                "last_name": u.get("last_name"),
                "devices": s["devices"],
                "days_left": max(0, days_left),
            })

        days = [{"date": d, "items": days_map[d]} for d in sorted(days_map.keys())]
        total = len(subs)
        next7_cutoff = (now + timedelta(days=7)).isoformat()[:10]
        next3_cutoff = (now + timedelta(days=3)).isoformat()[:10]
        next7 = sum(len(v) for k, v in days_map.items() if k <= next7_cutoff)
        next3 = sum(len(v) for k, v in days_map.items() if k <= next3_cutoff)

        return jsonify({"success": True, "days": days, "summary": {"total": total, "next7": next7, "next3": next3}})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


# ==================== TODAY STATS ====================

@app.route('/admin-api/analytics/today', methods=['GET', 'OPTIONS'])
@require_perm("view_analytics")
def analytics_today():
    """Статистика за сегодня: выручка, новые юзеры, платежи."""
    if request.method == 'OPTIONS':
        return make_response("", 204)
    try:
        today = datetime.utcnow().strftime('%Y-%m-%d')
        yesterday = (datetime.utcnow() - timedelta(days=1)).strftime('%Y-%m-%d')

        pays_today = sb.table("payments").select("amount").eq("status", "succeeded").gte("paid_at", today + "T00:00:00").execute().data
        pays_yday = sb.table("payments").select("amount").eq("status", "succeeded").gte("paid_at", yesterday + "T00:00:00").lt("paid_at", today + "T00:00:00").execute().data
        rev_today = sum(float(p.get("amount", 0)) for p in pays_today)
        rev_yday = sum(float(p.get("amount", 0)) for p in pays_yday)

        users_today = sb.table("users").select("user_id", count="exact").gte("created_at", today + "T00:00:00").execute()
        users_yday = sb.table("users").select("user_id", count="exact").gte("created_at", yesterday + "T00:00:00").lt("created_at", today + "T00:00:00").execute()

        open_tix = sb.table("support_tickets").select("id", count="exact").in_("status", ["open", "in_progress"]).execute()

        # Только живые серверы. Старые коды (удалённая Германия 2) в истории
        # здоровья не должны зажигать «offline».
        active_codes = [
            s.get("code") for s in (
                sb.table("servers").select("code").eq("is_active", True).execute().data or []
            ) if s.get("code")
        ]
        offline_count = 0
        for code in active_codes:
            h = (sb.table("server_health").select("is_up")
                 .eq("server_code", code).order("checked_at", desc=True).limit(1).execute().data or [])
            if h and h[0].get("is_up") is False:
                offline_count += 1

        return jsonify({
            "success": True,
            "revenue_today": rev_today,
            "revenue_yesterday": rev_yday,
            "payments_today": len(pays_today),
            "new_users_today": users_today.count or 0,
            "new_users_yesterday": users_yday.count or 0,
            "open_tickets": open_tix.count or 0,
            "servers_offline": offline_count,
        })
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


# ==================== ALERTS ====================

@app.route('/admin-api/alerts', methods=['GET', 'OPTIONS'])
@require_perm("view_analytics")
def admin_alerts():
    """Алерты для колокольчика: тикеты, серверы offline, платежи без чека."""
    if request.method == 'OPTIONS':
        return make_response("", 204)
    try:
        alerts = []

        open_tix = sb.table("support_tickets").select("id", count="exact").in_("status", ["open", "in_progress"]).execute()
        tcnt = open_tix.count or 0
        if tcnt:
            alerts.append({"type": "tickets", "title": f"Открытых тикетов: {tcnt}", "count": tcnt, "page": "tickets"})

        no_receipt = sb.table("payments").select("id", count="exact").eq("status", "succeeded").eq("provider", "yookassa").is_("receipt_url", "null").execute()
        rcnt = no_receipt.count or 0
        if rcnt:
            alerts.append({"type": "receipt", "title": f"Без чека ЮКасса: {rcnt}", "count": rcnt, "page": "payments"})

        today_start = datetime.utcnow().strftime('%Y-%m-%d') + "T00:00:00"
        tomorrow_start = (datetime.utcnow() + timedelta(days=1)).strftime('%Y-%m-%d') + "T00:00:00"
        expiring = sb.table("subscriptions").select("user_id", count="exact").eq("status", "active").gte("expires_at", today_start).lt("expires_at", tomorrow_start).execute()
        ecnt = expiring.count or 0
        if ecnt:
            alerts.append({"type": "expiring", "title": f"Истекает сегодня: {ecnt}", "count": ecnt, "page": "subs"})

        return jsonify({"success": True, "alerts": alerts, "total": sum(a["count"] for a in alerts)})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/dashboard/pulse', methods=['GET', 'OPTIONS'])
@require_perm("view_analytics")
def dashboard_pulse():
    """Сводка для виджета «Пульс» на дашборде: статус серверов, живые пользователи,
    MRR с динамикой, конверсия и отток за 7 дней. Раньше фронт звал этот путь,
    но на бэкенде его не было — виджет молча не работал (см. AUDIT.md)."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        now = datetime.utcnow()

        # Серверы (последняя проверка здоровья по каждому активному)
        servers_r = sb.table("servers").select("code,country_name,country_flag,country_code").eq("is_active", True).order("sort_order").execute()
        servers_out = []
        for srv in (servers_r.data or []):
            code = srv["code"]
            h_r = sb.table("server_health").select("is_up,latency_ms").eq("server_code", code).order("checked_at", desc=True).limit(1).execute()
            h = h_r.data[0] if h_r.data else {}
            servers_out.append({
                "code": code, "name": srv.get("country_name", code), "flag": srv.get("country_flag", ""),
                "country_code": srv.get("country_code", ""),
                "is_up": h.get("is_up"), "latency_ms": h.get("latency_ms"),
            })

        # Живые за час — отдельные пользователи с активностью устройства за последний час
        hour_ago = (now - timedelta(hours=1)).isoformat()
        live_r = sb.table("user_devices").select("user_id").gte("last_seen", hour_ago).execute()
        live_users = len({d["user_id"] for d in (live_r.data or [])})

        # MRR (30д) + динамика к предыдущим 30 дням
        d30 = (now - timedelta(days=30)).isoformat()
        d60 = (now - timedelta(days=60)).isoformat()
        cur_pays = sb.table("payments").select("amount").eq("status", "succeeded").gte("paid_at", d30).execute().data or []
        prev_pays = sb.table("payments").select("amount").eq("status", "succeeded").gte("paid_at", d60).lt("paid_at", d30).execute().data or []
        mrr = sum(float(p.get("amount") or 0) for p in cur_pays)
        mrr_prev = sum(float(p.get("amount") or 0) for p in prev_pays)
        mrr_delta_pct = round((mrr - mrr_prev) / mrr_prev * 100, 1) if mrr_prev else None

        # Истекают за 48ч
        cutoff_48h = (now + timedelta(hours=48)).isoformat()
        expiring_r = sb.table("subscriptions").select("user_id", count="exact").eq("status", "active").gte("expires_at", now.isoformat()).lte("expires_at", cutoff_48h).execute()
        expiring_soon = expiring_r.count or 0

        # Конверсия 7д: из зарегистрированных за 7д — сколько оплатили
        d7 = (now - timedelta(days=7)).isoformat()
        new_users_r = sb.table("users").select("user_id", count="exact").gte("created_at", d7).execute()
        new_users_7d = new_users_r.count or 0
        new_users_ids_r = sb.table("users").select("user_id").gte("created_at", d7).execute()
        new_uid_set = {u["user_id"] for u in (new_users_ids_r.data or [])}
        paid_r = sb.table("payments").select("user_id").eq("status", "succeeded").gte("paid_at", d7).execute()
        paid_users_7d = len({p["user_id"] for p in (paid_r.data or []) if p["user_id"] in new_uid_set})
        conversion_pct = round(paid_users_7d / new_users_7d * 100, 1) if new_users_7d else 0

        # Отток 7д: подписки, чей срок закончился на этой неделе — сколько из них не продлили
        # (не продлили = status != 'active'; при продлении issue_subscription сдвигает expires_at
        # в будущее, и запись сама уходит из этого окна — так что это именно «не вернулись»)
        expired_r = sb.table("subscriptions").select("status").gte("expires_at", d7).lte("expires_at", now.isoformat()).execute()
        expired_rows = expired_r.data or []
        expired_count = len(expired_rows)
        churned_count = sum(1 for s in expired_rows if s.get("status") != "active")
        churn_pct = round(churned_count / expired_count * 100, 1) if expired_count else 0

        return jsonify({"success": True, "pulse": {
            "servers": servers_out,
            "live_users": live_users,
            "mrr": round(mrr, 2),
            "mrr_delta_pct": mrr_delta_pct,
            "expiring_soon": expiring_soon,
            "new_users_7d": new_users_7d,
            "paid_users_7d": paid_users_7d,
            "conversion_pct": conversion_pct,
            "expired_count": expired_count,
            "churned_count": churned_count,
            "churn_pct": churn_pct,
        }})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


@app.route('/admin-api/logs', methods=['GET', 'OPTIONS'])
@require_perm("view_analytics")
def admin_logs():
    """Журнал событий из system_logs (пишется через log_event() — сейчас в основном
    напоминания о возврате, bot.py). Фильтрация по категории — на БД, по уровню и
    текстовому поиску — в Python, т.к. не все строки гарантированно имеют поле level."""
    if request.method == 'OPTIONS':
        return make_response('', 204)
    try:
        category = request.args.get("category", "all")
        level = request.args.get("level", "all")
        search = (request.args.get("search") or "").strip().lower()

        q = sb.table("system_logs").select("*").order("created_at", desc=True).limit(500)
        if category != "all":
            q = q.eq("category", category)
        rows = q.execute().data or []

        if level != "all":
            rows = [r for r in rows if (r.get("level") or "info") == level]
        if search:
            def _match(r):
                hay = f"{r.get('event','')} {json.dumps(r.get('details') or {}, ensure_ascii=False)} {r.get('user_id','')}".lower()
                return search in hay
            rows = [r for r in rows if _match(r)]

        return jsonify({"success": True, "logs": rows[:200]})
    except Exception as e:
        return jsonify({"success": False, "error": _err(e)}), 500


def _db_proxy_log(table: str, op: str):
    """Минимальное логирование действий админа на таблицах."""
    admin = getattr(request, "admin_tg_id", None)
    if admin:
        app.logger.info(f"[admin-db] tg_id={admin} {op} table={table}")


@app.route("/admin-api/db/<table>", methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"])
def db_proxy(table):
    """Generic CRUD через Supabase Python SDK."""
    if request.method == "OPTIONS":
        return make_response("", 204)

    # Проверка whitelist
    mode = "r" if request.method == "GET" else "w"
    ok, err = _db_proxy_check(table, mode)
    if not ok:
        return err

    # Проверка прав: у каждой таблицы своё требуемое право на чтение/запись.
    required_perm = _DB_PROXY_PERMS.get(table, {}).get(mode)
    if required_perm and not has_permission(getattr(request, "admin_tg_id", None), required_perm):
        return jsonify({"success": False, "error": "forbidden", "required_permission": required_perm}), 403

    try:
        # ── GET: SELECT с произвольным PostgREST-like query ──
        if request.method == "GET":
            q = sb.table(table).select(request.args.get("select", "*"))

            # Парсим query string. PostgREST синтаксис:
            #   ?status=eq.active&order=created_at.desc&limit=10
            for key, val in request.args.items():
                if key in ("select", "order", "limit", "offset", "count"):
                    continue
                # Формат: field=eq.value, field=in.(a,b,c), field=like.*foo*
                if "." in val:
                    op, _, v = val.partition(".")
                    op = op.lower()
                    if op == "eq":
                        q = q.eq(key, v)
                    elif op == "neq":
                        q = q.neq(key, v)
                    elif op == "gt":
                        q = q.gt(key, v)
                    elif op == "gte":
                        q = q.gte(key, v)
                    elif op == "lt":
                        q = q.lt(key, v)
                    elif op == "lte":
                        q = q.lte(key, v)
                    elif op == "like":
                        q = q.like(key, v)
                    elif op == "ilike":
                        q = q.ilike(key, v)
                    elif op == "is":
                        q = q.is_(key, v if v != "null" else None)
                    elif op == "in":
                        # in.(a,b,c) → ['a','b','c']
                        v_clean = v.strip("()")
                        q = q.in_(key, v_clean.split(","))
                    else:
                        # Неизвестный оператор — игнорим (можно сделать строже)
                        pass
                else:
                    # Без оператора — считаем eq
                    q = q.eq(key, val)

            # order=field.desc[,field.asc]
            if request.args.get("order"):
                for clause in request.args["order"].split(","):
                    clause = clause.strip()
                    if "." in clause:
                        field, _, direction = clause.partition(".")
                        q = q.order(field, desc=(direction.lower() == "desc"))
                    else:
                        q = q.order(clause)

            # limit/offset
            try:
                limit = int(request.args.get("limit", _DB_PROXY_MAX_LIMIT))
                limit = min(limit, _DB_PROXY_MAX_LIMIT)
            except (TypeError, ValueError):
                limit = 1000
            try:
                offset = int(request.args.get("offset", 0))
            except (TypeError, ValueError):
                offset = 0

            if offset > 0:
                q = q.range(offset, offset + limit - 1)
            else:
                q = q.limit(limit)

            r = q.execute()
            out = r.data or []
            if table == "servers":
                out = [_mask_server_secrets(s) for s in out]
            elif table == "server_installations":
                out = [_strip_install_secrets(s) for s in out]
            return jsonify({"success": True, "data": out})

        # ── POST: INSERT ──
        if request.method == "POST":
            body = request.get_json(silent=True) or {}
            _db_proxy_log(table, "INSERT")
            r = sb.table(table).insert(body).execute()
            return jsonify({"success": True, "data": r.data or []})

        # ── PATCH: UPDATE с фильтром в query string ──
        if request.method == "PATCH":
            body = request.get_json(silent=True) or {}
            # Должен быть хотя бы один фильтр
            filters = [(k, v) for k, v in request.args.items() if k not in ("select",)]
            if not filters:
                return jsonify({"success": False, "error": "filter_required"}), 400
            q = sb.table(table).update(body)
            for key, val in filters:
                if "." in val:
                    op, _, v = val.partition(".")
                    if op == "eq":
                        q = q.eq(key, v)
                    elif op == "in":
                        v_clean = v.strip("()")
                        q = q.in_(key, v_clean.split(","))
                    else:
                        q = q.eq(key, v)
                else:
                    q = q.eq(key, val)
            _db_proxy_log(table, f"UPDATE filters={filters}")
            r = q.execute()
            return jsonify({"success": True, "data": r.data or []})

        # ── DELETE ──
        if request.method == "DELETE":
            filters = [(k, v) for k, v in request.args.items() if k not in ("select",)]
            if not filters:
                return jsonify({"success": False, "error": "filter_required"}), 400
            q = sb.table(table).delete()
            for key, val in filters:
                if "." in val:
                    op, _, v = val.partition(".")
                    if op == "eq":
                        q = q.eq(key, v)
                    elif op == "in":
                        v_clean = v.strip("()")
                        q = q.in_(key, v_clean.split(","))
                    else:
                        q = q.eq(key, v)
                else:
                    q = q.eq(key, val)
            _db_proxy_log(table, f"DELETE filters={filters}")
            r = q.execute()
            return jsonify({"success": True, "data": r.data or []})

    except Exception as e:
        app.logger.error(f"db_proxy error on table={table}: {e}")
        return jsonify({"success": False, "error": _err(e)}), 500

    return jsonify({"success": False, "error": "method_not_allowed"}), 405


# === END GENERIC DB PROXY ===



if __name__ == '__main__':
    threading.Thread(target=healthcheck_loop, daemon=True).start()
    # threaded=True — иначе Flask dev-сервер обрабатывает по одному запросу за раз,
    # что при наплыве (рекламная кампания) сериализует /sub/, /admin-api/, /yookassa/webhook
    app.run(host='127.0.0.1', port=5000, threaded=True)
