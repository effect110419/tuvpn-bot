"""
TuVPN — генератор подписок.

JSON-формат (для V2RayN/PC-клиентов) + VLESS URI формат для Shadowrocket.
"""
import json
import base64
from urllib.parse import quote
from routing_rules import (
    DIRECT_DOMAINS, DIRECT_GEOSITE, DIRECT_GEOIP,
    PROXY_DOMAINS, PROXY_GEOSITE,
    BLOCK_GEOSITE, DNS_HOSTS,
)


# Телефон подключается к адресу в белом списке. Сертификат и SNI — sub.tuvpn.ru.
BYPASS_FRONT_ADDR = "153.51.177.109"
BYPASS_FRONT_HOST = "sub.tuvpn.ru"
BYPASS_FRONT_PORT = 443
BYPASS_SSH_PORT = 2222
BYPASS_SSH_USER = "ubuntu"
BYPASS_SSH_KEY = "/root/.ssh/bypass_front"


def is_grpc_server(server: dict) -> bool:
    """flow=grpc — обход через релейный TLS+gRPC, без Vision и без подмены SNI."""
    return (server.get("flow") or "") == "grpc"


def grpc_service_name(server: dict) -> str:
    sid = "".join(ch for ch in str(server.get("short_id") or "x") if ch.isalnum()).lower()[:16] or "x"
    return f"edge.v1.S{sid}"


def bypass_path(server: dict) -> str:
    sid = "".join(ch for ch in str(server.get("short_id") or "x") if ch.isalnum()).lower()[:16] or "x"
    return f"/b/{sid}/"


def build_server_config(server: dict, client_uuid: str) -> dict:
    """
    Собирает один JSON-конфиг для одного сервера (одной страны).

    server — запись из таблицы servers (dict с keys: country_flag, country_name,
             server_ip, server_port, public_key, short_id, sni, flow, fingerprint).
    client_uuid — UUID пользователя в 3X-UI.
    """
    remarks = f"{server['country_flag']} {server['country_name']}"

    return {
        "remarks": remarks,
        "dns": _build_dns(),
        "inbounds": _build_inbounds(),
        "outbounds": _build_outbounds(server, client_uuid),
        "routing": _build_routing(block_quic=is_grpc_server(server)),
        "policy": _build_policy(),
        "stats": {},
        "log": {"loglevel": "warning"},
    }


def build_subscription(servers: list, client_uuid: str) -> list:
    """Массив JSON-конфигов (V2RayN и совместимые)."""
    return [build_server_config(s, client_uuid) for s in servers]


def build_vless_uri(server: dict, client_uuid: str) -> str:
    """vless:// URI для Shadowrocket и совместимых клиентов."""
    ip = server["server_ip"]
    port = int(server["server_port"])
    remark = quote(f"{server['country_flag']} {server['country_name']}")
    if is_grpc_server(server):
        path = quote(bypass_path(server), safe="")
        return (
            f"vless://{client_uuid}@{BYPASS_FRONT_ADDR}:{BYPASS_FRONT_PORT}"
            f"?type=xhttp&security=tls&path={path}&host={BYPASS_FRONT_HOST}&mode=packet-up"
            f"&sni={BYPASS_FRONT_HOST}&fp=firefox&alpn=http/1.1#{remark}"
        )
    if _is_ws_transport(server):
        host = server.get("sni") or ip
        fp = server.get("fingerprint") or "chrome"
        path = quote("/tuvpn-ws", safe="")
        return (
            f"vless://{client_uuid}@{ip}:{port}"
            f"?type=ws&security=tls&path={path}&host={host}&sni={host}&fp={fp}#{remark}"
        )
    pbk = server["public_key"]
    sid = server["short_id"]
    sni = server.get("sni") or "www.bing.com"
    fp = server.get("fingerprint") or "chrome"
    flow = server.get("flow") or "xtls-rprx-vision"
    return (
        f"vless://{client_uuid}@{ip}:{port}"
        f"?type=tcp&security=reality&pbk={pbk}&fp={fp}"
        f"&sni={sni}&sid={sid}&flow={flow}#{remark}"
    )


def build_vless_subscription(servers: list, client_uuid: str) -> str:
    """Base64-строка из vless:// URI — формат подписки для Shadowrocket."""
    uris = "\n".join(build_vless_uri(s, client_uuid) for s in servers)
    return base64.b64encode(uris.encode()).decode()


