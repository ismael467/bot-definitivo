"""Prueba de humo en TESTNET (se lanza a mano). Necesita ETH plano y sin ordenes abiertas.

Parte 1: corto de 20 USDC -> stop al 4% -> se mueve 3 veces (nuevo antes de cancelar el viejo)
         -> cierre a mercado desde el script.
Parte 2: corto de 20 USDC -> stop muy cerca (0,05%) -> espera a que salte solo (hasta --espera-min);
         si no salta, se pone un stop ya cruzado para forzarlo.
Resumen: fills, comisiones vs tarifa publicada, tiempo sin stop, oid de los fills del stop.
La salida se guarda tambien en live/smoke_resultado_<fecha>.txt (ignorado por git).

Uso: python live/smoke_test.py [--espera-min 15]
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone

LIVE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, LIVE)
from hl_testnet import TESTNET_URL, Testnet, mask, redact, utc_iso  # noqa: E402

OUT = None


def say(*a):
    s = redact(" ".join(str(x) for x in a))
    print(s, flush=True)
    if OUT:
        OUT.write(s + "\n")
        OUT.flush()


def covered(tn, n_expected=1):
    pos = tn.position()
    return pos, tn.covering_stops(pos)


def move_stop(tn, side, size, old, new_px, gaps, label):
    """Pone el stop nuevo, comprueba solape, cancela el viejo. Devuelve el nuevo."""
    t0 = time.time()
    new = tn.place_stop(side, size, new_px)
    t_new = time.time()
    _, cov = covered(tn)
    ok = tn.cancel(old["oid"])
    _, cov_after = covered(tn)
    gaps.append((label, 0.0, f"stops activos durante el cambio={len(cov)}, tras cancelar={len(cov_after)}, "
                             f"colocar nuevo {t_new - t0:.2f}s, viejo cancelado={ok}"))
    say(f"  {label}: {old['trigger_px']} -> {new['trigger_px']} (oid {new['oid']}); "
        f"solape={len(cov)} stops; viejo cancelado={ok}")
    return new


def open_short_with_stop(tn, notional, slippage, stop_mult, gaps, label):
    tn.set_leverage_1x_isolated()
    f = tn.market_open("short", notional, slippage)
    t_fill = time.time()
    s = tn.place_stop("short", f["size"], f["avg_px"] * stop_mult)
    gap = time.time() - t_fill
    gaps.append((label, gap, "fill de entrada -> stop aceptado"))
    pos = tn.position()
    say(f"  ENTRADA corto {f['size']} ETH @ {f['avg_px']} (oid {f['oid']}), mid antes {f['mid_antes']}")
    say(f"  STOP {s['trigger_px']} (oid {s['oid']}) colocado {gap:.2f}s despues del fill")
    say(f"  Posicion exchange: {pos}")
    return f, s


def summary(tn, t_start, gaps, stop_oids_p2, closed_by_stop):
    time.sleep(3)
    fills = sorted(tn.fills_since(t_start - 5000), key=lambda f: int(f["time"]))
    rates = tn.fee_rates()
    say("\n================ RESUMEN ================")
    say(f"Tarifa publicada (base) taker {rates['publicada_taker'] * 100:.4f}% / maker {rates['publicada_maker'] * 100:.4f}%;"
        f" tu tarifa taker {rates['user_taker'] * 100:.4f}% / maker {rates['user_maker'] * 100:.4f}%")
    say(f"{'hora UTC':19} {'dir':12} {'px':>10} {'sz':>8} {'nocional':>9} {'fee':>9} {'tasa%':>7} {'taker':>5} oid")
    tot_fee = tot_ntl = 0.0
    for f in fills:
        px, sz, fee = float(f["px"]), float(f["sz"]), float(f["fee"])
        ntl = px * sz
        tot_fee += fee
        tot_ntl += ntl
        ts = datetime.fromtimestamp(int(f["time"]) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        say(f"{ts:19} {f['dir']:12} {px:>10.2f} {sz:>8.4f} {ntl:>9.2f} {fee:>9.5f} {fee / ntl * 100:>7.4f} "
            f"{str(f.get('crossed')):>5} {f['oid']}{' (stop)' if int(f['oid']) in stop_oids_p2 else ''}")
    if tot_ntl:
        eff = tot_fee / tot_ntl
        say(f"Total: {len(fills)} fills, nocional {tot_ntl:.2f} USDC, comisiones {tot_fee:.5f} USDC, "
            f"tasa efectiva {eff * 100:.4f}% vs taker publicada {rates['publicada_taker'] * 100:.4f}% "
            f"(tu tarifa {rates['user_taker'] * 100:.4f}%)")
    say("\nTiempo sin stop:")
    for label, g, note in gaps:
        say(f"  {label:28} {g:6.2f} s  {note}")
    say(f"\nParte 2 cerrada por el stop: {closed_by_stop}")
    linked = [f for f in fills if int(f["oid"]) in stop_oids_p2]
    say(f"Fills con el mismo oid que el stop: {len(linked)} "
        f"({'el bot puede ligar el cierre al stop por oid' if linked else 'NO: el bot tendra que usar el estado de la orden'})")
    for oid in stop_oids_p2:
        say(f"  estado orden stop {oid}: {tn.order_status(oid)}")
    pos = tn.position()
    say(f"\nEstado final: posicion={pos}, ordenes ETH abiertas={len(tn.eth_orders())}")
    say(f"Saldo final: {tn.balance_text()}")


def main():
    global OUT
    ap = argparse.ArgumentParser()
    ap.add_argument("--espera-min", type=float, default=15.0)
    args = ap.parse_args()
    with open(os.path.join(LIVE, "config_testnet.json")) as f:
        tcfg = json.load(f)
    notional, slip = tcfg["smoke_notional_usdc"], tcfg["slippage"]

    tn = Testnet()
    OUT = open(os.path.join(LIVE, f"smoke_resultado_{datetime.now(timezone.utc):%Y%m%d_%H%M%S}.txt"), "w",
               encoding="utf-8")
    say(f"SMOKE TEST — red {TESTNET_URL}")
    say(f"Cuenta {mask(tn.address)} | API wallet {mask(tn.agent_address)} ")
    say(f"Saldo: {tn.balance_text()}")
    say(f"Mid ETH testnet {tn.mid()} | nocional {notional} USDC | 1x isolated")
    if tn.position() is not None or tn.eth_orders():
        say("ABORTADO: hay posicion u ordenes abiertas en ETH. Dejalo plano y sin ordenes y repite.")
        return 1
    if input("Escribe SI para abrir operaciones en TESTNET: ").strip() != "SI":
        say("Cancelado por el usuario.")
        return 1

    t_start = int(time.time() * 1000)
    gaps, stop_oids_p2, closed_by_stop = [], set(), False
    try:
        # ---------------- PARTE 1
        say("\n--- PARTE 1: abrir, stop, mover 3 veces, cerrar a mercado")
        f, s = open_short_with_stop(tn, notional, slip, 1.04, gaps, "P1 stop inicial")
        for i, mult in enumerate([1.035, 1.03, 1.025], 1):
            time.sleep(2)
            s = move_stop(tn, "short", f["size"], s, f["avg_px"] * mult, gaps, f"P1 movimiento {i}")
        time.sleep(2)
        c = tn.market_close(slip)
        say(f"  CIERRE a mercado {c['size'] if c else '-'} @ {c['avg_px'] if c else '-'} (oid {c['oid'] if c else '-'})")
        time.sleep(2)
        left = tn.stops()
        say(f"  Posicion tras cierre: {tn.position()} | stops que quedan: {[x['oid'] for x in left]}")
        for x in left:
            say(f"  cancelado stop sobrante {x['oid']}: {tn.cancel(x['oid'])}")

        # ---------------- PARTE 2
        say(f"\n--- PARTE 2: stop a 0,05% y esperar hasta {args.espera_min} min a que salte solo")
        f2, s2 = open_short_with_stop(tn, notional, slip, 1.0005, gaps, "P2 stop inicial")
        stop_oids_p2.add(s2["oid"])
        deadline = time.time() + args.espera_min * 60
        while time.time() < deadline and tn.position() is not None:
            time.sleep(10)
        if tn.position() is None:
            closed_by_stop = True
            say("  El stop salto solo.")
        else:
            px = tn.mid() * 0.999
            say(f"  No salto en {args.espera_min} min; se pone un stop ya cruzado a {px:.2f} para forzarlo")
            s3 = move_stop(tn, "short", f2["size"], s2, px, gaps, "P2 stop forzado")
            stop_oids_p2.add(s3["oid"])
            end = time.time() + 60
            while time.time() < end and tn.position() is not None:
                time.sleep(3)
            closed_by_stop = tn.position() is None
            if not closed_by_stop:
                c = tn.market_close(slip)
                say(f"  El stop forzado tampoco salto; cerrado a mercado (oid {c['oid'] if c else '-'})")
        for x in tn.stops():
            say(f"  cancelado stop sobrante {x['oid']}: {tn.cancel(x['oid'])}")
    except Exception as e:  # noqa: BLE001
        say(f"\nERROR: {type(e).__name__}: {e}")
        say("Cerrando lo que quede por seguridad...")
        try:
            if tn.position() is not None:
                c = tn.market_close(slip)
                say(f"  cerrado a mercado: {c}")
            for x in tn.eth_orders():
                say(f"  cancelada orden {x['oid']}: {tn.cancel(int(x['oid']))}")
        except Exception as e2:  # noqa: BLE001
            say(f"  FALLO AL LIMPIAR: {e2}. REVISA LA CUENTA EN app.hyperliquid-testnet.xyz")
    summary(tn, t_start, gaps, stop_oids_p2, closed_by_stop)
    say(f"\nGuardado en {OUT.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
