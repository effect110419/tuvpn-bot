"""
Разовый скрипт миграции одного v2-сервера (3X-UI) с VLESS+Reality на VLESS+WS
за Cloudflare Tunnel. НЕ трогает список клиентов (только убирает flow у каждого
— он несовместим с WS), сохраняет все их id/limitIp/expiryTime как есть.

Запускать на APP-сервере: python3 migrate_server_to_ws.py <server_code>
"""
import json
import sys

sys.path.insert(0, "/root/tuvpn")
import proxy
from config import SUPABASE_URL, SUPABASE_KEY
from supabase import create_client

WS_PATH = "/tuvpn-ws"


def main(code: str):
    sb = create_client(SUPABASE_URL, SUPABASE_KEY)
    server = sb.table("servers").select("*").eq("code", code).execute().data[0]
    print(f"[{code}] migrating inbound_id={server['inbound_id']} panel={server['panel_url']}")

    sess, srv = proxy.xui_session(server)
    url = srv["panel_url"].rstrip("/")
    iid = int(srv["inbound_id"])

    r = sess.get(f"{url}/xui/API/inbounds/list", timeout=15)
    data = r.json()
    full_inbound = None
    for ib in data.get("obj", []):
        if int(ib.get("id", 0)) == iid:
            full_inbound = ib
            break
    if full_inbound is None:
        print("INBOUND NOT FOUND, abort")
        return

    settings_raw = full_inbound.get("settings", "{}")
    settings = json.loads(settings_raw) if isinstance(settings_raw, str) else (settings_raw or {})
    clients = settings.get("clients", [])
    print(f"[{code}] clients before: {len(clients)}")
    for c in clients:
        c.pop("flow", None)
    settings["clients"] = clients
    full_inbound["settings"] = json.dumps(settings)

    full_inbound["listen"] = "127.0.0.1"
    full_inbound["streamSettings"] = json.dumps({
        "network": "ws",
        "wsSettings": {"path": WS_PATH},
    })

    sess2, srv2 = proxy.xui_session(server)
    r2 = sess2.post(f"{url}/panel/api/inbounds/update/{iid}", json=full_inbound, timeout=20)
    result = r2.json()
    print(f"[{code}] update result: {result.get('success')}, msg={result.get('msg')}")


if __name__ == "__main__":
    main(sys.argv[1])
