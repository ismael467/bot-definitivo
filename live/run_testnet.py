"""Bot ETH en TESTNET de Hyperliquid (misma estrategia que el paper, ejecucion real en testnet).

Orden de cada ejecucion:
 1. Conciliacion: posicion real del exchange vs live/state_testnet.json.
    - Si el estado dice "abierta" y el exchange esta plano, se acepta como STOP_EJECUTADO solo si
      los fills de cierre suman el tamano Y estan ligados a nuestro stop (oid o estado de la orden).
    - Cualquier otra diferencia: si hay posicion sin stop se protege (stop 4% o cierre), se registra
      ERROR_DESCUADRE y el programa para con codigo 1.
 2. Posicion abierta: si no tiene stop -> SIN_STOP y se repone; trailing con velas 1h del testnet.
 3. Senal (datos de MAINNET via src/run_bot.build_signal_dataframe): se ejecuta la ultima senal
    sin procesar si tiene <= max_signal_age_h horas y nada posterior la invalida.
 4. Fila CHECK con el estado final.
"""
import csv
import json
import os
import sys
import time
import traceback
from datetime import datetime, timezone

LIVE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(LIVE)
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, LIVE)

from hl_testnet import COIN, OrderError, Testnet, redact, utc_iso  # noqa: E402
from compare_paper import paper_decision  # noqa: E402

STATE_PATH = os.path.join(LIVE, "state_testnet.json")
LOG_PATH = os.path.join(LIVE, "log_testnet.csv")
FIELDS = ["hora_utc", "accion", "vela_utc", "vela_ms", "retraso_h", "lado", "precio_senal_mainnet",
          "precio_ejec_testnet", "tamano_eth", "comision_usdc", "stop", "oid", "segundos_sin_stop",
          "decision_paper", "nota"]
H = 3_600_000


def now_ms() -> int:
    return int(time.time() * 1000)


def log(accion, **kw):
    row = {k: "" for k in FIELDS}
    row["hora_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    row["accion"] = accion
    for k, v in kw.items():
        if k not in row:
            raise KeyError(k)
        row[k] = redact(round(v, 6) if isinstance(v, float) else v)
    new = not os.path.exists(LOG_PATH)
    with open(LOG_PATH, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            w.writeheader()
        w.writerow(row)
    print(" | ".join(f"{k}={row[k]}" for k in FIELDS if row[k] != ""))


def load_state():
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH) as f:
            return json.load(f)
    return {"position": None, "last_processed_candle_ms": None, "entries_by_day": {},
            "sin_stop": {"eventos": 0, "segundos_total": 0.0, "entradas": 0, "segundos_entrada_total": 0.0}}


def save_state(st):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=2)
    os.replace(tmp, STATE_PATH)


def stop_price(side, ref, pct):
    return ref * (1 + pct) if side == "short" else ref * (1 - pct)


def better(side, new, cur):
    return new < cur if side == "short" else new > cur


def fee_of(fills):
    return sum(float(f.get("fee", 0)) for f in fills)


def vwap(fills):
    sz = sum(float(f["sz"]) for f in fills)
    return sum(float(f["px"]) * float(f["sz"]) for f in fills) / sz if sz else 0.0


def note_no_stop(st, seconds, anomalo=True):
    """anomalo=False: el hueco normal entre el fill de entrada y el stop inicial."""
    ss = st.setdefault("sin_stop", {})
    for k in ("eventos", "segundos_total", "entradas", "segundos_entrada_total"):
        ss.setdefault(k, 0)
    if anomalo:
        ss["eventos"] += 1
        ss["segundos_total"] = round(ss["segundos_total"] + seconds, 3)
    else:
        ss["entradas"] += 1
        ss["segundos_entrada_total"] = round(ss["segundos_entrada_total"] + seconds, 3)


# ---------------------------------------------------------------- 1. conciliacion
def protect_or_close(tn, tcfg, accion_prefix):
    """Si hay posicion en ETH sin stop, pone stop al 4% de la entrada real o cierra. Devuelve texto."""
    pos = tn.position()
    if pos is None:
        return "sin posicion en el exchange"
    if tn.covering_stops(pos):
        return "posicion con stop en el exchange"
    t0 = time.time()
    try:
        s = tn.place_stop(pos["side"], pos["size"], stop_price(pos["side"], pos["entry_px"], tcfg["stop_pct"]))
        log(f"{accion_prefix}_STOP", lado=pos["side"], precio_ejec_testnet=pos["entry_px"], tamano_eth=pos["size"],
            stop=s["trigger_px"], oid=s["oid"], segundos_sin_stop=round(time.time() - t0, 2),
            nota="posicion sin stop encontrada; stop al 4% de la entrada real")
        return "posicion sin stop -> stop colocado"
    except Exception as e:  # noqa: BLE001
        c = tn.market_close(tcfg["slippage"])
        log(f"{accion_prefix}_CIERRE", lado=pos["side"], tamano_eth=pos["size"],
            precio_ejec_testnet=c["avg_px"] if c else "", oid=c["oid"] if c else "",
            nota=f"no se pudo poner stop ({e}); cerrada a mercado")
        return "posicion sin stop -> cerrada a mercado"


