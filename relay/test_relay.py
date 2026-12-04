"""Test du relais sans réseau : l'application ASGI est pilotée directement (source simulée, Telegram simulé)."""
import asyncio, hashlib, hmac, json, os, tempfile, time, urllib.parse

TOKEN = "123456:TEST-TOKEN"
os.environ.update({"RELAY_NO_AUTOSTART": "1", "BOT_TOKEN": TOKEN, "ALLOWED_USER_IDS": "111", "ACCESS_KEY": "cle-navigateur-de-test-123", "SOURCE": "sim",
                   "DATA_DIR": tempfile.mkdtemp(), "ALLOWED_ORIGINS": "https://demo.github.io"})
import relay  # noqa: E402


def sign(user_id: int, token=TOKEN, age=0) -> str:
    d = {"auth_date": str(int(time.time()) - age), "query_id": "AAH", "user": json.dumps({"id": user_id, "first_name": "T"})}
    check = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    d["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode(d)


class Conn:
    def __init__(self, app, origin="https://demo.github.io"):
        self.app, self.inq, self.out = app, asyncio.Queue(), asyncio.Queue()
        self.scope = {"type": "websocket", "path": "/ws", "raw_path": b"/ws", "query_string": b"", "scheme": "ws",
                      "headers": [(b"origin", origin.encode())], "subprotocols": [], "server": ("t", 80), "client": ("c", 1),
                      "asgi": {"version": "3.0"}}
        self.task = None; self.closed = None
        self.inq.put_nowait({"type": "websocket.connect"})

    async def _recv(self): return await self.inq.get()
    async def _send(self, m): await self.out.put(m)
    def start(self): self.task = asyncio.create_task(self.app(self.scope, self._recv, self._send))
    def say(self, obj): self.inq.put_nowait({"type": "websocket.receive", "text": json.dumps(obj)})
    async def get(self, timeout=3):
        while True:
            m = await asyncio.wait_for(self.out.get(), timeout)
            if m["type"] == "websocket.accept": continue
            if m["type"] == "websocket.close": self.closed = m.get("code"); return m
            if m["type"] == "websocket.send": return json.loads(m["text"])
    async def until(self, typ, timeout=5):
        end = time.time() + timeout
        while time.time() < end:
            m = await self.get(timeout=max(0.1, end - time.time()))
            if m.get("type") == typ: return m
        raise AssertionError(f"{typ} non reçu")
    def disconnect(self): self.inq.put_nowait({"type": "websocket.disconnect", "code": 1000})


async def main():
    sent = []
    async def fake_notify(uid, text): sent.append((uid, text))
    cfg = relay.Cfg()
    app = relay.make_app(cfg, notify=fake_notify)
    ok = lambda name: print("OK  ", name)

    # --- signature Telegram
    assert relay.verify_init_data(sign(111), TOKEN, 3600)["id"] == 111; ok("initData valide")
    assert relay.verify_init_data(sign(111, token="autre:token"), TOKEN, 3600) is None; ok("mauvais jeton refusé")
    assert relay.verify_init_data(sign(111, age=7200), TOKEN, 3600) is None; ok("initData périmé refusé")
    assert relay.verify_init_data(sign(111).replace("%22id%22%3A+111", "%22id%22%3A+999"), TOKEN, 3600) is None; ok("initData modifié refusé")

    async with app.router.lifespan_context(app):
        hub = app.state.hub
        # --- origine interdite
        c = Conn(app, origin="https://pirate.example"); c.start(); m = await c.get(); assert c.closed == 4403; ok("origine interdite -> 4403")
        # --- utilisateur non autorisé
        c = Conn(app); c.start(); c.say({"type": "auth", "init": sign(222)}); await c.get(); m = await c.get(); assert c.closed == 4401; ok("utilisateur non autorisé -> 4401")
        # --- initData falsifié
        c = Conn(app); c.start(); c.say({"type": "auth", "init": "hash=abc&user=%7B%22id%22%3A111%7D"}); await c.get(); await c.get(); assert c.closed == 4401; ok("signature falsifiée -> 4401")
        # --- accès navigateur (hors Telegram) par clé personnelle
        c = Conn(app); c.start(); c.say({"type": "auth", "key": "mauvaise-cle-mauvaise-cle"}); await c.get(); await c.get(); assert c.closed == 4401; ok("mauvaise clé navigateur -> 4401")
        c = Conn(app); c.start(); c.say({"type": "auth", "key": "cle-navigateur-de-test-123"}); r = await c.get(); assert r["type"] == "ready"; ok("bonne clé navigateur -> ready")
        assert next(x for x in hub.clients if x.user.get("first_name") == "navigateur").user["id"] == 111; ok("la clé hérite de ton id Telegram (alertes de prix)"); c.disconnect(); await asyncio.sleep(0.2)
        # --- utilisateur autorisé
        c = Conn(app); c.start(); c.say({"type": "auth", "init": sign(111)})
        r = await c.get(); assert r["type"] == "ready" and r["kind"] == "sim" and len(r["assets"]) == 7, r; ok(f"ready ({len(r['assets'])} actifs : {sorted({a['cat'] for a in r['assets']})}, réels et OTC)")
        assert any(a["otc"] for a in r["assets"]) and any(not a["otc"] for a in r["assets"])
        # --- abonnements (symbole inconnu ignoré)
        c.say({"type": "subs", "symbols": ["EURUSD_otc", "AEDCNY_otc", "FAUX"]})
        t = await c.until("ticks"); syms = {x[0] for x in t["list"]}; assert syms <= {"EURUSD_otc", "AEDCNY_otc"} and syms; ok(f"ticks reçus pour {sorted(syms)}")
        assert set(hub.streams) == {"EURUSD_otc", "AEDCNY_otc"}; ok("seuls les flux demandés sont ouverts")
        c.say({"type": "subs", "symbols": ["EURUSD_otc"]}); await asyncio.sleep(0.2)
        assert set(hub.streams) == {"EURUSD_otc"}; ok("désabonnement ferme le flux inutile")
        # --- historique
        c.say({"type": "history", "rid": 7, "s": "EURUSD_otc", "tf": 60, "n": 120})
        h = await c.until("history"); b = h["bars"]
        assert h["rid"] == 7 and len(b) == 120 and h["dig"] >= 2 and all(b[i]["t"] < b[i + 1]["t"] for i in range(len(b) - 1)); ok("historique 120 bougies triées")
        assert all(x["h"] >= max(x["o"], x["c"]) - 1e-9 and x["l"] <= min(x["o"], x["c"]) + 1e-9 for x in b); ok("bougies cohérentes (h/l)")
        c.say({"type": "history", "rid": 8, "s": "EURUSD_otc", "tf": 7, "n": 50}); h = await c.until("history"); assert h["bars"] == []; ok("période invalide -> vide")
        # --- alertes
        await asyncio.sleep(0.8)
        lvl = hub.last["EURUSD_otc"]
        c.say({"type": "alerts", "list": [{"id": "a1", "s": "EURUSD_otc", "p": lvl, "n": "EUR/USD OTC"}, {"id": "a2", "s": "FAUX", "p": 1}]})
        hit = await c.until("alert_hit", 8); assert hit["id"] == "a1"; ok("alert_hit reçu par la page")
        await asyncio.sleep(0.3); assert sent and sent[0][0] == 111 and "🔔" in sent[0][1] and "EUR/USD OTC" in sent[0][1]; ok("message Telegram : " + sent[0][1])
        assert hub.alerts.d.get("111") in (None, []) ; ok("alerte supprimée après déclenchement")
        # --- alerte sans page ouverte : le flux reste actif
        c.say({"type": "alerts", "list": [{"id": "a3", "s": "AEDCNY_otc", "p": 5.0, "n": "AED/CNY OTC"}]}); await asyncio.sleep(0.3)
        c.disconnect(); await asyncio.sleep(0.5)
        assert not hub.clients and "AEDCNY_otc" in hub.streams and "EURUSD_otc" not in hub.streams; ok("page fermée : flux gardé seulement pour l'alerte en attente")
        assert os.path.exists(cfg.data_dir / "alerts.json"); ok("alertes sauvegardées sur disque")
    print("\nTOUS LES TESTS PASSENT")

asyncio.run(main())
