from flask import Flask, request, jsonify
import requests, os, time, threading
from collections import deque

app = Flask(__name__)

BOT_TOKEN = os.environ["TG_BOT_TOKEN"]
CHAT_ID   = os.environ["TG_CHAT_ID"]
PREFIX    = os.environ.get("TG_PREFIX", "[FLU]")

REMINDER_SEC = int(os.environ.get("REMINDER_SEC", "300"))   # 5 минут
CHECK_EVERY  = int(os.environ.get("CHECK_EVERY", "10"))     # проверка каждые 10 сек
TG_RATE_SEC  = float(os.environ.get("TG_RATE_SEC", "1.0"))  # на всякий случай

SERVER_ALIAS = {
    "vps-e793f46a": "cdn5",
    "vps-c7ad3eb3": "cdn2",
    "vps-2d4331a1": "cdn1",
}

# stream -> {
#   status: ONLINE/OFFLINE,
#   server: str,
#   offline_since: int|None,
#   alert_sent: bool
# }
STATE = {}
LOCK = threading.Lock()

# очередь сообщений в телеграм (чтобы не ловить 429)
Q = deque()
QLOCK = threading.Lock()

def tg_api_send(text: str):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    r = requests.post(url, json={"chat_id": CHAT_ID, "text": text}, timeout=10)
    if r.status_code == 429:
        try:
            retry = int(r.json().get("parameters", {}).get("retry_after", 30))
        except Exception:
            retry = 30
        return False, retry
    return True, 0

def enqueue(text: str):
    with QLOCK:
        Q.append(text)

def sender_loop():
    while True:
        msg = None
        with QLOCK:
            if Q:
                msg = Q.popleft()
        if not msg:
            time.sleep(0.1)
            continue

        ok, retry = tg_api_send(msg)
        if not ok:
            with QLOCK:
                Q.appendleft(msg)
            time.sleep(retry)
            continue

        time.sleep(TG_RATE_SEC)

def normalize_server(raw: str) -> str:
    if not raw:
        return "unknown"
    short = raw.split(".")[0]
    return SERVER_ALIAS.get(short, short)

def normalize(payload):
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        return [payload]
    return []

def reminder_loop():
    while True:
        time.sleep(CHECK_EVERY)
        now = int(time.time())
        to_send = []

        with LOCK:
            for stream, st in STATE.items():
                if st.get("status") != "OFFLINE":
                    continue
                if st.get("alert_sent"):
                    continue
                since = st.get("offline_since")
                if since and (now - since) >= REMINDER_SEC:
                    st["alert_sent"] = True
                    mins = max(1, int((now - since) / 60))
                    to_send.append((st.get("server", "unknown"), stream, mins))

        for server, stream, mins in to_send:
            enqueue(f"{PREFIX} {server} | {stream} OFFLINE ❌ уже {mins} мин (не поднялся за 5 мин)")

@app.post("/flussonic")
def flussonic_events():
    payload = request.get_json(silent=True)
    items = normalize(payload)
    now = int(time.time())

    for ev in items:
        event = ev.get("event")
        stream = ev.get("media") or ev.get("stream") or ev.get("name")
        server = normalize_server(ev.get("server") or ev.get("host") or request.host)

        if not event or not stream:
            continue

        # OFFLINE старт таймера (без уведомления сразу)
        if event in ("source_closed", "source_lost"):
            with LOCK:
                prev = STATE.get(stream, {})
                if prev.get("status") != "OFFLINE":
                    STATE[stream] = {
                        "status": "OFFLINE",
                        "server": server,
                        "offline_since": now,
                        "alert_sent": False,
                    }
                else:
                    # уже оффлайн — обновим сервер, таймер не трогаем
                    STATE[stream]["server"] = server

        # ONLINE — просто сбрасываем состояние (без уведомлений)
        elif event in ("source_started", "source_opened"):
            with LOCK:
                STATE[stream] = {
                    "status": "ONLINE",
                    "server": server,
                    "offline_since": None,
                    "alert_sent": False,
                }

        # остальные события игнорим

    return jsonify({"ok": True})

@app.get("/health")
def health():
    return "ok"

if __name__ == "__main__":
    threading.Thread(target=sender_loop, daemon=True).start()
    threading.Thread(target=reminder_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=9055)