def reconcile(tn, st, tcfg):
    """Devuelve None si todo cuadra (o se explica por el stop); si no, el motivo del descuadre."""
    sp = st["position"]
    pos = tn.position()
    if sp is None and pos is None:
        return None
    if sp and pos and pos["side"] == sp["side"] and abs(pos["size"] - sp["size"]) <= tn.sz_eps:
        return None
    if sp and pos is None:
        since = sp.get("entry_fill_ms") or sp["entry_ms"]  # hora del fill de entrada segun el exchange
        want = f"Close {sp['side'].title()}"
        closes = [f for f in tn.fills_since(since) if f.get("dir") == want and int(f["time"]) >= since]
        closed_sz = sum(float(f["sz"]) for f in closes)
        stop_oids = {int(o) for o in [sp.get("stop_oid")] + sp.get("old_stop_oids", []) if o}
        linked = [f for f in closes if int(f["oid"]) in stop_oids]
        status = tn.order_status(sp["stop_oid"]) if sp.get("stop_oid") else None
        if abs(closed_sz - sp["size"]) <= tn.sz_eps and (linked or status in ("triggered", "filled")):
            last_fill_ms = max(int(f["time"]) for f in closes)
            pnl = sum(float(f.get("closedPnl", 0)) for f in closes)
            log("STOP_EJECUTADO", vela_utc=utc_iso(last_fill_ms), lado=sp["side"], precio_ejec_testnet=vwap(closes),
                tamano_eth=closed_sz, comision_usdc=fee_of(closes), stop=sp.get("stop_px"),
                oid=",".join(sorted({str(f["oid"]) for f in closes})),
                nota=f"fills de cierre confirmados; estado orden stop={status}; closedPnl={pnl:.4f}; "
                     f"entrada={sp['entry_px']}")
            st["position"] = None
            save_state(st)
            return None
        return (f"estado={sp['side']} {sp['size']} pero exchange plano; fills de cierre={closed_sz} "
                f"(ligados al stop: {len(linked)}), estado orden stop={status}")
    if sp is None:
        return f"estado plano pero exchange tiene {pos['side']} {pos['size']} @ {pos['entry_px']}"
    return f"estado={sp['side']} {sp['size']} vs exchange={pos['side']} {pos['size']}"


# ---------------------------------------------------------------- 2. posicion abierta
def ensure_stop(tn, st, tcfg):
    sp = st["position"]
    pos = tn.position()
    if pos is None or tn.covering_stops(pos):
        return  # plano (p.ej. el stop acaba de saltar: lo concilia la siguiente ejecucion) o ya cubierto
    t0 = time.time()
    ref = sp.get("stop_px") or stop_price(sp["side"], sp["entry_px"], tcfg["stop_pct"])
    try:
        s = tn.place_stop(sp["side"], pos["size"], ref)
        gap = time.time() - t0
        note_no_stop(st, gap)
        sp["old_stop_oids"] = (sp.get("old_stop_oids", []) + [sp.get("stop_oid")])[-10:]
        sp["stop_oid"], sp["stop_px"] = s["oid"], s["trigger_px"]
        save_state(st)
        log("SIN_STOP", lado=sp["side"], tamano_eth=pos["size"], stop=s["trigger_px"], oid=s["oid"],
            segundos_sin_stop=round(gap, 2),
            nota="posicion encontrada sin stop al arrancar (duracion real desconocida, desde la ultima ejecucion); repuesto")
    except Exception as e:  # noqa: BLE001
        close_now(tn, st, tcfg, f"SIN_STOP y no se pudo reponer: {e}")


def close_now(tn, st, tcfg, motivo):
    sp = st["position"]
    t0 = now_ms()
    c = tn.market_close(tcfg["slippage"])
    fills = tn.fills_for_oid(c["oid"], t0 - 5000) if c else []
    log("CIERRE_EMERGENCIA", lado=sp["side"] if sp else "", precio_ejec_testnet=c["avg_px"] if c else "",
        tamano_eth=c["size"] if c else "", comision_usdc=fee_of(fills), oid=c["oid"] if c else "", nota=motivo)
    for s in tn.stops():
        tn.cancel(s["oid"])
    st["position"] = None
    save_state(st)


