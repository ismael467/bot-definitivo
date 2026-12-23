"""Conexion a Hyperliquid TESTNET con guardas de seguridad.

- Solo testnet: cualquier senal de mainnet (URL, HL_NETWORK, etc.) para el programa.
- La clave privada nunca se imprime ni se escribe en logs: los errores pasan por redact().
- La clave debe ser de una API wallet (agente), NO la de la cuenta principal.
"""
import os
import re
import sys
import time

from eth_account import Account
from hyperliquid.exchange import Exchange
from hyperliquid.info import Info
from hyperliquid.utils import constants

TESTNET_URL = "https://api.hyperliquid-testnet.xyz"
COIN = "ETH"
LIVE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(LIVE_DIR, ".env")
_SECRETS = []


class OrderError(RuntimeError):
    pass


def redact(obj) -> str:
    s = str(obj)
    for k in _SECRETS:
        if k:
            s = s.replace(k, "***")
    return s


def abort(msg: str):
    print("PARADA DE SEGURIDAD: " + redact(msg), file=sys.stderr)
    sys.exit(2)


def check_network():
    if constants.TESTNET_API_URL.rstrip("/") != TESTNET_URL:
        abort(f"el SDK define TESTNET_API_URL={constants.TESTNET_API_URL}, no es la de testnet esperada")
    net = os.environ.get("HL_NETWORK", "testnet").strip().lower()
    if net != "testnet":
        abort(f"HL_NETWORK='{net}'. Este programa solo funciona en testnet; mainnet esta bloqueado.")
    for var in ("HL_BASE_URL", "HL_API_URL"):
        v = os.environ.get(var)
        if v and v.strip().rstrip("/") != TESTNET_URL:
            abort(f"{var} apunta a {v}; solo se admite {TESTNET_URL}")


