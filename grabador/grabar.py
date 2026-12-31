"""Graba las estadísticas del Casademont femenino mientras juega, para verlas en directo o en diferido.

Solo actúa los días pedidos (pedidos.json). Toma una foto por cada minuto de juego, no de reloj:
en los descansos y con el partido parado no consulta. En la carpeta de salida deja:
  <id>.json      el partido y todas sus fotos, con la hora de cada una
  index.json     la lista de partidos grabados, sin marcadores para no desvelar nada
  pedidos.json   los días que hay que grabar
La clave se lee de API_SPORTS_KEY y no se escribe en ningún sitio.
"""
import datetime as dt
import json
import os
import subprocess
import sys
import time
import unicodedata
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

API = "https://v1.basketball.api-sports.io"
LEAGUES = {94: "Liga Femenina Endesa", 359: "EuroLeague Women", 165: "Copa de la Reina"}
LIVE = {"Q1", "Q2", "Q3", "Q4", "OT", "BT", "HT"}
DONE = {"FT", "AOT"}
OFF = {"POST", "CANC", "SUSP", "AWD", "ABD"}
MADRID = ZoneInfo("Europe/Madrid")
OUT = Path(os.environ.get("SALIDA", "grabaciones"))
TEAM = os.environ.get("EQUIPO") or "Zaragoza"
AHEAD = float(os.environ.get("HORAS") or 3.4) * 3600   # partidos que empiezan en este plazo
BUDGET = int(os.environ.get("TOPE") or 60)             # consultas como máximo en cada ejecución
MAX_GAME = 3.25 * 3600                                 # un partido no se sigue más de este tiempo
PACE = 2.3                                             # segundos reales por segundo de juego, al empezar
BREAKS = {1: 100, 2: 840, 3: 100}                      # descanso tras cada cuarto, algo por debajo del oficial


class Quota(Exception):
    """No quedan consultas."""


class Api:
    def __init__(self):
        self.used = 0

    def get(self, path):
        if self.used >= BUDGET:
            raise Quota("tope de consultas de esta grabación")
        self.used += 1
        req = urllib.request.Request(API + path, headers={"x-apisports-key": os.environ["API_SPORTS_KEY"], "User-Agent": "grabador-baloncesto"})
        with urllib.request.urlopen(req, timeout=30) as r:
            body = json.load(r)
        err = body.get("errors")
        if err:
            if "requests" in err:
                raise Quota("API-Sports no da más consultas hoy")
            raise RuntimeError("API-Sports: " + ", ".join(err if isinstance(err, dict) else map(str, err)))
        return body.get("response") or []


def norm(s):
    return "".join(c for c in unicodedata.normalize("NFD", str(s)) if not unicodedata.combining(c)).lower()


def shot(x):
    x = x or {}
    return [x.get("total") or 0, x.get("attempts") or 0]


def seconds(m):
    try:
        a, b = str(m).split(":")
        return int(a) * 60 + int(b)
    except ValueError:
        return 0


def players(rows, home, away):
    """[lado, nombre, titular, minutos, puntos, t2, t3, tl, rebotes, asistencias]"""
    side = {home: 0, away: 1}
    return [[side[p["team"]["id"]], p["player"]["name"], int(p.get("type") == "starters"), p.get("minutes"), p.get("points") or 0,
             shot(p.get("field_goals")), shot(p.get("threepoint_goals")), shot(p.get("freethrows_goals")),
             (p.get("rebounds") or {}).get("total") or 0, p.get("assists") or 0] for p in rows if p["team"]["id"] in side]


def line(g):
    s = g["scores"]
    return {"status": g["status"]["short"], "timer": g["status"].get("timer"),
            **{k: [s[k].get("total")] + [s[k].get(q) for q in ("quarter_1", "quarter_2", "quarter_3", "quarter_4", "over_time")] for k in ("home", "away")}}


def save(rec):
    """Escribe el partido y el índice, y los sube a su rama."""
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{rec['id']}.json").write_text(json.dumps(rec, ensure_ascii=False, separators=(",", ":")), "utf-8")
    index = OUT / "index.json"
    items = [x for x in (json.loads(index.read_text("utf-8")) if index.exists() else []) if x["id"] != rec["id"]]
    items.append({k: rec[k] for k in ("id", "comp", "start", "home", "away")})
    index.write_text(json.dumps(sorted(items, key=lambda x: -x["start"]), ensure_ascii=False, indent=1), "utf-8")
    if os.environ.get("SUBIR") == "1":
        git = lambda *a: subprocess.run(["git", "-C", str(OUT), *a], check=False, capture_output=True, text=True)
        git("add", "-A")
        git("commit", "-m", "Actualiza la grabación")
        r = git("push", "origin", "HEAD:grabaciones")
        if r.returncode:   # otro ha subido algo entretanto (por ejemplo, un pedido)
            git("pull", "--rebase", "origin", "grabaciones")
            r = git("push", "origin", "HEAD:grabaciones")
        if r.returncode:
            print("Aviso: no se ha podido subir; se reintenta con la próxima foto.", r.stderr.strip()[-300:], flush=True)


def clock(rows):
    """Segundos de juego transcurridos: los minutos de cada equipo, entre cinco."""
    return max(sum(seconds(p[3]) for p in rows if p[0] == s) / 5 for s in (0, 1)) if rows else 0