def trail(tn, st, tcfg):
    sp = st["position"]
    side, pct = sp["side"], tcfg["stop_pct"]
    end = now_ms()
    candles = tn.candles_1h(sp["entry_ms"], end)
    extreme = sp.get("extreme", sp["entry_px"])
    for c in candles:  # solo velas que empiezan despues de la entrada y ya cerradas (como el paper)
        if int(c["t"]) > sp["entry_ms"] and int(c["T"]) < end:
            extreme = min(extreme, float(c["l"])) if side == "short" else max(extreme, float(c["h"]))
    sp["extreme"] = extreme
    new_px = tn.round_px(stop_price(side, extreme, pct))
    if not better(side, new_px, sp["stop_px"]):
        save_state(st)
        return
    old_oid, old_px = sp["stop_oid"], sp["stop_px"]
    pos = tn.position()
    if pos is None:
        save_state(st)
        return
    try:
        s = tn.place_stop(side, pos["size"], new_px)  # primero el nuevo...
    except Exception as e:  # noqa: BLE001
        close_now(tn, st, tcfg, f"no se pudo colocar el stop movido a {new_px}: {e}")
        return
    sp["old_stop_oids"] = (sp.get("old_stop_oids", []) + [old_oid])[-10:]
    sp["stop_oid"], sp["stop_px"] = s["oid"], s["trigger_px"]
    save_state(st)
    cancelled = tn.cancel(old_oid)  # ...luego se cancela el viejo
    log("STOP_MOVIDO", lado=side, tamano_eth=pos["size"], stop=s["trigger_px"], oid=s["oid"], segundos_sin_stop=0,
        nota=f"extremo testnet={extreme}; stop anterior {old_px} (oid {old_oid}) "
             f"{'cancelado' if cancelled else 'NO cancelado (ya no existia o fallo)'}")


# ---------------------------------------------------------------- 3. senal
def find_signals(df, cfg, start_after):
    out = []
    for row in df.itertuples(index=False):
        t = int(row.t)
        if start_after is not None and t <= start_after:
            continue
        if not (row.RSI == row.RSI and row.PREV_RSI == row.PREV_RSI and row.SMA200_4H == row.SMA200_4H):
            continue
        if row.PREV_RSI <= cfg["oversold"] < row.RSI and row.CLOSE > row.SMA200_4H:
            out.append((t, "long", float(row.CLOSE)))
        elif row.PREV_RSI >= cfg["overbought"] > row.RSI and row.CLOSE < row.SMA200_4H:
            out.append((t, "short", float(row.CLOSE)))
    return out


def invalidated(df, t, side, price, pct):
    after = df[df["t"] > t]
    if after.empty:
        return None
    if side == "short" and after["HIGH"].max() >= price * (1 + pct):
        return f"invalidada: el precio mainnet toco el stop ({after['HIGH'].max()})"
    if side == "long" and after["LOW"].min() <= price * (1 - pct):
        return f"invalidada: el precio mainnet toco el stop ({after['LOW'].min()})"
    return None


def process_signals(tn, st, cfg, tcfg):
    from run_bot import build_signal_dataframe
    df = build_signal_dataframe(COIN, cfg)
    now = now_ms()
    last_closed = int(df["t"].iloc[-1])
    lp = st["last_processed_candle_ms"]
    max_age = tcfg["max_signal_age_h"]
    if lp is None:  # primera ejecucion: solo se miran las velas dentro de la ventana de antiguedad
        lp = now - int((max_age + 1) * H)
    signals = find_signals(df, cfg, lp)
    st["last_processed_candle_ms"] = last_closed
    save_state(st)
    if not signals:
        return last_closed
    *older, (t, side, price) = signals
    for (to, so, po) in older:
        log("SEÑAL_SALTADA", vela_utc=utc_iso(to), vela_ms=to, retraso_h=round((now - to) / H, 2), lado=so,
            precio_senal_mainnet=po, decision_paper=paper_decision(to), nota="superada por una senal posterior")
    delay = round((now - t) / H, 2)
    base = dict(vela_utc=utc_iso(t), vela_ms=t, retraso_h=delay, lado=side, precio_senal_mainnet=price,
                decision_paper=paper_decision(t))
    if st["position"] is not None:
        log("SEÑAL_IGNORADA", **base, nota="ya hay posicion abierta (igual que el paper)")
        return last_closed
    if delay > max_age:
        log("SEÑAL_SALTADA", **base, nota=f"retraso {delay} h > {max_age} h")
        return last_closed
    inv = invalidated(df, t, side, price, cfg["trail_pct"])
    if inv:
        log("SEÑAL_SALTADA", **base, nota=inv)
        return last_closed
    day = utc_iso(t)[:10]
    if st["entries_by_day"].get(day, 0) >= cfg["max_trades_per_day"]:
        log("SEÑAL_SALTADA", **base, nota=f"maximo {cfg['max_trades_per_day']} entradas/dia UTC")
        return last_closed
    enter(tn, st, tcfg, side, t, base)
    return last_closed


