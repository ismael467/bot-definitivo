"""Rellena la columna decision_paper de live/log_testnet.csv donde ponga "pendiente".

Compara cada vela del log con data/trades_log.csv (operaciones cerradas del bot de paper)
y data/state.json (posicion abierta y ultima vela procesada). Solo lee data/; no lo modifica.
Uso: python live/compare_paper.py
"""
import csv
import json
import os
from datetime import datetime, timezone

LIVE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(LIVE)
PAPER_STATE = os.path.join(ROOT, "data", "state.json")
PAPER_TRADES = os.path.join(ROOT, "data", "trades_log.csv")
LOG_PATH = os.path.join(LIVE, "log_testnet.csv")


def _iso(ms) -> str:
    return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def decide(t_ms, trades, position, last_processed) -> str:
    """Que hizo el bot de paper en la vela que cierra en t_ms."""
    if last_processed is None or int(last_processed) < int(t_ms):
        return "pendiente"
    iso = _iso(t_ms)
    out = []
    for tr in trades:
        if tr["exit_time"] == iso:
            out.append(f"CIERRE {tr['side']}")
    for tr in trades:
        if tr["entry_time"] == iso:
            out.append(f"ENTRADA {tr['side']}")
    if position and int(position["entry_ms"]) == int(t_ms):
        out.append(f"ENTRADA {position['side']}")
    if out:
        return " + ".join(out)
    for tr in trades:
        if tr["entry_time"] < iso < tr["exit_time"]:
            return f"MANTIENE {tr['side']}"
    if position and int(position["entry_ms"]) < int(t_ms):
        return f"MANTIENE {position['side']}"
    return "PLANO"


def load_paper():
    with open(PAPER_STATE) as f:
        st = json.load(f)
    trades = []
    if os.path.exists(PAPER_TRADES):
        with open(PAPER_TRADES, newline="", encoding="utf-8") as f:
            trades = list(csv.DictReader(f))
    return trades, st.get("position"), st.get("last_processed_candle_ms")


def paper_decision(t_ms) -> str:
    try:
        return decide(t_ms, *load_paper())
    except Exception as e:  # noqa: BLE001
        return f"desconocido ({type(e).__name__})"


def main():
    if not os.path.exists(LOG_PATH):
        print("No hay log_testnet.csv todavia.")
        return
    with open(LOG_PATH, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fields = reader.fieldnames
        rows = list(reader)
    trades, pos, lp = load_paper()
    changed = 0
    for r in rows:
        if r.get("decision_paper") == "pendiente" and r.get("vela_ms"):
            d = decide(int(r["vela_ms"]), trades, pos, lp)
            if d != "pendiente":
                r["decision_paper"] = d
                changed += 1
    if changed:
        tmp = LOG_PATH + ".tmp"
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(rows)
        os.replace(tmp, LOG_PATH)
    left = sum(1 for r in rows if r.get("decision_paper") == "pendiente")
    print(f"Filas rellenadas: {changed}. Siguen pendientes: {left}.")


if __name__ == "__main__":
    main()
