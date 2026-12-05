"""Relais Pocket Option -> mini-app Telegram.

LECTURE SEULE : ce programme ne passe aucun ordre. Il lit les actifs, les bougies et les prix, et les envoie à la mini-app
par WebSocket. Le SSID reste ici (variable d'environnement PO_SSID), il n'est jamais envoyé à la page.

Protocole (JSON) avec la page :
  page  -> {type:"auth", init:"<Telegram initData>"}
  relais-> {type:"ready", kind:"demo|real|sim", assets:[{s,name,otc,payout,cat,active}]}
  page  -> {type:"subs", symbols:["EURUSD_otc", ...]}          (liste complète voulue, remplace la précédente)
  relais-> {type:"ticks", list:[[symbole, prix, ms], ...]}
  page  -> {type:"history", rid:1, s:"EURUSD_otc", tf:60, n:600}
  relais-> {type:"history", rid:1, s, tf, bars:[{t,o,h,l,c}], dig:5}
  page  -> {type:"alerts", list:[{id, s, p, n}]}               (liste complète des alertes de cet utilisateur)
  relais-> {type:"alert_hit", id, s, p}   + message Telegram à l'utilisateur
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import inspect
import json
import re
import logging
import math
import os
import random
import time
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Dict, List, Optional, Set

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

try:  # facultatif
    from dotenv import load_dotenv
    load_dotenv()
except Exception:  # noqa: BLE001
    pass

log = logging.getLogger("relay")
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")

VALID_TF = {5, 10, 15, 30, 60, 120, 180, 300, 600, 900, 1800, 3600, 14400, 86400}
MAX_ROWS = {14400: 300, 86400: 120}


def _ids(value: str) -> Set[int]:
    return {int(x) for x in value.replace(" ", "").split(",") if x.lstrip("-").isdigit()}


class Cfg:
    def __init__(self) -> None:
        e = os.environ.get
        self.ssid = (e("PO_SSID") or "").strip()
        self.bot_token = (e("BOT_TOKEN") or "").strip()
        self.allowed_users = _ids(e("ALLOWED_USER_IDS") or e("ADMIN_IDS") or "")
        self.vip_chat_id = (e("VIP_CHAT_ID") or "").strip()          # facultatif : les membres de ce groupe sont autorisés
        self.allowed_origins = {o.strip().rstrip("/") for o in (e("ALLOWED_ORIGINS") or "").split(",") if o.strip()}
        self.source = (e("SOURCE") or ("pocket" if self.ssid else "sim")).lower()
        self.dev_no_auth = (e("DEV_NO_AUTH") or "0") == "1"
        k = (e("ACCESS_KEY") or "").strip()                          # accès hors Telegram (Chrome / Safari) : clé personnelle, 16 caractères minimum
        self.access_key = k if len(k) >= 16 else ""
        self.auth_max_age = int(e("AUTH_MAX_AGE") or 86400)
        self.max_subs = int(e("MAX_SUBS_PER_CLIENT") or 40)
        self.max_streams = int(e("MAX_STREAMS") or 60)
        self.record = (e("RECORD_SYMS") or "").strip()      # paires enregistrées en permanence : all | real | otc | liste (EURUSD_otc,AEDCNY_otc)
        self.data_dir = Path(e("DATA_DIR") or "./data")
        self.port = int(e("PORT") or 8787)


# ------------------------------------------------------------------ Authentification Telegram

def verify_init_data(init_data: str, token: str, max_age: int, now: Optional[float] = None) -> Optional[dict]:
    """Valide Telegram.WebApp.initData (signature HMAC, âge). Retourne l'utilisateur ou None."""
    try:
        d = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
        got = d.pop("hash", None)
        if not got or not token:
            return None
        check = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, got):
            return None
        if (now or time.time()) - int(d.get("auth_date", "0")) > max_age:
            return None
        user = json.loads(d.get("user", "{}"))
        return user if isinstance(user.get("id"), int) else None
    except Exception:  # noqa: BLE001
        return None


def _tg_call_sync(token: str, method: str, payload: dict) -> dict:
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode())


async def tg_call(token: str, method: str, payload: dict) -> dict:
    return await asyncio.to_thread(_tg_call_sync, token, method, payload)


# ------------------------------------------------------------------ Sources de données

def _dig_from(price: float) -> int:
    txt = f"{price:.8f}".rstrip("0")
    return max(2, len(txt.split(".")[1]) if "." in txt else 3)