# ============================================================
# Внутренние строители
# ============================================================

def _build_dns() -> dict:
    return {
        "hosts": dict(DNS_HOSTS),
        "queryStrategy": "UseIPv4",
        "servers": [
            "https://8.8.8.8/dns-query",
            {
                "address": "https://8.8.8.8/dns-query",
                "domains": PROXY_GEOSITE,
            },
            {
                "address": "https://77.88.8.8/dns-query",
                "domains": DIRECT_GEOSITE + DIRECT_DOMAINS,
            },
        ],
    }


def _build_inbounds() -> list:
    return [
        {
            "tag": "socks",
            "listen": "127.0.0.1",
            "port": 10808,
            "protocol": "socks",
            "settings": {"auth": "noauth", "udp": True, "userLevel": 8},
            "sniffing": {"enabled": True, "destOverride": ["http", "tls", "quic"]},
        },
        {
            "tag": "http",
            "listen": "127.0.0.1",
            "port": 10809,
            "protocol": "http",
            "settings": {"userLevel": 8},
            "sniffing": {"enabled": True, "destOverride": ["http", "tls", "quic"]},
        },
    ]


def _is_ws_transport(server: dict) -> bool:
    """Сервер без public_key — это не Reality, а VLESS+WS+TLS за Cloudflare
    (обход DPI-блокировок РКН, см. docs/vpn-servers-ip-block-runbook.md п.9).
    23.11.2026: пробовали мигрировать на XHTTP — оказался нестабильным, откатили на WS."""
    return not server.get("public_key")


def _build_outbounds(server: dict, client_uuid: str) -> list:
    if is_grpc_server(server):
        proxy_outbound = {
            "tag": "proxy",
            "protocol": "vless",
            "settings": {
                "vnext": [{
                    "address": BYPASS_FRONT_ADDR,
                    "port": BYPASS_FRONT_PORT,
                    "users": [{
                        "id": client_uuid,
                        "encryption": "none",
                    }],
                }],
            },
            "streamSettings": {
                "network": "xhttp",
                "security": "tls",
                "xhttpSettings": {
                    "path": bypass_path(server),
                    "host": BYPASS_FRONT_HOST,
                    "mode": "packet-up",
                    "extra": {
                        "uplinkHTTPMethod": "GET",
                        "uplinkDataPlacement": "header",
                        "scMaxEachPostBytes": 16384,
                        "scMaxBufferedPosts": 30,
                        "scMinPostsIntervalMs": "5-10",
                        "xPaddingBytes": "100-1000",
                        "xmux": {
                            "maxConnections": 2,
                            "cMaxReuseTimes": 0,
                            "hKeepAlivePeriod": 0,
                            "hMaxRequestTimes": "600-900",
                            "hMaxReusableSecs": "1800-3000",
                            "maxConcurrency": 0,
                        },
                    },
                },
                "tlsSettings": {
                    "serverName": BYPASS_FRONT_HOST,
                    "fingerprint": "firefox",
                    "alpn": ["http/1.1"],
                },
                "sockopt": {
                    "tcpKeepAliveIdle": 30,
                    "tcpKeepAliveInterval": 10,
                    "tcpUserTimeout": 15000,
                },
            },
        }
    elif _is_ws_transport(server):
        host = server.get("sni") or server["server_ip"]
        proxy_outbound = {
            "tag": "proxy",
            "protocol": "vless",
            "settings": {
                "vnext": [{
                    "address": server["server_ip"],
                    "port": int(server["server_port"]),
                    "users": [{
                        "id": client_uuid,
                        "encryption": "none",
                    }],
                }],
            },
            "streamSettings": {
                "network": "ws",
                "security": "tls",
                "wsSettings": {"path": "/tuvpn-ws", "headers": {"Host": host}},
                "tlsSettings": {"serverName": host, "fingerprint": server.get("fingerprint") or "chrome"},
            },
        }
    else:
        proxy_outbound = {
            "tag": "proxy",
            "protocol": "vless",
            "settings": {
                "vnext": [{
                    "address": server["server_ip"],
                    "port": int(server["server_port"]),
                    "users": [{
                        "id": client_uuid,
                        "encryption": "none",
                        "flow": server.get("flow") or "xtls-rprx-vision",
                    }],
                }],
            },
            "streamSettings": {
                "network": "tcp",
                "security": "reality",
                "tcpSettings": {},
                "realitySettings": {
                    "fingerprint": server.get("fingerprint") or "chrome",
                    "publicKey": server["public_key"],
                    "serverName": server.get("sni") or "www.bing.com",
                    "shortId": server["short_id"],
                },
            },
        }
    return [
        proxy_outbound,
        {"tag": "direct", "protocol": "freedom"},
        {"tag": "block", "protocol": "blackhole"},
        {"tag": "dns-out", "protocol": "dns"},  # === DNS/ROUTING FIX 2026-05 === — DNS напрямую, не через VPN
    ]


