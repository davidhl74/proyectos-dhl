"""Graba las estadísticas de un partido mientras se juega, para verlo después en diferido.

Consulta API-Sports cada pocos minutos y guarda cada foto en la carpeta de salida:
  <id>.json    el partido y todas sus fotos, con la hora de cada una
  index.json   la lista de partidos grabados, sin marcadores para no desvelar nada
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
LEAGUES = {94: "Liga Femenina Endesa", 117: "Liga Endesa ACB", 165: "Copa de la Reina", 119: "Copa del Rey"}
LIVE = {"Q1", "Q2", "Q3", "Q4", "OT", "BT", "HT"}
DONE = {"FT", "AOT"}
OFF = {"POST", "CANC", "SUSP", "AWD", "ABD"}
MADRID = ZoneInfo("Europe/Madrid")
OUT = Path(os.environ.get("SALIDA", "grabaciones"))
TEAM = os.environ.get("EQUIPO") or "Zaragoza"
AHEAD = float(os.environ.get("HORAS") or 3.4) * 3600   # partidos que empiezan en este plazo
STEP = float(os.environ.get("CADA") or 120)            # segundos entre fotos
BUDGET = int(os.environ.get("TOPE") or 80)             # consultas como máximo en cada ejecución
MAX_GAME = 3.25 * 3600                                 # un partido no se sigue más de este tiempo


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
        if r.returncode:
            print("Aviso: no se ha podido subir; se reintenta con la próxima foto.", r.stderr.strip()[-300:], flush=True)


def record(api, games):
    """Graba a la vez los partidos dados hasta que acaben todos."""
    recs = {}
    for g in games:
        recs[g["id"]] = {"id": g["id"], "comp": LEAGUES.get(g["league"]["id"], g["league"]["name"]), "start": g["timestamp"],
                         "home": g["teams"]["home"]["name"], "away": g["teams"]["away"]["name"], "done": False, "tip": None, "snaps": [],
                         "_ids": (g["teams"]["home"]["id"], g["teams"]["away"]["id"]), "_n": 0, "_last": None}
    step = STEP * len(games)
    while any(not r["done"] for r in recs.values()):
        begin = time.time()
        for r in recs.values():
            if r["done"] or time.time() < r["start"]:
                continue
            if time.time() > r["start"] + MAX_GAME:
                r["done"] = True
                continue
            try:
                rows = players(api.get(f"/games/statistics/players?id={r['id']}"), *r["_ids"])
                snap = {"at": int(time.time()), "p": rows}
                # El marcador por cuartos solo cambia despacio: una de cada cinco fotos basta.
                if r["_n"] % 5 == 0 or (rows and rows == r["_last"]):
                    g = api.get(f"/games?id={r['id']}")
                    if g:
                        snap["g"] = line(g[0])
                        if snap["g"]["status"] in OFF:
                            r["done"] = True
                r["_n"] += 1
                over = snap.get("g", {}).get("status") in DONE
                played = [sum(seconds(p[3]) for p in rows if p[0] == s) / 5 for s in (0, 1)]
                if r["tip"] is None and max(played) > 0:
                    r["tip"] = int(snap["at"] - max(played))   # salto inicial, según el reloj de juego
                if rows != r["_last"] or "g" in snap:
                    r["snaps"].append(snap)
                    r["_last"] = rows
                if over:
                    # Una última foto con las correcciones de después del final.
                    time.sleep(min(STEP, 180))
                    last = players(api.get(f"/games/statistics/players?id={r['id']}"), *r["_ids"])
                    if last and last != rows:
                        r["snaps"].append({"at": int(time.time()), "p": last, "g": snap["g"]})
                    r["done"] = True
                save({k: v for k, v in r.items() if k[0] != "_"})
                print(dt.datetime.now(MADRID).strftime("%H:%M"), r["id"], len(r["snaps"]), "fotos,", api.used, "consultas", flush=True)
            except Quota as e:
                print("Se para:", e, flush=True)
                for x in recs.values():
                    if x["snaps"]:
                        save({k: v for k, v in x.items() if k[0] != "_"})
                return
            except Exception as e:  # un fallo suelto de red no corta la grabación
                print("Aviso:", type(e).__name__, str(e)[:200], flush=True)
        time.sleep(max(0, step - (time.time() - begin)) if any(time.time() >= r["start"] for r in recs.values())
                   else max(1, min(r["start"] for r in recs.values()) - time.time()))


def main():
    if not os.environ.get("API_SPORTS_KEY"):
        sys.exit("Falta el secreto API_SPORTS_KEY.")
    api, now = Api(), time.time()
    days = sorted({dt.datetime.fromtimestamp(t, MADRID).date().isoformat() for t in (now - 1200, now + AHEAD)})
    every = os.environ.get("TODAS_LAS_LIGAS") == "1"
    found = [g for d in days for g in api.get(f"/games?date={d}&timezone=Europe/Madrid")
             if (every or g["league"]["id"] in LEAGUES) and norm(TEAM) in norm(g["teams"]["home"]["name"] + " " + g["teams"]["away"]["name"])]
    games = [g for g in found if g["status"]["short"] in LIVE or (g["status"]["short"] == "NS" and now - 1800 <= g["timestamp"] <= now + AHEAD)]
    if not games:
        print("No hay partidos que grabar en este tramo.")
        return
    for g in games:
        print("Se grabará:", g["teams"]["home"]["name"], "-", g["teams"]["away"]["name"], dt.datetime.fromtimestamp(g["timestamp"], MADRID).strftime("%H:%M"), flush=True)
    record(api, games)


if __name__ == "__main__":
    main()
