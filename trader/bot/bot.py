#!/usr/bin/env python3
"""Bot de trading SIMULADO (Alpaca paper) del experimento.

Se ejecuta una vez por "tick" (el Programador de tareas de Windows lo lanza cada
5 minutos en días laborables) y decide qué toca según la hora de Nueva York:

  premercado (09:00-09:30)   escanea el mercado -> trader/watchlist.json, anota SPY
  sesión     (09:45-15:30)   busca señales; si una pasa todos los filtros, compra
  cierre     (15:50-16:00)   cancela las órdenes pendientes y cierra todo
  después    (>= 16:05)      registra el resultado del día en trader/experimento.md

Usa los scripts de las skills trader-* (escáner, entrada, salida, time machine,
tamaño y riesgo) sin pasar por Claude. Solo puede operar en la cuenta PAPER: la
dirección de la cuenta real no está en este programa.

Protecciones:
  - trader/STOP existe          -> no hace nada
  - la cuenta no es paper (PA)  -> se detiene y crea trader/STOP
  - posición que no abrió él    -> no opera, crea trader/STOP y lo anota
  - trader-risk dice BLOCK      -> no opera
  - una sola posición a la vez, un solo intento por valor y día

Uso:
  python bot.py                         # un tick real
  python bot.py --dry-run               # todo menos enviar/cancelar órdenes
  python bot.py --dry-run --now "2026-12-04 10:26"   # repetir un momento pasado
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

# --- rutas -----------------------------------------------------------------
ROOT = Path(os.environ.get("TRADER_ROOT") or Path(__file__).resolve().parents[2])
TRADER = ROOT / "trader"
SKILLS = Path(os.environ.get("TRADER_SKILLS") or Path.home() / ".claude" / "skills")
STATE = TRADER / "state" / "bot.json"
LOG = TRADER / "bot" / "bot.log"
DIARY = TRADER / "experimento.md"
STOP = TRADER / "STOP"
LOCK = TRADER / "bot" / ".lock"

# --- Alpaca: SOLO paper. La URL de la cuenta real no existe en este archivo. --
TRADING_URL = "https://paper-api.alpaca.markets"
DATA_URL = "https://data.alpaca.markets"

# --- parámetros del bot ------------------------------------------------------
MAX_TRIGGER_AGE_MIN = 10      # solo señales de los últimos 10 minutos
MAX_CHASE_R = 0.25            # no comprar si el precio ya subió > 0,25 R sobre la entrada
MIN_AVG_R = 0.0               # la time machine debe dar R medio > 0
FLATTEN_MIN_BEFORE_CLOSE = 10 # cerrar todo 10 min antes del cierre


# =============================================================================
# utilidades
# =============================================================================
def log(msg: str) -> None:
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


DRY_RUN = False


def diary(ny_now: dt.datetime, msg: str) -> None:
    if DRY_RUN:  # en simulacro no se toca el diario
        log(f"[diario] {msg}")
        return
    with DIARY.open("a", encoding="utf-8") as f:
        f.write(f"- {ny_now:%Y-%m-%d %H:%M} NY — {msg}\n")


def load_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_json(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def halt(ny_now: dt.datetime, reason: str) -> None:
    """Crea trader/STOP: el bot no vuelve a hacer nada hasta que lo borres."""
    STOP.write_text(f"{ny_now:%Y-%m-%d %H:%M} NY: {reason}\nBorra este archivo para reactivar el bot.\n",
                    encoding="utf-8")
    log(f"DETENIDO: {reason}")
    diary(ny_now, f"BOT DETENIDO: {reason} (borra trader/STOP para reactivarlo)")


def run_skill(args: list[str], timeout: int = 240) -> subprocess.CompletedProcess:
    cmd = [sys.executable] + args
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=timeout,
                          encoding="utf-8", errors="replace")


def skill_json(args: list[str], timeout: int = 240):
    r = run_skill(args + ["--json"], timeout)
    try:
        return json.loads(r.stdout)
    except ValueError:
        raise RuntimeError(f"{Path(args[0]).name} falló: {(r.stderr or r.stdout).strip()[-400:]}")


def S(skill: str, script: str) -> str:
    return str(SKILLS / skill / script)


# =============================================================================
# Alpaca (paper)
# =============================================================================
class Alpaca:
    def __init__(self, dry_run: bool):
        self.dry_run = dry_run
        key = os.environ.get("ALPACA_API_KEY")
        secret = os.environ.get("ALPACA_SECRET_KEY")
        if not key or not secret:
            raise SystemExit("Faltan ALPACA_API_KEY / ALPACA_SECRET_KEY en las variables de entorno.")
        self.headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret,
                        "Content-Type": "application/json", "User-Agent": "experimento-bot/1.0"}

    def _req(self, method: str, url: str, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, headers=self.headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Alpaca {method} {url.split('.markets')[-1]}: HTTP {e.code} {e.read().decode()[:300]}")

    def get(self, path: str):
        return self._req("GET", TRADING_URL + path)

    def write(self, method: str, path: str, body=None):
        if self.dry_run:
            log(f"[dry-run] {method} {path} {json.dumps(body) if body else ''}")
            return {"id": "dry-run"}
        return self._req(method, TRADING_URL + path, body)

    def last_price(self, symbol: str) -> float:
        d = self._req("GET", f"{DATA_URL}/v2/stocks/{symbol}/trades/latest?feed=iex")
        return float(d["trade"]["p"])


# =============================================================================
# fases
# =============================================================================
def premarket(ny_now, state, alp):
    day = ny_now.date().isoformat()
    if state.get("scanned") == day:
        return
    log("premercado: escaneo diario")
    run_skill([S("trader-scanner", "scan.py"), "universe"], 300)
    r = run_skill([S("trader-scanner", "scan.py"), "daily"], 600)
    hits = [l.split()[0] for l in r.stdout.splitlines() if l.startswith("  ") and "$" in l]
    state["scanned"] = day
    state.setdefault("tried", {})[day] = []
    # referencia SPY (solo la primera vez)
    text = DIARY.read_text(encoding="utf-8")
    if "Fecha de inicio: (pendiente" in text and not DRY_RUN:
        spy = alp.last_price("SPY")
        text = text.replace("- Fecha de inicio: (pendiente, la anota la primera tarea de las 15:00)",
                            f"- Fecha de inicio: {day}")
        text = text.replace("- Precio SPY al inicio: (pendiente)",
                            f"- Precio SPY al inicio: {spy:.2f} $ (último precio IEX antes de la apertura)")
        DIARY.write_text(text, encoding="utf-8")
        state["spy_ref"] = spy
        log(f"referencia SPY {spy:.2f}")
    diary(ny_now, f"Premercado: {len(hits)} candidatos ({', '.join(hits[:8])})")


def our_symbols_today(state, day):
    return {o["symbol"] for o in state.get("orders", []) if o.get("date") == day and o.get("status") == "placed"}


def guard_positions(ny_now, state, positions) -> bool:
    """True si todo cuadra. Una posición que el bot no abrió -> STOP."""
    known = {o["symbol"] for o in state.get("orders", []) if o.get("status") == "placed"}
    for p in positions:
        if p["symbol"] not in known:
            halt(ny_now, f"posición desconocida en la cuenta: {p['qty']} {p['symbol']}")
            return False
    return True


def session(ny_now, state, alp, now_arg):
    day = ny_now.date().isoformat()
    tried = state.setdefault("tried", {}).setdefault(day, [])
    positions = alp.get("/v2/positions") if not now_arg else []
    open_orders = alp.get("/v2/orders?status=open&nested=true") if not now_arg else []
    if not guard_positions(ny_now, state, positions):
        return
    if positions or open_orders:
        return  # una posición a la vez
    if state.get("scanned") != day:
        premarket(ny_now, state, alp)

    pin = ["--now", now_arg] if now_arg else []
    try:
        hits = skill_json([S("trader-entry", "entry.py"), "watchlist"] + pin, 300)
    except RuntimeError as e:
        log(f"watchlist: {e}")
        return
    fresh = []
    for h in hits:
        r = h.get("result") or {}
        if r.get("status") != "triggered" or h["symbol"] in tried:
            continue
        if (r.get("minutes_since") or 999) > MAX_TRIGGER_AGE_MIN:
            continue
        if (r.get("last") or {}).get("vs_level_pct", -1) < 0:
            continue  # ya ha vuelto por debajo del nivel
        fresh.append(h["symbol"])
    if not fresh:
        return

    sym = fresh[0]
    tried.append(sym)
    log(f"señal: {sym}")
    try:
        entry = skill_json([S("trader-entry", "entry.py"), "check", sym, "--write"] + pin)
        if entry.get("status") != "triggered":
            log(f"{sym}: la señal ya no está activa ({entry.get('status')})")
            return
        plan = skill_json([S("trader-exit", "exit.py"), "plan", "--write"] + pin)
        tm = skill_json([S("trader-timemachine", "timemachine.py"), "run", "--write"], 600)
        avg_r = float(tm["mc"]["avg_R"])
        if avg_r <= MIN_AVG_R:
            diary(ny_now, f"{sym}: descartado, la time machine da R medio {avg_r:+.2f}")
            return
        price = alp.last_price(sym) if not now_arg else plan["entry"]
        if price > plan["entry"] + MAX_CHASE_R * plan["risk_per_share"]:
            diary(ny_now, f"{sym}: descartado, el precio ({price:.2f}) ya se alejó de la entrada ({plan['entry']:.2f})")
            return
        if price <= plan["stop"]:
            diary(ny_now, f"{sym}: descartado, el precio ({price:.2f}) ya está en el stop")
            return
        size = skill_json([S("trader-budget", "size.py"), "--write"] + pin)
        if not (load_json(TRADER / "orders.json", {}).get("orders")):
            diary(ny_now, f"{sym}: sin orden posible ({size.get('refusal') or 'el tamaño sale 0'})")
            return
        risk = skill_json([S("trader-risk", "check.py"), "--state", str(STATE)] + pin)
    except RuntimeError as e:
        log(f"{sym}: {e}")
        return

    res = risk["results"][0]
    if res["verdict"] != "PASS":
        diary(ny_now, f"{sym}: BLOQUEADO por las reglas: {'; '.join(res['reasons'])}")
        return

    o = load_json(TRADER / "orders.json", {})["orders"][0]
    body = {"symbol": o["symbol"], "qty": o["qty"], "side": "buy", "type": "market",
            "time_in_force": "day", "order_class": "bracket",
            "take_profit": {"limit_price": o["take_profit_limit_price"]},
            "stop_loss": {"stop_price": o["stop_loss_stop_price"]},
            "client_order_id": f"bot-{day}-{o['symbol']}"}
    placed = alp.write("POST", "/v2/orders", body)
    state.setdefault("orders", []).append({
        "at": f"{ny_now:%Y-%m-%dT%H:%M}", "date": day, "symbol": o["symbol"], "side": "buy",
        "qty": o["qty"], "kind": "entry", "max_loss": res["max_loss"], "stop": res["stop"],
        "fingerprint": res["fingerprint"], "status": "placed" if not alp.dry_run else "dry-run",
        "broker_order_id": placed.get("id")})
    msg = (f"COMPRA {o['qty']} {o['symbol']} a mercado (entrada plan {plan['entry']:.2f}, stop {o['stop_loss_stop_price']}, "
           f"objetivo {o['take_profit_limit_price']}, pérdida máx. {res['max_loss']:.2f} $, time machine R medio {avg_r:+.2f})")
    diary(ny_now, ("[simulacro] " if alp.dry_run else "") + msg)
    log(msg)


def flatten(ny_now, state, alp):
    positions = alp.get("/v2/positions")
    if not positions:
        return
    if not guard_positions(ny_now, state, positions):
        return
    for oo in alp.get("/v2/orders?status=open&nested=true"):
        alp.write("DELETE", f"/v2/orders/{oo['id']}")
    for p in positions:
        alp.write("DELETE", f"/v2/positions/{p['symbol']}")
        diary(ny_now, f"Cierre fin de día: vendo {p['qty']} {p['symbol']} (P/G no realizada {float(p['unrealized_pl']):+.2f} $)")
        log(f"cierre {p['symbol']}")


def end_of_day(ny_now, state, alp):
    day = ny_now.date().isoformat()
    if state.get("summarized") == day:
        return
    start = f"{day}T04:00:00Z"  # medianoche de Nueva York, aprox., en UTC
    closed = alp.get(f"/v2/orders?status=closed&after={start}&nested=true&limit=500&direction=asc")
    flat = []

    def walk(lst):
        for o in lst:
            flat.append(o)
            walk(o.get("legs") or [])
    walk(closed)
    pnl, n = 0.0, 0
    for o in flat:
        if o.get("status") != "filled" or not o.get("filled_avg_price"):
            continue
        q, px = float(o["filled_qty"]), float(o["filled_avg_price"])
        pnl += q * px if o["side"] == "sell" else -q * px
        n += o["side"] == "buy"
    state.setdefault("days", {})[day] = round(pnl, 2)
    total = sum(state["days"].values())
    line = f"Fin del día: {n} compras, resultado del día {pnl:+.2f} $, acumulado {total:+.2f} $ ({total / 10:+.2f} % sobre 1.000 $)"
    if state.get("spy_ref"):
        spy = alp.last_price("SPY")
        bench = 1000 * (spy / state["spy_ref"] - 1)
        line += f"; SPY desde el inicio {bench:+.2f} $"
    diary(ny_now, line)
    state["summarized"] = day
    log(line)


# =============================================================================
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="no envía ni cancela órdenes")
    ap.add_argument("--now", help='hora de Nueva York simulada "YYYY-MM-DD HH:MM" (implica --dry-run)')
    ap.add_argument("--loop", action="store_true", help="repetir el tick cada 5 minutos (GitHub Actions)")
    ap.add_argument("--until-ny", default="16:15", help="con --loop: parar a esta hora de Nueva York")
    ap.add_argument("--max-minutes", type=float, default=340, help="con --loop: parar tras estos minutos")
    a = ap.parse_args()
    if a.loop:
        return loop(a)
    if a.now:
        a.dry_run = True
    global DRY_RUN
    DRY_RUN = a.dry_run

    if STOP.exists():
        log("trader/STOP existe: no hago nada")
        return 0
    # evitar dos ticks a la vez
    try:
        fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        if (dt.datetime.now().timestamp() - LOCK.stat().st_mtime) < 900:
            log("otro tick sigue en marcha")
            return 0
        LOCK.unlink(); LOCK.touch()
    try:
        return tick(a)
    except Exception as e:  # noqa: BLE001
        log(f"ERROR: {type(e).__name__}: {e}")
        return 1
    finally:
        LOCK.unlink(missing_ok=True)


def loop(a) -> int:
    """Para GitHub Actions: un tick cada 5 minutos hasta --until-ny o --max-minutes."""
    import time
    global DRY_RUN
    DRY_RUN = a.dry_run
    started = time.monotonic()
    alp = Alpaca(a.dry_run)
    today = dt.datetime.fromisoformat(alp.get("/v2/clock")["timestamp"]).date()
    if not alp.get(f"/v2/calendar?start={today}&end={today}"):
        log(f"{today}: la bolsa no abre hoy")
        return 0
    while True:
        if STOP.exists():
            log("trader/STOP existe: no hago nada")
            return 0
        try:
            tick(a)
        except Exception as e:  # noqa: BLE001
            log(f"ERROR: {type(e).__name__}: {e}")
        ny = dt.datetime.fromisoformat(alp.get("/v2/clock")["timestamp"]).replace(tzinfo=None)
        elapsed = (time.monotonic() - started) / 60
        if ny.strftime("%H:%M") >= a.until_ny or elapsed + 5 > a.max_minutes or ny.weekday() >= 5:
            log(f"fin del bucle ({ny:%H:%M} NY, {elapsed:.0f} min)")
            return 0
        time.sleep(300 - (time.time() % 300) + 5)  # al siguiente múltiplo de 5 minutos


def tick(a) -> int:
    alp = Alpaca(a.dry_run)
    acct = alp.get("/v2/account")
    if not str(acct.get("account_number", "")).startswith("PA"):
        halt(dt.datetime.now(), "la cuenta de Alpaca no es paper")
        return 1
    state = load_json(STATE, {"orders": []})

    if a.now:
        ny_now = dt.datetime.strptime(a.now, "%Y-%m-%d %H:%M")
        is_open, close_at = True, ny_now.replace(hour=16, minute=0)
    else:
        clock = alp.get("/v2/clock")
        ts = dt.datetime.fromisoformat(clock["timestamp"])
        ny_now = ts.replace(tzinfo=None, microsecond=0)
        is_open = clock["is_open"]
        nc = dt.datetime.fromisoformat(clock["next_close"]).replace(tzinfo=None)
        close_at = nc if nc.date() == ny_now.date() else ny_now.replace(hour=16, minute=0)
        if not is_open and ny_now.weekday() >= 5:
            return 0

    hm = ny_now.strftime("%H:%M")
    if is_open and ny_now >= close_at - dt.timedelta(minutes=FLATTEN_MIN_BEFORE_CLOSE):
        flatten(ny_now, state, alp)
    elif is_open and "09:45" <= hm <= "15:30":
        session(ny_now, state, alp, a.now)
    elif not is_open and "09:00" <= hm < "09:30":
        premarket(ny_now, state, alp)
    elif not is_open and hm >= "16:05" and not a.now:
        # solo si hoy hubo sesión
        cal = alp.get(f"/v2/calendar?start={ny_now.date()}&end={ny_now.date()}")
        if cal:
            end_of_day(ny_now, state, alp)

    if not a.now:
        save_json(STATE, state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
