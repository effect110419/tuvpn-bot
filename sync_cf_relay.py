"""
TuVPN — синхронизация клиентов на CF-релее (VLESS+WS+TLS за Cloudflare Tunnel).

Отдельный raw-xray на 89.127.208.203, не управляется через 3X-UI (см.
docs/vpn-servers-ip-block-runbook.md п.9 и CF_UNIVERSAL_SERVER в proxy.py).
Берёт все активные подписки из Supabase и переписывает xray config.json на
релее, если список клиентов изменился. Запускается по cron на APP-сервере.
"""
import json
import subprocess
import sys

from config import SUPABASE_URL, SUPABASE_KEY
from supabase import create_client

RELAY_HOST = "root@89.127.208.203"
RELAY_SSH_KEY = "/root/.ssh/id_ed25519"
RELAY_SSH_PORT = "2222"  # 22 заблокирован исходящим файрволом провайдера APP-сервера
SSH_OPTS = ["-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=10"]
REMOTE_CONFIG_PATH = "/usr/local/etc/xray/config.json"
LOCAL_TMP_PATH = "/tmp/cf_relay_config.json"
LISTEN_PORT = 10000
WS_PATH = "/tuvpn-ws"  # 2026-11-23: откат с XHTTP обратно на WS — XHTTP был нестабилен


def build_config(clients: list) -> dict:
    return {
        "log": {"loglevel": "warning"},
        "inbounds": [
            {
                "listen": "127.0.0.1",
                "port": LISTEN_PORT,
                "protocol": "vless",
                "settings": {"clients": clients, "decryption": "none"},
                "streamSettings": {
                    "network": "ws",
                    "wsSettings": {"path": WS_PATH},
                },
            }
        ],
        "outbounds": [{"protocol": "freedom", "settings": {}}],
    }


def fetch_active_clients() -> list:
    sb = create_client(SUPABASE_URL, SUPABASE_KEY)
    r = sb.table("subscriptions").select("user_id,sub_url,expires_at,devices,status").eq("status", "active").execute()
    clients = []
    seen = set()
    for row in r.data or []:
        sub_url = row.get("sub_url") or ""
        if "/sub/" not in sub_url:
            continue
        client_uuid = sub_url.split("/sub/")[-1].strip()
        if not client_uuid or client_uuid in seen:
            continue
        seen.add(client_uuid)
        expires_raw = row.get("expires_at")
        expire_ms = 0
        if expires_raw:
            from datetime import datetime, timezone
            try:
                dt = datetime.fromisoformat(expires_raw.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if dt <= datetime.now(timezone.utc):
                    continue
                expire_ms = int(dt.timestamp() * 1000)
            except Exception:
                continue
        try:
            limit_ip = int(row.get("devices") or 1)
        except (TypeError, ValueError):
            limit_ip = 1
        clients.append({
            "id": client_uuid,
            "email": f"user_{row.get('user_id')}",
            "expiryTime": expire_ms,
            "limitIp": max(1, limit_ip),
            "enable": True,
        })
    return clients


def main():
    clients = fetch_active_clients()
    if not clients:
        print("no active clients, aborting (safety: не затираем конфиг пустым списком)")
        sys.exit(1)

    config = build_config(clients)
    with open(LOCAL_TMP_PATH, "w") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)

    # Сравниваем с текущим конфигом на релее — рестартуем xray только при изменении
    remote_current = subprocess.run(
        ["ssh", "-i", RELAY_SSH_KEY, "-p", RELAY_SSH_PORT, *SSH_OPTS, RELAY_HOST, f"cat {REMOTE_CONFIG_PATH} 2>/dev/null"],
        capture_output=True, text=True
    ).stdout
    try:
        remote_obj = json.loads(remote_current) if remote_current.strip() else None
    except Exception:
        remote_obj = None

    if remote_obj == config:
        print(f"no changes, {len(clients)} clients, skip restart")
        return

    subprocess.run(["scp", "-i", RELAY_SSH_KEY, "-P", RELAY_SSH_PORT, *SSH_OPTS, LOCAL_TMP_PATH, f"{RELAY_HOST}:{REMOTE_CONFIG_PATH}"], check=True)
    subprocess.run(["ssh", "-i", RELAY_SSH_KEY, "-p", RELAY_SSH_PORT, *SSH_OPTS, RELAY_HOST, "systemctl restart xray"], check=True)
    print(f"updated and restarted, {len(clients)} clients")


if __name__ == "__main__":
    main()