def enter(tn, st, tcfg, side, t, base):
    stale = tn.eth_orders()
    for o in stale:
        tn.cancel(int(o["oid"]))
    if stale:
        log("LIMPIEZA", nota=f"canceladas {len(stale)} ordenes viejas de ETH antes de entrar")
    tn.set_leverage_1x_isolated()
    t0 = now_ms()
    f = tn.market_open(side, tcfg["notional_usdc"], tcfg["slippage"])
    t_fill = time.time()
    pos = tn.position()
    size = pos["size"] if pos else f["size"]
    st["position"] = {"side": side, "size": size, "entry_px": f["avg_px"], "entry_ms": f["t_ms"],
                      "extreme": f["avg_px"], "stop_px": None, "stop_oid": None, "old_stop_oids": [],
                      "signal_candle_ms": t, "entry_oid": f["oid"]}
    day = utc_iso(t)[:10]
    st["entries_by_day"][day] = st["entries_by_day"].get(day, 0) + 1
    save_state(st)
    try:
        s = tn.place_stop(side, size, stop_price(side, f["avg_px"], tcfg["stop_pct"]))
    except Exception as e:  # noqa: BLE001
        gap = time.time() - t_fill
        note_no_stop(st, gap)
        log("ENTRADA", **base, precio_ejec_testnet=f["avg_px"], tamano_eth=size, oid=f["oid"],
            comision_usdc=fee_of(tn.fills_for_oid(f["oid"], t0 - 5000)))
        close_now(tn, st, tcfg, f"stop inicial rechazado: {e}")
        return
    gap = time.time() - t_fill
    note_no_stop(st, gap, anomalo=False)
    st["position"]["stop_px"], st["position"]["stop_oid"] = s["trigger_px"], s["oid"]
    save_state(st)
    entry_fills = tn.fills_for_oid(f["oid"], t0 - 5000)
    fee = fee_of(entry_fills)
    if entry_fills:
        st["position"]["entry_fill_ms"] = min(int(x["time"]) for x in entry_fills)
        save_state(st)
    log("ENTRADA", **base, precio_ejec_testnet=f["avg_px"], tamano_eth=size, comision_usdc=fee,
        stop=s["trigger_px"], oid=f["oid"], segundos_sin_stop=round(gap, 2),
        nota=f"stop oid {s['oid']}; mid testnet antes={f['mid_antes']}")


# ---------------------------------------------------------------- main
def main():
    with open(os.path.join(ROOT, "config.json")) as f:
        cfg = json.load(f)  # parametros de la estrategia: los mismos del paper
    with open(os.path.join(LIVE, "config_testnet.json")) as f:
        tcfg = json.load(f)
    if cfg["symbol"] != COIN:
        raise SystemExit(f"config.json symbol={cfg['symbol']}; este bot solo opera {COIN}")
    print(f"[{datetime.now(timezone.utc).isoformat()}] Bot ETH TESTNET")
    tn = Testnet()
    st = load_state()

    reason = reconcile(tn, st, tcfg)
    if reason:
        protect = protect_or_close(tn, tcfg, "EMERGENCIA")
        log("ERROR_DESCUADRE", nota=f"{reason} | {protect} | no se opera")
        return 1

    if st["position"] is not None:
        ensure_stop(tn, st, tcfg)
    if st["position"] is not None:
        trail(tn, st, tcfg)

    last_closed = process_signals(tn, st, cfg, tcfg)

    pos = tn.position()
    has_stop = bool(tn.covering_stops(pos)) if pos else None
    sp = st["position"]
    try:
        saldo = tn.balance_text()
    except Exception as e:  # noqa: BLE001
        saldo = f"saldo no disponible ({type(e).__name__})"
    log("CHECK", vela_utc=utc_iso(last_closed), vela_ms=last_closed, decision_paper=paper_decision(last_closed),
        lado=pos["side"] if pos else "plano", tamano_eth=pos["size"] if pos else "",
        precio_ejec_testnet=pos["entry_px"] if pos else "", stop=sp["stop_px"] if sp else "",
        oid=sp["stop_oid"] if sp else "",
        nota=(f"con_stop={'SI' if has_stop else 'NO'}; " if pos else "") + saldo + "; "
        + "sin_stop acumulado: {eventos} anomalos ({segundos_total} s); hueco entrada->stop {segundos_entrada_total} s "
          "en {entradas} entradas".format(**{"eventos": 0, "segundos_total": 0, "entradas": 0,
                                             "segundos_entrada_total": 0, **st.get("sin_stop", {})}))
    if pos and not has_stop:
        ensure_stop(tn, st, tcfg)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001
        msg = redact(f"{type(e).__name__}: {e}")
        print(redact(traceback.format_exc()), file=sys.stderr)
        try:
            log("ERROR", nota=msg)
        except Exception:  # noqa: BLE001
            pass
        sys.exit(1)
