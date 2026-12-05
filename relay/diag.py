"""Test direct de l'historique Pocket Option (à lancer avec le relais ARRÊTÉ, même SSID)."""
import asyncio, os, sys, time
os.environ["RELAY_NO_AUTOSTART"] = "1"
import relay as R

SYM = sys.argv[1] if len(sys.argv) > 1 else "AEDCNY_otc"


async def main():
    src = R.PocketSource(os.environ.get("PO_SSID", "").strip())
    t0 = time.time()
    await src.start()
    print("connecté en %.1fs, compte %s" % (time.time() - t0, src.kind))
    for period in (60, 300):
        for name, args in (("get_candles", (SYM, period, 600)), ("history", (SYM, period))):
            t = time.time()
            try:
                rows = src._norm_bars(await asyncio.wait_for(getattr(src.client, name)(*args), 40))
                print("%-12s période %4ds args=%s : %d bougies en %.1fs%s" % (name, period, args[2:], len(rows), time.time() - t,
                      "  (de %s à %s)" % (time.strftime("%H:%M", time.gmtime(rows[0]["t"])), time.strftime("%H:%M", time.gmtime(rows[-1]["t"]))) if rows else ""))
            except Exception as e:
                print("%-12s période %4ds : ERREUR %r après %.1fs" % (name, period, e, time.time() - t))
    await src.stop()


asyncio.run(main())
