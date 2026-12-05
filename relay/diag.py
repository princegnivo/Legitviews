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
    print("\n--- Comparaison historique / direct sur", SYM, "---")
    try:
        rows = src._norm_bars(await asyncio.wait_for(src.client.get_candles(SYM, 60, 600), 40))
        print("3 dernières bougies M1 (get_candles) :")
        for b in rows[-3:]:
            print("   %s  o=%.5f h=%.5f l=%.5f c=%.5f" % (time.strftime("%H:%M:%S", time.gmtime(b["t"])), b["o"], b["h"], b["l"], b["c"]))
    except Exception as e:
        print("get_candles M1 : ERREUR %r" % (e,))
    try:
        live = await src._candles_live(SYM, 60, 3)
        print("bougies M1 (get_candles_live) :")
        for b in live[-3:]:
            print("   %s  o=%.5f h=%.5f l=%.5f c=%.5f" % (time.strftime("%H:%M:%S", time.gmtime(b["t"])), b["o"], b["h"], b["l"], b["c"]))
    except Exception as e:
        print("get_candles_live : ERREUR %r" % (e,))
    print("prix du flux direct (subscribe_symbol), 8 premiers :")
    n = 0
    try:
        async def read():
            nonlocal n
            async for p in src.stream(SYM):
                print("   %s  %.5f" % (time.strftime("%H:%M:%S", time.gmtime()), p))
                n += 1
                if n >= 8:
                    break
        await asyncio.wait_for(read(), 25)
    except Exception as e:
        print("flux direct : ERREUR %r après %d prix" % (e, n))
    await src.stop()


asyncio.run(main())