def _load_env_file():
    """Lee live/.env si existe (sin dependencias). Las variables de entorno ya definidas mandan."""
    if not os.path.exists(ENV_PATH):
        return
    with open(ENV_PATH, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v


def mask(addr: str) -> str:
    return f"{addr[:6]}...{addr[-4:]}"


def utc_iso(ms) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def _first_status(resp, what):
    if not isinstance(resp, dict) or resp.get("status") != "ok":
        raise OrderError(f"{what}: respuesta {redact(resp)}")
    st = resp["response"]["data"]["statuses"][0]
    if isinstance(st, dict) and "error" in st:
        raise OrderError(f"{what}: {redact(st['error'])}")
    return st


class Testnet:
    def __init__(self):
        check_network()
        _load_env_file()
        check_network()  # por si el .env trae HL_NETWORK
        addr = os.environ.get("HL_ACCOUNT_ADDRESS", "").strip()
        key = os.environ.get("HL_API_PRIVATE_KEY", "").strip()
        _SECRETS.extend([key, key[2:] if key.startswith("0x") else ""])
        if not re.fullmatch(r"0x[0-9a-fA-F]{40}", addr):
            abort("HL_ACCOUNT_ADDRESS falta o no es una direccion 0x de 40 hex")
        if not re.fullmatch(r"(0x)?[0-9a-fA-F]{64}", key):
            abort("HL_API_PRIVATE_KEY falta o no tiene formato de clave privada (no se muestra)")
        wallet = Account.from_key(key)
        if wallet.address.lower() == addr.lower():
            abort("HL_API_PRIVATE_KEY es la clave de la CUENTA PRINCIPAL. Usa la de una API wallet del testnet.")
        self.address = addr
        self.agent_address = wallet.address
        self.info = Info(TESTNET_URL, skip_ws=True)
        self.ex = Exchange(wallet, TESTNET_URL, account_address=addr)
        self._guard()
        asset = self.info.coin_to_asset[COIN]
        self.sz_dec = self.info.asset_to_sz_decimals[asset]
        self.sz_eps = 10 ** -self.sz_dec / 2

    # ---------- seguridad ----------
    def _guard(self):
        check_network()
        for u in (self.ex.base_url, self.ex.info.base_url, self.info.base_url):
            if str(u).rstrip("/") != TESTNET_URL:
                abort(f"cliente apuntando a {u}; solo testnet")

    # ---------- redondeos ----------
    def round_px(self, px: float) -> float:
        return round(float(f"{px:.5g}"), 6 - self.sz_dec)

    def round_sz(self, sz: float) -> float:
        return round(sz, self.sz_dec)

    # ---------- lectura ----------
    def mid(self) -> float:
        return float(self.info.all_mids()[COIN])

    def balances(self) -> dict:
        """Saldo real. En modo Unified el USDC esta en el saldo spot y el accountValue perp sale 0,
        asi que se dan las dos cifras por separado (sumarlas contaria dos veces el margen en uso)."""
        try:
            mode = self.info.query_user_abstraction_state(self.address)
        except Exception:  # noqa: BLE001
            mode = "desconocido"
        perp = float(self.info.user_state(self.address)["marginSummary"]["accountValue"])
        usdc = next((b for b in self.info.spot_user_state(self.address)["balances"] if b["coin"] == "USDC"), None)
        return {"modo": mode, "perp_account_value": perp,
                "usdc_spot_total": float(usdc["total"]) if usdc else 0.0,
                "usdc_spot_en_uso": float(usdc["hold"]) if usdc else 0.0}

    def balance_text(self) -> str:
        b = self.balances()
        return (f"modo {b['modo']} | USDC {b['usdc_spot_total']:.2f} (en uso {b['usdc_spot_en_uso']:.2f}) "
                f"| perp accountValue {b['perp_account_value']:.2f}")

    def position(self):
        for ap in self.info.user_state(self.address)["assetPositions"]:
            p = ap["position"]
            if p["coin"] != COIN:
                continue
            szi = float(p["szi"])
            if abs(szi) < self.sz_eps:
                return None
            return {"side": "long" if szi > 0 else "short", "size": abs(szi),
                    "entry_px": float(p["entryPx"]), "leverage": p.get("leverage")}
        return None

    def eth_orders(self):
        return [o for o in self.info.frontend_open_orders(self.address) if o["coin"] == COIN]

    def stops(self):
        """Ordenes trigger reduce-only abiertas en ETH."""
        out = []
        for o in self.eth_orders():
            if o.get("isTrigger") and o.get("reduceOnly"):
                out.append({"oid": int(o["oid"]), "is_buy": o["side"] == "B",
                            "trigger_px": float(o["triggerPx"]), "sz": float(o["sz"]),
                            "order_type": o.get("orderType")})
        return out

    def covering_stops(self, pos):
        """Stops que de verdad cubren la posicion (lado contrario y tamano suficiente)."""
        if pos is None:
            return []
        need_buy = pos["side"] == "short"
        return [s for s in self.stops()
                if s["is_buy"] == need_buy and (s["sz"] >= pos["size"] - self.sz_eps or s["sz"] == 0)]

    def fills_since(self, start_ms: int):
        return [f for f in self.info.user_fills_by_time(self.address, int(start_ms)) if f["coin"] == COIN]

    def fills_for_oid(self, oid: int, start_ms: int, tries: int = 6):
        for _ in range(tries):
            fs = [f for f in self.fills_since(start_ms) if int(f["oid"]) == int(oid)]
            if fs:
                return fs
            time.sleep(1.5)
        return []

    def order_status(self, oid: int):
        r = self.info.query_order_by_oid(self.address, int(oid))
        try:
            return r["order"]["status"]
        except (KeyError, TypeError):
            return r.get("status") if isinstance(r, dict) else str(r)

    def fee_rates(self):
        r = self.info.user_fees(self.address)
        return {"user_taker": float(r["userCrossRate"]), "user_maker": float(r["userAddRate"]),
                "publicada_taker": float(r["feeSchedule"]["cross"]),
                "publicada_maker": float(r["feeSchedule"]["add"])}

    def candles_1h(self, start_ms: int, end_ms: int):
        return self.info.candles_snapshot(COIN, "1h", int(start_ms), int(end_ms))

    # ---------- escritura (todas pasan por _guard) ----------
    def set_leverage_1x_isolated(self):
        self._guard()
        r = self.ex.update_leverage(1, COIN, is_cross=False)
        if not isinstance(r, dict) or r.get("status") != "ok":
            raise OrderError(f"update_leverage: {redact(r)}")

    def market_open(self, side: str, notional_usdc: float, slippage: float):
        self._guard()
        px = self.mid()
        sz = self.round_sz(notional_usdc / px)
        if sz * px < 10:
            raise OrderError(f"nocional {sz * px:.2f} USDC < minimo 10 USDC")
        st = _first_status(self.ex.market_open(COIN, side == "long", sz, None, slippage), "market_open")
        if "filled" not in st:
            raise OrderError(f"market_open sin fill: {redact(st)}")
        f = st["filled"]
        return {"oid": int(f["oid"]), "avg_px": float(f["avgPx"]), "size": float(f["totalSz"]),
                "t_ms": int(time.time() * 1000), "mid_antes": px}

    def market_close(self, slippage: float):
        self._guard()
        r = self.ex.market_close(COIN, slippage=slippage)
        if r is None:
            return None  # no habia posicion
        st = _first_status(r, "market_close")
        if "filled" not in st:
            raise OrderError(f"market_close sin fill: {redact(st)}")
        f = st["filled"]
        return {"oid": int(f["oid"]), "avg_px": float(f["avgPx"]), "size": float(f["totalSz"]),
                "t_ms": int(time.time() * 1000)}

    def place_stop(self, pos_side: str, size: float, trigger_px: float, slippage: float = 0.10) -> dict:
        """Stop-loss trigger de mercado, reduce-only. Devuelve {'oid', 'trigger_px'}."""
        self._guard()
        is_buy = pos_side == "short"
        trig = self.round_px(trigger_px)
        limit = self.round_px(trig * (1 + slippage) if is_buy else trig * (1 - slippage))
        ot = {"trigger": {"triggerPx": trig, "isMarket": True, "tpsl": "sl"}}
        st = _first_status(self.ex.order(COIN, is_buy, self.round_sz(size), limit, ot, reduce_only=True),
                           "stop")
        oid = None
        if isinstance(st, dict):
            for v in st.values():
                if isinstance(v, dict) and "oid" in v:
                    oid = int(v["oid"])
        if oid is None:
            raise OrderError(f"stop sin oid en la respuesta: {redact(st)}")
        return {"oid": oid, "trigger_px": trig}

    def cancel(self, oid: int) -> bool:
        self._guard()
        r = self.ex.cancel(COIN, int(oid))
        try:
            return r["status"] == "ok" and r["response"]["data"]["statuses"][0] == "success"
        except (KeyError, TypeError, IndexError):
            return False