def _build_routing(block_quic: bool = False) -> dict:
    rules = []
    # 1. DNS — через VPN
    rules.append({"outboundTag": "dns-out", "port": "53"})
    # QUIC на 443 глушилки режут отдельно от TCP. На обходе его закрываем.
    if block_quic:
        rules.append({"outboundTag": "block", "network": "udp", "port": "443"})
    # 2. Блок
    if BLOCK_GEOSITE:
        rules.append({"outboundTag": "block", "domain": BLOCK_GEOSITE})
    # 3. Конкретные DNS-серверы
    rules.append({"outboundTag": "direct", "ip": ["77.88.8.8"]})
    rules.append({"outboundTag": "proxy", "ip": ["8.8.8.8"]})
    # 4. DIRECT — российские домены (явные)
    if DIRECT_DOMAINS:
        rules.append({"outboundTag": "direct", "domain": DIRECT_DOMAINS})
    # 5. DIRECT — категории geosite
    if DIRECT_GEOSITE:
        rules.append({"outboundTag": "direct", "domain": DIRECT_GEOSITE})
    # 6. PROXY — явные домены (Claude, 18+)
    if PROXY_DOMAINS:
        rules.append({"outboundTag": "proxy", "domain": PROXY_DOMAINS})
    # 7. PROXY — категории geosite (YouTube, Telegram, заблокированные в РФ)
    if PROXY_GEOSITE:
        rules.append({"outboundTag": "proxy", "domain": PROXY_GEOSITE})
    # 8. DIRECT — приватные/локальные IP
    if DIRECT_GEOIP:
        rules.append({"outboundTag": "direct", "ip": DIRECT_GEOIP})
    # === DNS/ROUTING FIX 2026-05 === — catch-all + AsIs strategy
    # Catch-all для всего что не попало в правила выше — отправляем через VPN.
    # Это безопасный дефолт: если новое неизвестное приложение — лучше пусть
    # идёт через VPN (мы скорее блок обходим, чем выпускаем зарубежный трафик).
    rules.append({"outboundTag": "proxy", "network": "tcp,udp"})
    # domainStrategy AsIs: матчим только по домену, не резолвим в IP.
    # Это критично для российских сервисов — иначе домен резолвится через
    # сервер (видит VPN IP) и сматчивается в proxy по geoip.
    return {"domainStrategy": "AsIs", "rules": rules}


def _build_policy() -> dict:
    return {
        "levels": {
            "8": {
                "connIdle": 300,
                "downlinkOnly": 1,
                "handshake": 4,
                "uplinkOnly": 1,
            }
        },
        "system": {
            "statsOutboundDownlink": True,
            "statsOutboundUplink": True,
        },
    }


if __name__ == "__main__":
    # Тестовый запуск с фейковым сервером
    test_server = {
        "country_flag": "🇫🇮",
        "country_name": "Финляндия",
        "server_ip": "89.125.53.210",
        "server_port": 443,
        "public_key": "9q2JxVMnpr1nvhK407R0ymy5k-W_tyE_iEvSLJTXWg8",
        "short_id": "d1a247d5a8",
        "sni": "www.bing.com",
        "flow": "xtls-rprx-vision",
        "fingerprint": "chrome",
    }
    test_uuid = "85e168a1-6d41-4a02-a9a6-0ec46d3e8f0f"
    result = build_subscription([test_server], test_uuid)
    print(json.dumps(result, indent=2, ensure_ascii=False))