def aggregate(bars: List[dict], tf: int) -> List[dict]:
    out: List[dict] = []
    cur: Optional[dict] = None
    for b in bars:
        k = int(b["t"] // tf) * tf
        if cur and cur["t"] == k:
            cur["h"] = max(cur["h"], b["h"]); cur["l"] = min(cur["l"], b["l"]); cur["c"] = b["c"]
        else:
            cur = {"t": k, "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"]}
            out.append(cur)
    return out


def _category(asset_type: str, symbol: str) -> str:
    t = (asset_type or "").lower()
    if "crypto" in t: return "crypto"
    if "currency" in t or "forex" in t: return "currency"
    if "commodit" in t: return "commodity"
    if "stock" in t or "share" in t: return "stock"
    if "index" in t or "indic" in t: return "index"
    return "other"


class PocketSource:
    """Adaptateur BinaryOptionsToolsV2 (non officiel), avec les mêmes appels que le bot AdminLegiT."""
    kind = "demo"

    def __init__(self, ssid: str) -> None:
        self.ssid, self.client = ssid, None
        self._stream_ok = True

    async def start(self) -> None:
        from BinaryOptionsToolsV2.pocketoption import PocketOptionAsync
        self.client = PocketOptionAsync(self.ssid)
        await self.client.wait_for_assets(timeout=60.0)
        self.kind = "demo" if bool(self.client.is_demo()) else "real"
        log.info("Pocket Option connecté (compte %s)", self.kind)

    async def stop(self) -> None:
        if self.client is not None:
            try:
                await self.client.shutdown()
            except Exception:  # noqa: BLE001
                pass

    async def assets(self) -> List[dict]:
        out = []
        for a in await self.client.active_assets():
            sym = a.get("symbol") or ""
            if not sym:
                continue
            out.append({"s": sym, "name": a.get("name") or "", "otc": bool(a.get("is_otc", sym.lower().endswith("_otc"))),
                        "payout": int(a.get("payout") or 0), "cat": _category(a.get("asset_type"), sym),
                        "active": bool(a.get("is_active", True))})
        return out

    @staticmethod
    def _ts(v) -> float:
        if isinstance(v, (int, float)):
            return float(v)
        if hasattr(v, "timestamp"):
            return float(v.timestamp())
        t = str(v)
        try:
            return float(t)
        except ValueError:
            from datetime import datetime, timezone
            d = datetime.fromisoformat(t.replace("Z", "+00:00"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
            return d.timestamp()

    def _norm_bars(self, rows) -> List[dict]:
        out: Dict[int, dict] = {}
        for c in rows or []:
            try:
                t = int(self._ts(c.get("time", c.get("timestamp"))))
                out[t] = {"t": t, "o": float(c["open"]), "h": float(c["high"]), "l": float(c["low"]), "c": float(c["close"])}
            except Exception:  # noqa: BLE001
                continue
        return [out[t] for t in sorted(out)]

    async def _candles(self, symbol: str, period: int, rows: int) -> List[dict]:
        """Bougies : history() d'abord (≈ 4 s, la plus rapide, bougie en cours incluse), puis get_candles (≈ 8 s) ; flux « live » en dernier recours.
        Le recalage sur le prix direct est fait ensuite par le concentrateur (Hub._anchor)."""
        best: List[dict] = []
        for name, args in (("history", (symbol, period)), ("get_candles", (symbol, period, rows))):
            fn = getattr(self.client, name, None)
            if fn is None:
                continue
            try:
                bars = self._norm_bars(await asyncio.wait_for(fn(*args), 14.0))
                log.info("bougies %s %ss via %s : %d", symbol, period, name, len(bars))
                if len(bars) > len(best):
                    best = bars
                if len(best) >= 20:
                    break
            except Exception as e:  # noqa: BLE001
                log.warning("bougies %s %ss via %s : %r", symbol, period, name, e)
        if len(best) < 2:
            return await self._candles_live(symbol, period, rows)
        return best[-rows:]

    async def _with_forming(self, symbol: str, period: int, bars: List[dict], rows: int) -> List[dict]:
        """get_candles ne renvoie que les bougies closes : on ajoute la bougie de la minute en cours (comme Pocket Option)."""
        cur_start = int(time.time() // period * period)
        if bars and bars[-1]["t"] >= cur_start:
            return bars[-rows:]
        try:
            tail = await self._candles_live(symbol, period, 4, hours=max(0.05, 4 * period / 3600.0), wait=4.0)
        except Exception as e:  # noqa: BLE001
            log.warning("bougie en cours %s %ss : %r", symbol, period, e)
            tail = []
        by_t = {b["t"]: b for b in bars}
        for b in tail:
            by_t[b["t"]] = b
        out = [by_t[t] for t in sorted(by_t)]
        log.info("bougies %s %ss : dernière t=%+ds, bougie en cours %s", symbol, period, out[-1]["t"] - cur_start, "ajoutée" if tail else "ABSENTE")
        return out[-rows:]

    async def _candles_live(self, symbol: str, period: int, rows: int, hours: Optional[float] = None, wait: float = 8.0) -> List[dict]:
        keys = ("time", "open", "high", "low", "close")
        merged: Dict[float, dict] = {}
        now = time.time()
        if hours is None:
            hours = min(max(0.1, period * rows / 3600.0), 24 * 120)
        gen = self.client.get_candles_live(symbol, period, hours=hours, max_rows=rows)
        deadline = time.monotonic() + wait
        try:
            it = gen.__aiter__()
            while time.monotonic() < deadline:
                try:
                    batch, cur = await asyncio.wait_for(it.__anext__(), max(0.5, deadline - time.monotonic()))
                except (StopAsyncIteration, asyncio.TimeoutError):
                    break
                for c in list(batch or []) + ([cur] if cur else []):
                    try:
                        merged[self._ts(c["time"])] = {k: c[k] for k in keys}
                    except Exception:  # noqa: BLE001
                        continue
                if merged and max(merged) >= now - 2 * period - 1:
                    break
        finally:
            aclose = getattr(gen, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception:  # noqa: BLE001
                    pass
        return [{"t": int(merged[t]["time"]), "o": float(merged[t]["open"]), "h": float(merged[t]["high"]),
                 "l": float(merged[t]["low"]), "c": float(merged[t]["close"])} for t in sorted(merged)][-rows:]

    async def _paged(self, symbol: str, period: int, rows: int, end_ts: Optional[float] = None) -> List[dict]:
        """Bougies plus anciennes que end_ts : get_candles remonte d'une durée (en secondes) depuis maintenant, on double si besoin."""
        fn = getattr(self.client, "get_candles", None)
        if fn is None:
            return []
        now = time.time()
        end_ts = end_ts or now
        off = int(max(0, now - end_ts) + rows * period)
        got: Dict[int, dict] = {}
        t_end = time.monotonic() + 25.0
        for _ in range(4):
            if time.monotonic() > t_end:
                break
            try:
                part = self._norm_bars(await asyncio.wait_for(fn(symbol, period, off), 12.0))
            except Exception as e:  # noqa: BLE001
                log.warning("pagination %s %ss off=%s : %r", symbol, period, off, e)
                break
            old = min(got) if got else None
            for b in part:
                if b["t"] < end_ts:
                    got[b["t"]] = b
            if len(got) >= rows or not got or (old is not None and min(got) >= old):
                break
            off *= 2
        out = [got[t] for t in sorted(got)]
        log.info("historique %s %ss avant %s : %d bougies", symbol, period, int(end_ts), len(out))
        return out[-rows:]

    async def history(self, sym: str, tf: int, n: int, before: int = 0) -> List[dict]:
        rows = min(n, MAX_ROWS.get(tf, n))
        bars: List[dict] = []
        if before:
            return []                       # Pocket Option ne permet pas de remonter plus loin que get_candles : on ne bloque pas le relais
        try:
            bars = await self._candles(sym, tf, rows)

        except Exception as e:  # noqa: BLE001
            log.warning("bougies %s %ss : %s", sym, tf, e)
        if len(bars) < 2 and tf > 60 and tf % 60 == 0:           # repli : on reconstruit depuis les bougies d'1 minute
            try:
                base = await self._candles(sym, 60, min(1500, rows * tf // 60))
                bars = aggregate(base, tf)[-rows:]
            except Exception as e:  # noqa: BLE001
                log.warning("repli bougies %s : %s", sym, e)
        return bars

    @staticmethod
    def _price(c) -> Optional[float]:
        v = None
        if isinstance(c, dict):
            v = c.get("close", c.get("price", c.get("c")))
        else:
            v = getattr(c, "close", None) or getattr(c, "price", None)
        return float(v) if v is not None else None

    async def stream(self, sym: str):
        """Flux de prix : abonnement natif si la bibliothèque l'offre, sinon lecture régulière de la bougie de 5 s."""
        sub = getattr(self.client, "subscribe_symbol", None)
        if sub is not None and self._stream_ok:
            try:
                it = sub(sym)
                if inspect.isawaitable(it):
                    it = await it
                async for c in it:
                    p = self._price(c)
                    if p is not None:
                        yield p
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("abonnement natif indisponible (%s) : repli sur la lecture régulière", e)
                self._stream_ok = False
        while True:
            bars = await self._candles_live(sym, 5, 3)
            if bars:
                yield bars[-1]["c"]
            await asyncio.sleep(1.0)


class SimSource:
    """Marché simulé pour tester le relais sans compte (SOURCE=sim)."""
    kind = "sim"
    DEF = [("EURUSD", 1.0860, 5, "currency", False), ("EURUSD_otc", 1.0861, 5, "currency", True),
           ("GBPUSD", 1.2740, 5, "currency", False), ("USDJPY_otc", 151.2, 3, "currency", True),
           ("AEDCNY_otc", 1.9740, 5, "currency", True), ("BTCUSD", 96500.0, 2, "crypto", False),
           ("XAUUSD_otc", 2650.0, 2, "commodity", True)]

    def __init__(self) -> None:
        self.p = {s: b for s, b, *_ in self.DEF}
        self.info = {s: (b, d, c, o) for s, b, d, c, o in self.DEF}

    async def start(self) -> None: pass
    async def stop(self) -> None: pass

    async def assets(self) -> List[dict]:
        return [{"s": s, "name": "", "otc": o, "payout": 90 if o else 85, "cat": c, "active": True}
                for s, _b, _d, c, o in self.DEF]

    def _step(self, s: str, p: float, k: float) -> float:
        base = self.info[s][0]
        return p * (1 + (base - p) / base * 0.001 + 0.00004 * k * random.gauss(0, 1))

    async def history(self, sym: str, tf: int, n: int, before: int = 0) -> List[dict]:
        p, t, out = self.p[sym], int(time.time() // tf) * tf, []
        if before:
            t = int(before // tf) * tf - tf
            if t < time.time() - 86400 * 20:
                return []
        for i in range(n):
            c = p; q = self._step(sym, p, math.sqrt(tf)); p = q
            out.append({"t": t - i * tf, "o": q, "h": max(q, c) * 1.00002, "l": min(q, c) * 0.99998, "c": c})
        return out[::-1]

    async def stream(self, sym: str):
        while True:
            self.p[sym] = self._step(sym, self.p[sym], 1.5)
            yield self.p[sym]
            await asyncio.sleep(0.5)


# ------------------------------------------------------------------ Alertes

class AlertBook:
    def __init__(self, path: Path) -> None:
        self.path, self.d = path, {}
        try:
            self.d = json.loads(path.read_text("utf-8"))
        except Exception:  # noqa: BLE001
            self.d = {}

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.d, ensure_ascii=False), "utf-8")
            tmp.replace(self.path)
        except Exception as e:  # noqa: BLE001
            log.warning("sauvegarde des alertes impossible : %s", e)

    def set(self, uid: int, lst: List[dict]) -> None:
        if lst: self.d[str(uid)] = lst
        else: self.d.pop(str(uid), None)
        self.save()

    def symbols(self) -> Set[str]:
        return {a["s"] for lst in self.d.values() for a in lst}


# ------------------------------------------------------------------ Enregistreur de bougies

class Recorder:
    """Construit des bougies exactes à partir du flux direct (la référence, = prix de Pocket Option) et les garde sur le disque.
    M1 persistant (≈ 3 jours) ; S5 en mémoire (≈ 5 h). Les autres périodes sont recomposées à partir de ces deux-là."""
    M1_MAX, S5_MAX = 4500, 3600

    def __init__(self, folder: Path) -> None:
        self.dir = folder
        self.m1: Dict[str, List[list]] = {}
        self.s5: Dict[str, List[list]] = {}
        self.loaded: Set[str] = set()
        self.dirty: Set[str] = set()

    def _file(self, sym: str) -> Path:
        return self.dir / (re.sub(r"[^A-Za-z0-9_]", "_", sym) + ".json")

    def _load(self, sym: str) -> None:
        self.loaded.add(sym)
        try:
            self.m1[sym] = [list(map(float, r)) for r in json.loads(self._file(sym).read_text("utf-8"))]
        except Exception:  # noqa: BLE001
            self.m1[sym] = []
        self.s5.setdefault(sym, [])

    @staticmethod
    def _upd(lst: List[list], t: int, p: float, cap: int, first_of_run: bool) -> None:
        if lst and lst[-1][0] == t:
            b = lst[-1]
            if p > b[2]: b[2] = p
            if p < b[3]: b[3] = p
            b[4] = p
        else:
            lst.append([t, p, p, p, p, 1.0 if first_of_run else 0.0])
            if len(lst) > cap:
                del lst[: len(lst) - cap]

    def tick(self, sym: str, p: float, now: float) -> None:
        fresh = sym not in self.loaded
        if fresh:
            self._load(sym)
        m1, s5 = self.m1[sym], self.s5[sym]
        # la première bougie d'une session est partielle (on n'a pas vu son ouverture) : marquée à ignorer
        self._upd(m1, int(now // 60 * 60), p, self.M1_MAX, fresh or not m1 or now - m1[-1][0] > 150)
        self._upd(s5, int(now // 5 * 5), p, self.S5_MAX, not s5)
        self.dirty.add(sym)

    def save(self) -> None:
        if not self.dirty:
            return
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            for sym in list(self.dirty):
                tmp = self._file(sym).with_suffix(".tmp")
                tmp.write_text(json.dumps(self.m1.get(sym, [])), "utf-8")
                tmp.replace(self._file(sym))
            self.dirty.clear()
        except Exception as e:  # noqa: BLE001
            log.warning("sauvegarde des bougies enregistrées impossible : %s", e)

    def bars(self, sym: str, tf: int) -> List[dict]:
        """Bougies enregistrées (dernier bloc continu, sans bougie partielle), recomposées à la période tf."""
        if sym not in self.loaded:
            self._load(sym)
        base, src = (60, self.m1.get(sym, [])) if tf >= 60 else (5, self.s5.get(sym, []))
        if tf % base:
            return []
        rows = [r for r in src if not r[5]]
        if not rows:
            return []
        start = 0
        for i in range(len(rows) - 1, 0, -1):                 # on ne garde que la dernière série sans trou
            if rows[i][0] - rows[i - 1][0] > base * 1.5:
                start = i
                break
        rows = rows[start:]
        out: List[dict] = []
        for r in rows:
            g = int(r[0] // tf * tf)
            if out and out[-1]["t"] == g:
                b = out[-1]
                b["h"] = max(b["h"], r[2]); b["l"] = min(b["l"], r[3]); b["c"] = r[4]
            else:
                out.append({"t": g, "o": r[1], "h": r[2], "l": r[3], "c": r[4], "_first": r[0]})
        if out and out[0]["_first"] != out[0]["t"] and tf > base:
            out.pop(0)                                        # première période incomplète
        for b in out:
            b.pop("_first", None)
        return out


# ------------------------------------------------------------------ Concentrateur

class Client:
    _n = 0

    def __init__(self, ws, user: dict) -> None:
        Client._n += 1
        self.id, self.ws, self.user = f"c{Client._n}", ws, user
        self.subs: Set[str] = set()
        self.pending: Dict[str, tuple] = {}
        self.tasks: Set[asyncio.Task] = set()
        self.lock = asyncio.Lock()

    async def send(self, obj: dict) -> None:
        async with self.lock:
            await self.ws.send_text(json.dumps(obj, separators=(",", ":")))

    async def writer(self) -> None:
        while True:                                       # regroupe les prix : un message toutes les 100 ms au maximum (fluide)
            await asyncio.sleep(0.1)
            if self.pending:
                items = [[s, p, int(t * 1000)] for s, (p, t) in self.pending.items()]
                self.pending = {}
                await self.send({"type": "ticks", "list": items})


class Hub:
    def __init__(self, source, cfg: Cfg, notify=None) -> None:
        self.src, self.cfg = source, cfg
        self.clients: Set[Client] = set()
        self.owners: Dict[str, Set[str]] = {}
        self.streams: Dict[str, asyncio.Task] = {}
        self.last: Dict[str, float] = {}
        self.last_ts: Dict[str, float] = {}
        self.rec = Recorder(cfg.data_dir / "rec")
        self.recording = hasattr(source, "client")
        self.dig: Dict[str, int] = {}
        self.assets: List[dict] = []
        self.meta: Dict[str, dict] = {}
        self.alerts = AlertBook(cfg.data_dir / "alerts.json")
        self.sem = asyncio.Semaphore(3)
        self.cache: Dict[tuple, tuple] = {}
        self.vip_cache: Dict[int, tuple] = {}
        self.notify = notify or self._notify_telegram
        self.bg: List[asyncio.Task] = []

    async def start(self) -> None:
        await self.src.start()
        await self.refresh_assets()
        self.want("alerts", self.alerts.symbols())
        self._update_rec()
        self.bg.append(asyncio.create_task(self._assets_loop()))
        self.bg.append(asyncio.create_task(self._rec_loop()))

    async def stop(self) -> None:
        for t in [*self.bg, *self.streams.values()]:
            t.cancel()
        self.rec.save()
        await self.src.stop()

    # -- actifs
    async def refresh_assets(self) -> None:
        try:
            lst = await self.src.assets()
        except Exception as e:  # noqa: BLE001
            log.warning("liste des actifs indisponible : %s", e)
            return
        lst.sort(key=lambda a: (a["cat"], a["s"]))
        changed = lst != self.assets
        self.assets, self.meta = lst, {a["s"]: a for a in lst}
        self._update_rec()
        if changed:
            for c in list(self.clients):
                try: await c.send({"type": "assets", "list": lst})
                except Exception: pass  # noqa: BLE001

    def _rec_syms(self) -> Set[str]:
        v = self.cfg.record
        if not v:
            return set()
        k = v.lower()
        if k in ("all", "tout", "toutes", "real", "reel", "réel", "otc"):
            act = [a for a in self.assets if a.get("active", True)]
            if k in ("real", "reel", "réel"):
                act = [a for a in act if not a["otc"]]
            elif k == "otc":
                act = [a for a in act if a["otc"]]
            return {a["s"] for a in act}
        return {x.strip() for x in v.split(",") if x.strip()}

    def _update_rec(self) -> None:
        syms = self._rec_syms()
        if syms != self.owners.get("rec", set()):
            self.want("rec", syms)
            if syms:
                log.info("enregistrement permanent : %d paires", len(syms))

    async def _rec_loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            self.rec.save()

    async def _assets_loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            await self.refresh_assets()

    # -- flux
    def want(self, owner: str, syms) -> None:
        syms = set(syms)
        if syms: self.owners[owner] = syms
        else: self.owners.pop(owner, None)
        need = set().union(*self.owners.values()) if self.owners else set()
        need = {s for s in need if s in self.meta} if self.meta else need
        if len(need) > self.cfg.max_streams:
            need = set(sorted(need)[: self.cfg.max_streams])
        for s in [s for s in self.streams if s not in need]:
            self.streams.pop(s).cancel()
        new = sorted(s for s in need if s not in self.streams)
        for i, s in enumerate(new):                            # démarrage échelonné : pas 150 abonnements d'un coup
            self.streams[s] = asyncio.create_task(self._run(s, 0.0 if len(new) <= 3 else i * 0.25))

    async def _run(self, sym: str, wait: float = 0.0) -> None:
        delay = 1.0
        if wait:
            await asyncio.sleep(wait)
        while True:
            try:
                async for p in self.src.stream(sym):
                    delay = 1.0
                    self.on_tick(sym, p)
                log.info("flux %s terminé, relance", sym)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("flux %s : %s", sym, e)
            await asyncio.sleep(delay)
            delay = min(30.0, delay * 2)

    def on_tick(self, sym: str, p: float) -> None:
        prev, self.last[sym], now = self.last.get(sym), p, time.time()
        self.last_ts[sym] = now
        if self.recording:
            self.rec.tick(sym, p, now)
        for c in self.clients:
            if sym in c.subs:
                c.pending[sym] = (p, now)
        if prev is None:
            return
        for uid, lst in list(self.alerts.d.items()):
            hit = [a for a in lst if a["s"] == sym and (a["p"] - prev) * (a["p"] - p) <= 0]
            if hit:
                self.alerts.set(int(uid), [a for a in lst if a not in hit])
                self.want("alerts", self.alerts.symbols())
                for a in hit:
                    asyncio.create_task(self._fire(int(uid), a, p))

    async def _fire(self, uid: int, a: dict, p: float) -> None:
        dig = self.dig.get(a["s"]) or _dig_from(p)
        name = a.get("n") or a["s"]
        text = f"🔔 Alerte de prix : {name} a atteint {p:.{dig}f} (niveau {a['p']:.{dig}f})"
        for c in list(self.clients):
            if c.user["id"] == uid:
                try: await c.send({"type": "alert_hit", "id": a["id"], "s": a["s"], "p": p})
                except Exception: pass  # noqa: BLE001
        try:
            await self.notify(uid, text)
        except Exception as e:  # noqa: BLE001
            log.warning("message Telegram impossible : %s", e)

    async def _notify_telegram(self, uid: int, text: str) -> None:
        if self.cfg.bot_token:
            await tg_call(self.cfg.bot_token, "sendMessage", {"chat_id": uid, "text": text})

    def set_alerts(self, uid: int, raw) -> int:
        out: List[dict] = []
        for a in raw if isinstance(raw, list) else []:
            try:
                s, p, i = str(a["s"]), float(a["p"]), str(a["id"])[:40]
            except Exception:  # noqa: BLE001
                continue
            if s in self.meta and math.isfinite(p) and p > 0:
                out.append({"id": i, "s": s, "p": p, "n": str(a.get("n") or s)[:40]})
        out = out[:50]
        self.alerts.set(uid, out)
        self.want("alerts", self.alerts.symbols())
        return len(out)

    # -- historique
    async def _anchor(self, sym: str, tf: int, bars: List[dict]) -> None:
        """Le flux direct est la référence (c'est le prix de Pocket Option). Si l'historique de l'API est décalé par rapport à lui,
        on le recale pour que la dernière bougie rejoigne le prix direct (sinon grosse bougie artificielle au raccord)."""
        if not hasattr(self.src, "client"):
            return                                            # simulation : rien à recaler
        mine = self.rec.bars(sym, tf)
        if len(mine) >= 2:
            first = mine[0]["t"]
            old = [b for b in bars if b["t"] < first]
            if old:                                           # l'historique de l'API est recollé sur le début des bougies enregistrées
                delta = mine[0]["o"] - old[-1]["c"]
                if abs(delta) > 1e-9:
                    for b in old:
                        b["o"] += delta; b["h"] += delta; b["l"] += delta; b["c"] += delta
            bars[:] = old + mine
            log.info("historique %s %ss : %d bougies de l'API + %d enregistrées depuis %s UTC", sym, tf, len(old), len(mine), time.strftime("%H:%M", time.gmtime(first)))
            return
        for _ in range(20):                                   # attend un prix direct frais (3 s max)
            if time.time() - self.last_ts.get(sym, 0) < 5:
                break
            await asyncio.sleep(0.15)
        else:
            log.info("calage %s %ss : pas de prix direct frais, historique laissé tel quel", sym, tf)
            return
        live, ref = self.last[sym], bars[-1]["c"]
        rngs = sorted(b["h"] - b["l"] for b in bars[-60:])
        typ = rngs[len(rngs) // 2] if rngs else 0.0
        delta = live - ref
        if abs(delta) <= max(0.3 * typ, 1e-9):
            return
        log.warning("calage %s %ss : historique API %.5f ≠ direct %.5f -> décalage %+.5f appliqué à %d bougies", sym, tf, ref, live, delta, len(bars))
        for b in bars:
            b["o"] += delta; b["h"] += delta; b["l"] += delta; b["c"] += delta

    async def history(self, sym: str, tf: int, n: int, before: int = 0):
        key = (sym, tf, n, before)
        hit = self.cache.get(key)
        if hit and time.time() - hit[0] < 15:
            return hit[1]
        async with self.sem:
            bars = await self.src.history(sym, tf, n, before)
        if bars and not before:
            await self._anchor(sym, tf, bars)
        if bars:
            self.dig[sym] = max(_dig_from(bars[-1]["c"]), self.dig.get(sym, 0))
        res = (bars, self.dig.get(sym, 0))
        self.cache[key] = (time.time(), res)
        if len(self.cache) > 200:
            self.cache.pop(next(iter(self.cache)))
        return res

    # -- autorisation
    async def allowed(self, user: dict) -> bool:
        uid = user["id"]
        if uid in self.cfg.allowed_users:
            return True
        if self.cfg.vip_chat_id and self.cfg.bot_token:
            hit = self.vip_cache.get(uid)
            if hit and time.time() - hit[0] < 600:
                return hit[1]
            ok = False
            try:
                r = await tg_call(self.cfg.bot_token, "getChatMember", {"chat_id": self.cfg.vip_chat_id, "user_id": uid})
                ok = r.get("ok") and r["result"].get("status") in ("creator", "administrator", "member", "restricted")
            except Exception as e:  # noqa: BLE001
                log.warning("vérification du groupe VIP impossible : %s", e)
            self.vip_cache[uid] = (time.time(), bool(ok))
            return bool(ok)
        return False


# ------------------------------------------------------------------ Application

async def ws_endpoint(ws: WebSocket) -> None:
    hub: Hub = ws.app.state.hub
    cfg = hub.cfg
    origin = (ws.headers.get("origin") or "").rstrip("/")
    if cfg.allowed_origins and origin not in cfg.allowed_origins:
        await ws.close(code=4403)
        return
    await ws.accept()
    client: Optional[Client] = None
    writer: Optional[asyncio.Task] = None
    try:
        first = json.loads(await asyncio.wait_for(ws.receive_text(), 10))
        if first.get("type") != "auth":
            raise ValueError("auth attendu")
        if cfg.dev_no_auth:
            user = {"id": 0, "first_name": "dev"}
        else:
            key = str(first.get("key") or "")
            if key and cfg.access_key and hmac.compare_digest(key.encode(), cfg.access_key.encode()):
                user = {"id": next(iter(sorted(cfg.allowed_users)), 0), "first_name": "navigateur"}
            else:
                if key:
                    await asyncio.sleep(1.5)                          # freine les essais de clé
                user = verify_init_data(str(first.get("init") or ""), cfg.bot_token, cfg.auth_max_age)
                if user and not await hub.allowed(user):
                    user = None
            if not user:
                await ws.send_text(json.dumps({"type": "error", "message": "Accès refusé"}))
                await ws.close(code=4401)
                return
        client = Client(ws, user)
        hub.clients.add(client)
        writer = asyncio.create_task(client.writer())
        await client.send({"type": "ready", "kind": hub.src.kind, "assets": hub.assets})
        while True:
            raw = await ws.receive_text()
            if len(raw) > 20000:
                continue
            try:
                m = json.loads(raw)
            except ValueError:
                continue
            t = m.get("type")
            if t == "ping":
                await client.send({"type": "pong"})
            elif t == "subs":
                syms = [s for s in m.get("symbols", []) if isinstance(s, str) and s in hub.meta][: cfg.max_subs]
                client.subs = set(syms)
                hub.want(client.id, client.subs)
                now = time.time()
                for s in syms:
                    if s in hub.last:
                        client.pending[s] = (hub.last[s], now)
            elif t == "history":
                async def job(m=m):
                    s, tf = m.get("s"), m.get("tf")
                    if s not in hub.meta or tf not in VALID_TF:
                        await client.send({"type": "history", "rid": m.get("rid"), "s": s, "tf": tf, "bars": []})
                        return
                    n = max(20, min(int(m.get("n") or 600), 600))
                    bars, dig = await hub.history(s, tf, n, int(m.get("before") or 0))
                    await client.send({"type": "history", "rid": m.get("rid"), "s": s, "tf": tf, "bars": bars, "dig": dig})
                task = asyncio.create_task(job())
                client.tasks.add(task)
                task.add_done_callback(client.tasks.discard)
            elif t == "alerts":
                if user["id"]:
                    hub.set_alerts(user["id"], m.get("list"))
    except (WebSocketDisconnect, asyncio.TimeoutError, ValueError, RuntimeError):
        pass
    finally:
        if writer: writer.cancel()
        if client:
            for t in client.tasks: t.cancel()
            hub.clients.discard(client)
            hub.want(client.id, set())


async def health(request) -> JSONResponse:
    hub: Hub = request.app.state.hub
    return JSONResponse({"ok": True, "source": hub.src.kind, "assets": len(hub.assets), "clients": len(hub.clients),
                         "streams": len(hub.streams), "alerts": sum(len(v) for v in hub.alerts.d.values())},
                        headers={"Access-Control-Allow-Origin": "*"})


def make_app(cfg: Optional[Cfg] = None, source=None, notify=None) -> Starlette:
    cfg = cfg or Cfg()

    @asynccontextmanager
    async def lifespan(app: Starlette):
        src = source or (PocketSource(cfg.ssid) if cfg.source == "pocket" else SimSource())
        if cfg.source == "pocket" and not cfg.ssid and source is None:
            raise RuntimeError("PO_SSID manquant (ou mets SOURCE=sim pour tester sans compte)")
        if not cfg.dev_no_auth and not (cfg.allowed_users or cfg.vip_chat_id or cfg.access_key):
            log.warning("Aucun ALLOWED_USER_IDS / ADMIN_IDS / VIP_CHAT_ID : personne ne pourra se connecter.")
        if not cfg.allowed_origins:
            log.warning("ALLOWED_ORIGINS est vide : l'origine de la page n'est pas vérifiée.")
        app.state.hub = hub = Hub(src, cfg, notify)
        await hub.start()
        try:
            yield
        finally:
            await hub.stop()

    return Starlette(routes=[Route("/health", health), WebSocketRoute("/ws", ws_endpoint)], lifespan=lifespan)


app = make_app() if os.environ.get("RELAY_NO_AUTOSTART") != "1" else None

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("relay:app", host="0.0.0.0", port=Cfg().port, log_level="info")
