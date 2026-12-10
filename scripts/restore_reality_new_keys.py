"""Восстановление Reality-inbound с НОВЫМ keypair (старый приватный ключ не был
сохранён перед миграцией на WS, восстановить его точно невозможно).
Usage: python3 restore_reality_new_keys.py <code> <private_key> <public_key> <sni> <short_id>
"""
import json
import sys

sys.path.insert(0, "/root/tuvpn")
import proxy
from config import SUPABASE_URL, SUPABASE_KEY
from supabase import create_client


def main(code, private_key, public_key, sni, short_id):
    sb = create_client(SUPABASE_URL, SUPABASE_KEY)
    server = sb.table("servers").select("*").eq("code", code).execute().data[0]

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
    print(f"[{code}] clients: {len(clients)}")
    for c in clients:
        c["flow"] = "xtls-rprx-vision"
    settings["clients"] = clients
    full_inbound["settings"] = json.dumps(settings)

    full_inbound["listen"] = ""
    full_inbound["streamSettings"] = json.dumps({
        "network": "tcp",
        "security": "reality",
        "externalProxy": [],
        "realitySettings": {
            "show": False,
            "xver": 0,
            "target": f"{sni}:443",
            "serverNames": [sni],
            "privateKey": private_key,
            "minClientVer": "",
            "maxClientVer": "",
            "maxTimediff": 0,
            "shortIds": [short_id],
            "mldsa65Seed": "",
            "settings": {
                "publicKey": public_key,
                "fingerprint": "firefox",
                "serverName": "",
                "spiderX": "/",
                "mldsa65Verify": "",
            },
            "publicKey": public_key,
        },
        "tcpSettings": {"acceptProxyProtocol": False, "header": {"type": "none"}},
    })

    sess2, srv2 = proxy.xui_session(server)
    r2 = sess2.post(f"{url}/panel/api/inbounds/update/{iid}", json=full_inbound, timeout=20)
    result = r2.json()
    print(f"[{code}] restore result: {result.get('success')}, msg={result.get('msg')}")

    sb.table("servers").update({
        "public_key": public_key,
        "short_id": short_id,
        "sni": sni,
        "flow": "xtls-rprx-vision",
    }).eq("code", code).execute()
    print(f"[{code}] servers row public_key updated to match new keypair")


if __name__ == "__main__":
    main(*sys.argv[1:6])
