import asyncio, hashlib, hmac, json, logging, os, sqlite3, time
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import ClientSession, ClientTimeout, web

TOKEN = os.environ["BOT_TOKEN"]
API = os.getenv("BOT_API", "https://31.76.29.36:8081").rstrip("/")
SSL = False if os.getenv("BOT_API_INSECURE") == "1" else True  # 1 = самоподписанный сертификат
PUBLIC_URL = (os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL", "")).rstrip("/")
PORT = int(os.getenv("PORT", "8080"))
CONTROLS = {"180+2": "⚡ 3+2", "300+3": "🔥 5+3", "600+0": "🐢 10+0"}
LIVE = ("created", "started")
log = logging.getLogger("chess")

db = sqlite3.connect(os.getenv("DB_PATH", "chess.db"))
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS players(id INTEGER PRIMARY KEY, name TEXT, rating REAL DEFAULT 1200,
  wins INT DEFAULT 0, losses INT DEFAULT 0, draws INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS games(id TEXT PRIMARY KEY, white INT, black INT, created REAL,
  status TEXT DEFAULT 'active', winner TEXT, dw REAL, db REAL);
""")
queue: dict[int, str] = {}  # user_id -> контроль
lock = asyncio.Lock()
http: ClientSession


async def api(method, **params):
    async with http.post(f"{API}/bot{TOKEN}/{method}", json=params, ssl=SSL) as r:
        data = await r.json(content_type=None)
    if not data.get("ok"):
        raise RuntimeError(f"{method}: {data.get('description')}")
    return data["result"]


async def send(chat, text, buttons=None):
    extra = {"reply_markup": {"inline_keyboard": buttons}} if buttons else {}
    try:
        await api("sendMessage", chat_id=chat, text=text, **extra)
    except Exception as e:
        log.warning("send %s: %s", chat, e)
        if extra:  # вдруг сервер не умеет какие-то кнопки
            urls = [b["url"] for row in buttons for b in row if "url" in b]
            try:
                await api("sendMessage", chat_id=chat, text="\n".join([text, *urls]))
            except Exception as e2:
                log.warning("send %s: %s", chat, e2)


def player(uid):
    return db.execute("SELECT * FROM players WHERE id=?", (uid,)).fetchone()


def upsert(user):
    name = user.get("first_name") or user.get("username") or "Аноним"
    with db:
        db.execute("INSERT INTO players(id,name) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET name=?",
                   (user["id"], name, name))


def active(uid):
    return db.execute("SELECT * FROM games WHERE status='active' AND ? IN (white,black)", (uid,)).fetchone()


def link(gid, color):
    return f"https://lichess.org/game/{gid}?color={color}"


def menu():
    rows = [[{"text": t, "callback_data": f"find:{c}"} for c, t in CONTROLS.items()]]
    if PUBLIC_URL:
        rows.append([{"text": "🏆 Рейтинг", "web_app": {"url": PUBLIC_URL}}])
    return rows


async def find(uid, control):
    async with lock:
        if active(uid):
            return await send(uid, "У тебя уже есть партия. Доиграй или жми /cancel, если она не началась.")
        rating = player(uid)["rating"]
        rivals = [u for u, c in queue.items() if c == control and u != uid]
        if not rivals:
            queue[uid] = control
            return await send(uid, "Ищу соперника… /cancel — передумать")
        rival = min(rivals, key=lambda u: abs(player(u)["rating"] - rating))
        limit, inc = control.split("+")
        try:
            async with http.post("https://lichess.org/api/challenge/open", data={
                    "rated": "false", "clock.limit": limit, "clock.increment": inc,
                    "name": "Flashgram Chess"}) as r:
                r.raise_for_status()
                data = await r.json()
            gid = (data.get("challenge") or data)["id"]
        except Exception as e:
            log.error("lichess: %s", e)
            queue[uid] = control
            return await send(uid, "Личес не отвечает. Ты в очереди, ткни кнопку ещё раз чуть позже.", menu())
        del queue[rival]
        queue.pop(uid, None)
        white, black = sorted([uid, rival], key=lambda _: os.urandom(1))
        with db:
            db.execute("INSERT INTO games(id,white,black,created) VALUES(?,?,?,?)", (gid, white, black, time.time()))
    for me, foe, color, ru in ((white, black, "white", "белыми"), (black, white, "black", "чёрными")):
        p = player(foe)
        await send(me, f"Соперник: {p['name']} ({p['rating']:.0f}). Играешь {ru}.\n"
                       "Открой ссылку и прими вызов. Никому её не пересылай.",
                   [[{"text": "♟ Играть на Lichess", "url": link(gid, color)}]])


def finish(g, winner):
    """Эло, K=32. winner: white / black / None (ничья)."""
    w, b = player(g["white"]), player(g["black"])
    score = {"white": 1, "black": 0}.get(winner, 0.5)
    delta = 32 * (score - 1 / (1 + 10 ** ((b["rating"] - w["rating"]) / 400)))
    with db:
        for p, d, s in ((w, delta, score), (b, -delta, 1 - score)):
            db.execute("UPDATE players SET rating=rating+?, wins=wins+?, losses=losses+?, draws=draws+? WHERE id=?",
                       (d, s == 1, s == 0, s == 0.5, p["id"]))
        db.execute("UPDATE games SET status='done', winner=?, dw=?, db=? WHERE id=?",
                   (winner, delta, -delta, g["id"]))
    return delta


def close(gid):
    with db:
        db.execute("UPDATE games SET status='void' WHERE id=?", (gid,))


async def lichess_state(gid):
    async with http.get(f"https://lichess.org/game/export/{gid}",
                        headers={"Accept": "application/json"}) as r:
        if r.status == 404:
            return {"status": "created"}
        r.raise_for_status()
        return await r.json()


async def check(g):
    data = await lichess_state(g["id"])
    async with lock:
        fresh = db.execute("SELECT status FROM games WHERE id=?", (g["id"],)).fetchone()
        if fresh["status"] != "active":
            return
        status = data["status"]
        if status in LIVE:
            if status == "created" and time.time() - g["created"] > 900:
                close(g["id"])
                for u in (g["white"], g["black"]):
                    await send(u, "Партия так и не началась, отменил.", menu())
        elif status in ("aborted", "noStart", "unknownFinish"):
            close(g["id"])
            for u in (g["white"], g["black"]):
                await send(u, "Партия отменена, рейтинг не тронут.", menu())
        else:
            delta = finish(g, data.get("winner"))
            for u, d in ((g["white"], delta), (g["black"], -delta)):
                await send(u, f"Партия окончена. Рейтинг: {player(u)['rating']:.0f} ({d:+.0f})", menu())


async def watcher():
    while True:
        for g in db.execute("SELECT * FROM games WHERE status='active'").fetchall():
            try:
                await check(g)
            except Exception as e:
                log.warning("check %s: %s", g["id"], e)
                if getattr(e, "status", 0) == 429:
                    await asyncio.sleep(60)
            await asyncio.sleep(1)
        await asyncio.sleep(10)


async def cancel(uid):
    if queue.pop(uid, None):
        return await send(uid, "Вышел из очереди.", menu())
    g = active(uid)
    if not g:
        return await send(uid, "Отменять нечего.", menu())
    if (await lichess_state(g["id"]))["status"] != "created":
        return await send(uid, "Партия уже идёт. Сдавайся на личесе, если припекло.")
    close(g["id"])
    for u in (g["white"], g["black"]):
        await send(u, "Партия отменена.", menu())


async def handle(upd):
    if q := upd.get("callback_query"):
        upsert(q["from"])
        try:
            await api("answerCallbackQuery", callback_query_id=q["id"])
        except Exception as e:
            log.warning(e)
        control = q.get("data", "").removeprefix("find:")
        if control in CONTROLS:
            await find(q["from"]["id"], control)
    elif (m := upd.get("message")) and m["chat"]["type"] == "private":
        upsert(m["from"])
        if m.get("text", "").startswith("/cancel"):
            await cancel(m["from"]["id"])
        else:
            await send(m["chat"]["id"], "♟ Выбирай контроль — подберу соперника по рейтингу.", menu())


async def poll():
    offset = 0
    try:
        await api("deleteWebhook")
    except Exception as e:
        log.warning(e)
    while True:
        try:
            for upd in await api("getUpdates", offset=offset, timeout=25):
                offset = upd["update_id"] + 1
                try:
                    await handle(upd)
                except Exception:
                    log.exception("update")
        except Exception as e:
            log.warning("poll: %s", type(e).__name__ if TOKEN in str(e) else e)
            await asyncio.sleep(3)


def auth(init_data):
    """Проверка подписи initData мини-аппа."""
    d = dict(parse_qsl(init_data))
    given = d.pop("hash", "")
    check_str = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    good = hmac.new(secret, check_str.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(good.encode(), given.encode()) or time.time() - int(d.get("auth_date", 0)) > 86400:
        return None
    return json.loads(d["user"])


async def stats(request):
    out = {"me": None, "history": [], "active": None}
    out["top"] = [dict(r) for r in db.execute(
        "SELECT name, round(rating) rating, wins+losses+draws games FROM players "
        "WHERE wins+losses+draws>0 ORDER BY rating DESC LIMIT 20")]
    if user := auth(request.headers.get("X-Init-Data", "")):
        upsert(user)
        uid = user["id"]
        me = dict(player(uid))
        me["place"] = 1 + db.execute("SELECT count(*) FROM players WHERE rating>? AND wins+losses+draws>0",
                                     (me["rating"],)).fetchone()[0]
        out["me"] = me
        for g in db.execute("SELECT * FROM games WHERE status='done' AND ? IN (white,black) "
                            "ORDER BY created DESC LIMIT 10", (uid,)):
            white = g["white"] == uid
            won = g["winner"] == ("white" if white else "black")
            out["history"].append({
                "foe": player(g["black"] if white else g["white"])["name"],
                "result": "draw" if not g["winner"] else "win" if won else "loss",
                "delta": round(g["dw"] if white else g["db"]),
                "url": f"https://lichess.org/{g['id']}"})
        if g := active(uid):
            out["active"] = link(g["id"], "white" if g["white"] == uid else "black")
    return web.json_response(out)


async def main():
    global http
    http = ClientSession(timeout=ClientTimeout(total=40))
    app = web.Application()
    app.router.add_get("/", page_response)
    app.router.add_get("/api/stats", stats)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    if PUBLIC_URL:
        try:
            await api("setChatMenuButton", menu_button={"type": "web_app", "text": "Рейтинг",
                                                        "web_app": {"url": PUBLIC_URL}})
        except Exception as e:
            log.warning("menu button: %s", type(e).__name__)
    await asyncio.gather(poll(), watcher())


async def page_response(request):
    return web.FileResponse(Path(__file__).with_name("index.html"))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