def record(api, g):
    """Sigue un partido hasta que acaba, con una foto por minuto de juego."""
    ids = (g["teams"]["home"]["id"], g["teams"]["away"]["id"])
    rec = {"id": g["id"], "comp": LEAGUES.get(g["league"]["id"], g["league"]["name"]), "start": g["timestamp"],
           "home": g["teams"]["home"]["name"], "away": g["teams"]["away"]["name"], "done": False, "tip": None, "snaps": []}
    time.sleep(max(0, rec["start"] + 90 - time.time()))
    pace, last, quarter, still = PACE, None, 0, 0      # quarter: cuartos cuyo marcador ya se ha pedido
    prev = None                                        # (hora, reloj de juego) de la foto anterior
    try:
        while not rec["done"] and time.time() < rec["start"] + MAX_GAME:
            wait = 60
            try:
                rows = players(api.get(f"/games/statistics/players?id={rec['id']}"), *ids)
                now, played = time.time(), clock(rows)
                snap = {"at": int(now), "p": rows}
                moved = prev is None or played > prev[1] + 5
                still = 0 if moved else still + 1
                if rec["tip"] is None and played > 0:
                    rec["tip"] = int(now - played)     # salto inicial, según el reloj de juego
                period = played / 600
                ended = int(period + 0.01) if played < 2400 else 4 + int((played - 2395) // 300)
                # El marcador por cuartos solo se pide al cerrar cada cuarto, o si el reloj no avanza.
                if ended > quarter or still in (4, 9) or (played >= 2395 and still in (1, 2, 3)):
                    found = api.get(f"/games?id={rec['id']}")
                    if found:
                        snap["g"] = line(found[0])
                        quarter = max(quarter, ended)
                        rec["done"] = snap["g"]["status"] in DONE | OFF
                if rows != last or "g" in snap:
                    rec["snaps"].append(snap)
                    last = rows
                    save(rec)
                if prev and moved and played - prev[1] < 200 and int(prev[1] // 600) == int(played // 600):
                    real = (now - prev[0]) / (played - prev[1])
                    pace = min(4, max(1.2, 0.7 * pace + 0.3 * real))
                prev = (now, played)
                # Un minuto de juego más; si quedan pocas consultas, se reparten y se guardan ocho para el final.
                spare = max(1, BUDGET - 8 - api.used)
                wait = max(60, pace * max(60, (2400 - played) / spare)) if played else 90
                if not moved:
                    wait = min(180, 60 * (still + 1))
                elif ended in BREAKS and played - ended * 600 < 5:
                    wait = BREAKS[ended]
                elif played >= 2340:
                    wait = 75                          # último minuto: suele alargarse
                print(dt.datetime.now(MADRID).strftime("%H:%M"), f"minuto {played / 60:.1f}", len(rec["snaps"]), "fotos,", api.used, "consultas", flush=True)
            except Quota:
                raise
            except Exception as e:  # un fallo suelto de red no corta la grabación
                print("Aviso:", type(e).__name__, str(e)[:200], flush=True)
            if not rec["done"]:
                time.sleep(wait)
        if rec["snaps"]:
            # Una última foto con las correcciones de después del final.
            time.sleep(150)
            rows = players(api.get(f"/games/statistics/players?id={rec['id']}"), *ids)
            if rows and rows != last:
                rec["snaps"].append({"at": int(time.time()), "p": rows, **({"g": rec["snaps"][-1]["g"]} if "g" in rec["snaps"][-1] else {})})
    except Quota as e:
        print("Se para:", e, flush=True)
    except Exception as e:
        print("Aviso:", type(e).__name__, str(e)[:200], flush=True)
    rec["done"] = True
    if rec["snaps"]:
        save(rec)


def wanted():
    f = OUT / "pedidos.json"
    return json.loads(f.read_text("utf-8")) if f.exists() else []


def ask(day):
    """Apunta un día para grabarlo."""
    today = dt.datetime.now(MADRID).date()
    day = today if norm(day).strip() in ("", "hoy") else today + dt.timedelta(1) if norm(day).strip() == "manana" else dt.date.fromisoformat(day.strip())
    if day < today:
        sys.exit("Ese día ya ha pasado.")
    OUT.mkdir(parents=True, exist_ok=True)
    days = sorted({d for d in wanted() if d >= today.isoformat()} | {day.isoformat()})
    (OUT / "pedidos.json").write_text(json.dumps(days), "utf-8")
    print("Días pedidos:", ", ".join(days))


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "pedir":
        ask(sys.argv[2] if len(sys.argv) > 2 else "hoy")
        return
    now = time.time()
    today = dt.datetime.fromtimestamp(now, MADRID).date().isoformat()
    if today not in wanted():
        print("Hoy no hay ninguna grabación pedida. No se gasta ninguna consulta.")
        return
    if not os.environ.get("API_SPORTS_KEY"):
        sys.exit("Falta el secreto API_SPORTS_KEY.")
    api = Api()
    games = [g for g in api.get(f"/games?date={today}&timezone=Europe/Madrid")
             if g["league"]["id"] in LEAGUES and norm(TEAM) in norm(g["teams"]["home"]["name"] + " " + g["teams"]["away"]["name"])
             and (g["status"]["short"] in LIVE or (g["status"]["short"] == "NS" and now - 1800 <= g["timestamp"] <= now + AHEAD))]
    if not games:
        print("El Casademont femenino no juega en este tramo.")
        return
    g = games[0]
    print("Se grabará:", g["teams"]["home"]["name"], "-", g["teams"]["away"]["name"], dt.datetime.fromtimestamp(g["timestamp"], MADRID).strftime("%H:%M"), flush=True)
    record(api, g)


if __name__ == "__main__":
    main()
