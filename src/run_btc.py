"""Bot BTC (paper trading), independiente del de ETH: mismo codigo y mismas reglas (run_bot + engine),
pero con config_btc.json y sus propios archivos data/btc_*."""
import csv
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

import run_bot  # noqa: E402

DATA = os.path.join(run_bot.ROOT, "data")
run_bot.CONFIG_PATH = os.path.join(run_bot.ROOT, "config_btc.json")
run_bot.STATE_PATH = os.path.join(DATA, "btc_state.json")
run_bot.TRADES_LOG_PATH = os.path.join(DATA, "btc_trades_log.csv")
run_bot.METRICS_PATH = os.path.join(DATA, "btc_metrics.json")


def main():
    if not os.path.exists(run_bot.TRADES_LOG_PATH):   # cabecera desde el principio: el workflow hace git add
        with open(run_bot.TRADES_LOG_PATH, "w", newline="") as f:
            csv.DictWriter(f, fieldnames=run_bot.HEADER).writeheader()
    run_bot.main()


if __name__ == "__main__":
    main()
