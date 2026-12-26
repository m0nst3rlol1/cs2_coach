import os
import re
import json
import sqlite3
import traceback
import tempfile
import threading
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from collections import Counter, defaultdict
from flask import (
    Flask, request, jsonify, render_template, send_from_directory,
    session, redirect, url_for
)
from awpy import Demo

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-me-in-production")
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024  # 50 МБ
app.config["TEMPLATES_AUTO_RELOAD"] = True

BASE_DIR = os.path.dirname(__file__)
DB_PATH = os.path.join(BASE_DIR, "history.db")
STATIC_DIR = os.path.join(BASE_DIR, "static")

_executor = ThreadPoolExecutor(max_workers=2)
_db_lock = threading.Lock()

STEAM_OPENID = "https://steamcommunity.com/openid/login"
STEAM_OPENID_VERIFY = "https://steamcommunity.com/openid/login"


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                file TEXT,
                player TEXT,
                steamid TEXT,
                stats TEXT,
                highlights TEXT,
                extra TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                steamid TEXT PRIMARY KEY,
                name TEXT,
                avatar TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()


def save_history(entry):
    with _db_lock, sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO history (file, player, steamid, stats, highlights, extra) VALUES (?, ?, ?, ?, ?, ?)",
            (
                entry.get("file", ""),
                entry.get("player", ""),
                entry.get("steamid", ""),
                json.dumps(entry.get("stats", {}), ensure_ascii=False),
                json.dumps(entry.get("highlights", []), ensure_ascii=False),
                json.dumps(entry.get("extra", {}), ensure_ascii=False),
            ),
        )
        conn.commit()


def load_history(limit=20, steamid=None):
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        if steamid:
            rows = conn.execute(
                "SELECT id, created_at, file, player, steamid, stats, highlights, extra FROM history WHERE steamid=? ORDER BY id DESC LIMIT ?",
                (steamid, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, created_at, file, player, steamid, stats, highlights, extra FROM history ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    result = []
    for r in rows:
        result.append({
            "id": r["id"],
            "created_at": r["created_at"],
            "file": r["file"],
            "player": r["player"],
            "steamid": r["steamid"],
            "stats": json.loads(r["stats"] or "{}"),
            "highlights": json.loads(r["highlights"] or "[]"),
            "extra": json.loads(r["extra"] or "{}"),
        })
    result.reverse()
    return result


def get_user(steamid):
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM users WHERE steamid=?", (steamid,)).fetchone()
        return dict(row) if row else None


def upsert_user(steamid, name="", avatar=""):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO users (steamid, name, avatar) VALUES (?, ?, ?) "
            "ON CONFLICT(steamid) DO UPDATE SET name=excluded.name, avatar=excluded.avatar",
            (steamid, name, avatar),
        )
        conn.commit()


def round_for_tick(tick, rounds):
    for r in rounds:
        start = r.get("start_tick") or r.get("freeze_end_tick") or r.get("start")
        end = r.get("end_tick") or r.get("end")
        if start is not None and end is not None and start <= tick <= end:
            return r.get("round_num")
    return None


def buy_type(money):
    if money is None:
        return "—"
    try:
        m = float(money)
    except Exception:
        return "—"
    if m < 1500:
        return "eco"
    if m < 3500:
        return "force"
    return "full"


def player_level(score):
    if score >= 90: return 10
    if score >= 80: return 9
    if score >= 70: return 8
    if score >= 60: return 7
    if score >= 50: return 6
    if score >= 40: return 5
    if score >= 30: return 4
    if score >= 20: return 3
    if score >= 10: return 2
    return 1


def compute_achievements(stats, extra):
    ach = []
    bw = extra.get("best_weapon", {})
    if bw.get("name", "").lower().startswith("awp") and bw.get("kills", 0) >= 5:
        ach.append({"id": "sniper", "name": "Снайпер", "desc": "5+ убийств из AWP", "icon": "🎯"})
    clutches_total = sum(extra.get("clutches", {}).values())
    if clutches_total >= 2:
        ach.append({"id": "clutcher", "name": "Клатчер", "desc": "2+ клатча", "icon": "🛡️"})
    if stats.get("hs_pct", 0) >= 50:
        ach.append({"id": "headshot", "name": "Хедшот-машина", "desc": "HS% ≥ 50", "icon": "💀"})
    if stats.get("kast", 0) >= 80:
        ach.append({"id": "survivor", "name": "Выживший", "desc": "KAST ≥ 80%", "icon": "❤️"})
    if extra.get("opening_kills", 0) >= 5:
        ach.append({"id": "opener", "name": "Открыватель", "desc": "5+ opening kills", "icon": "⚡"})
    if extra.get("trade_kills", 0) >= 5:
        ach.append({"id": "trader", "name": "Торговец", "desc": "5+ trade kills", "icon": "🔄"})
    return ach


def compute_goals(stats):
    return [
        {"name": "K/D до 1.2", "current": stats.get("kd", 0), "target": 1.2,
         "pct": min(100, round(100 * stats.get("kd", 0) / 1.2))},
        {"name": "KAST до 75%", "current": stats.get("kast", 0), "target": 75,
         "pct": min(100, round(100 * stats.get("kast", 0) / 75))},
        {"name": "HS% до 40%", "current": stats.get("hs_pct", 0), "target": 40,
         "pct": min(100, round(100 * stats.get("hs_pct", 0) / 40))},
        {"name": "ADR до 80", "current": stats.get("adr", 0), "target": 80,
         "pct": min(100, round(100 * stats.get("adr", 0) / 80))},
    ]


def analyze_demo(dem_path: str, player_name: str):
    try:
        demo = Demo(dem_path)
    except Exception as e:
        return {"error": f"Не удалось открыть демку: {e}"}

    try:
        stats_df = demo.stats
        me = stats_df.filter(stats_df["name"] == player_name)
        if me.is_empty():
            return {
                "error": f"Игрок '{player_name}' не найден",
                "available": stats_df["name"].to_list(),
            }
        row = me.row(0, named=True)
    except Exception as e:
        return {"error": f"Ошибка чтения статистики: {e}"}

    kills = row.get("kills", 0) or 0
    deaths = row.get("deaths", 0) or 0
    adr = row.get("adr", 0) or 0
    kast = row.get("kast", 0) or 0

    try:
        rounds_list = list(demo.rounds.iter_rows(named=True))
    except Exception:
        rounds_list = []

    try:
        kills_df = demo.kills
        my_kills = list(kills_df.filter(kills_df["attacker_name"] == player_name).iter_rows(named=True))
        my_deaths = list(kills_df.filter(kills_df["victim_name"] == player_name).iter_rows(named=True))
    except Exception:
        my_kills = []
        my_deaths = []

    round_kill_counts = {}
    for k in my_kills:
        rn = round_for_tick(k.get("tick", 0), rounds_list)
        if rn is not None:
            round_kill_counts[rn] = round_kill_counts.get(rn, 0) + 1
    highlights = sorted([rn for rn, cnt in round_kill_counts.items() if cnt >= 2])

    death_rounds = set()
    for d in my_deaths:
        rn = round_for_tick(d.get("tick", 0), rounds_list)
        if rn is not None:
            death_rounds.add(rn)
    bad_rounds = death_rounds - set(round_kill_counts.keys())

    hs_count = sum(1 for k in my_kills if k.get("headshot"))
    hs_pct = round(100.0 * hs_count / max(len(my_kills), 1), 1)

    clutches = {"1v1": 0, "1v2": 0, "1v3": 0, "1vX": 0}
    for rn in highlights:
        if rn not in death_rounds:
            cnt = round_kill_counts[rn]
            if cnt == 1: clutches["1v1"] += 1
            elif cnt == 2: clutches["1v2"] += 1
            elif cnt == 3: clutches["1v3"] += 1
            else: clutches["1vX"] += 1

    opening_kills = 0
    for r in rounds_list:
        rn = r.get("round_num")
        rk = [k for k in my_kills if round_for_tick(k.get("tick", 0), [r]) == rn]
        if rk:
            opening_kills += 1

    trade_kills = sum(1 for k in my_kills if k.get("is_trade"))

    weapons = Counter(k.get("weapon") for k in my_kills if k.get("weapon"))
    best_weapon = weapons.most_common(1)[0] if weapons else ("—", 0)

    score = round(min(100, max(0, (kills / max(deaths, 1)) * 30 + adr * 0.4 + kast * 0.3)))
    best_round = None
    if round_kill_counts:
        best_rn = max(round_kill_counts, key=round_kill_counts.get)
        best_round = {"round": best_rn, "kills": round_kill_counts[best_rn]}

    sides = {
        "CT": {"kills": 0, "deaths": 0, "rounds": 0, "damage": 0, "kast_rounds": 0},
        "T":  {"kills": 0, "deaths": 0, "rounds": 0, "damage": 0, "kast_rounds": 0},
    }
    for k in my_kills:
        side = (k.get("attacker_side") or "").upper()
        if side in sides:
            sides[side]["kills"] += 1
    for d in my_deaths:
        side = (d.get("victim_side") or "").upper()
        if side in sides:
            sides[side]["deaths"] += 1

    for r in rounds_list:
        rn = r.get("round_num")
        side = None
        for k in my_kills:
            if round_for_tick(k.get("tick", 0), [r]) == rn:
                side = (k.get("attacker_side") or "").upper()
                break
        if side in sides:
            sides[side]["rounds"] += 1

    for s in sides.values():
        s["kd"] = round(s["kills"] / max(s["deaths"], 1), 2)
        s["adr"] = round(s["damage"] / max(s["rounds"], 1), 1) if s["rounds"] else 0
        s["kast"] = round(100.0 * s["kast_rounds"] / max(s["rounds"], 1), 1) if s["rounds"] else 0

    death_points = []
    for d in my_deaths:
        x, y = d.get("victim_x"), d.get("victim_y")
        if x is not None and y is not None:
            try:
                death_points.append([round(float(x), 1), round(float(y), 1)])
            except Exception:
                pass

    rounds_table = []
    dmg_by_round = defaultdict(int)
    for k in my_kills:
        rn = round_for_tick(k.get("tick", 0), rounds_list)
        if rn is not None:
            dmg_by_round[rn] += 100

    for r in rounds_list:
        rn = r.get("round_num")
        side = None
        for k in my_kills:
            if round_for_tick(k.get("tick", 0), [r]) == rn:
                side = (k.get("attacker_side") or "").upper()
                break
        if side is None:
            for d in my_deaths:
                if round_for_tick(d.get("tick", 0), [r]) == rn:
                    side = (d.get("victim_side") or "").upper()
                    break

        ct_money = r.get("ct_eq") or r.get("ct_money") or r.get("ct_equipment_value")
        t_money = r.get("t_eq") or r.get("t_money") or r.get("t_equipment_value")

        if side == "CT":
            our_money, their_money = ct_money, t_money
        elif side == "T":
            our_money, their_money = t_money, ct_money
        else:
            our_money, their_money = ct_money, t_money

        winner = r.get("winner_side") or r.get("winner") or "—"

        rounds_table.append({
            "round": rn,
            "side": side or "—",
            "buy": f"{buy_type(our_money)} / {buy_type(their_money)}",
            "kills": round_kill_counts.get(rn, 0),
            "deaths": 1 if rn in death_rounds else 0,
            "damage": dmg_by_round.get(rn, 0),
            "winner": winner,
        })

    stats_block = {
        "kills": kills,
        "deaths": deaths,
        "adr": round(adr, 1),
        "kast": round(kast, 1),
        "kd": round(kills / max(deaths, 1), 2),
        "hs_pct": hs_pct,
        "score": score,
        "level": player_level(score),
    }
    extra_block = {
        "clutches": clutches,
        "opening_kills": opening_kills,
        "trade_kills": trade_kills,
        "best_weapon": {"name": best_weapon[0], "kills": best_weapon[1]},
        "best_round": best_round,
        "bad_rounds_count": len(bad_rounds),
        "sides": sides,
        "death_points": death_points,
        "rounds_table": rounds_table,
    }

    advice = []
    if kast < 70:
        advice.append("KAST ниже 70% — тренируй выживаемость: не умирай в одиночку, играй на trade.")
    if adr < 70:
        advice.append("ADR ниже 70 — тренируй урон: чаще участвуй в раундах, не прячься.")
    if kills / max(deaths, 1) < 1.0:
        advice.append("K/D ниже 1.0 — тренируй дуэли и пик-тайминг.")
    if bad_rounds:
        advice.append(f"Раундов со смертью без убийства: {len(bad_rounds)} — тренируй позиционирование и пик-тайминг.")
    if hs_pct < 30:
        advice.append("HS% ниже 30 — тренируй аим: aim_botz, deathmatch с акцентом на голову.")
    if not highlights:
        advice.append("Мультикиллов нет — тренируй уверенность в дуэлях и второй фраг.")

    achievements = compute_achievements(stats_block, extra_block)
    goals = compute_goals(stats_block)

    return {
        "player": player_name,
        "stats": stats_block,
        "extra": extra_block,
        "advice": advice,
        "highlights": [{"round": rn, "kills": round_kill_counts[rn]} for rn in highlights],
        "achievements": achievements,
        "goals": goals,
    }


def process_upload(file_storage, player):
    with tempfile.NamedTemporaryFile(delete=False, suffix=".dem") as tmp:
        file_storage.save(tmp.name)
        tmp_path = tmp.name
    try:
        return analyze_demo(tmp_path, player)
    finally:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass


def process_url(url, player):
    with tempfile.NamedTemporaryFile(delete=False, suffix=".dem") as tmp:
        tmp_path = tmp.name
    try:
        urllib.request.urlretrieve(url, tmp_path)
        return analyze_demo(tmp_path, player)
    finally:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass


def steam_login_url():
    params = {
        "openid.ns": "http://specs.openid.net/auth/2.0",
        "openid.mode": "checkid_setup",
        "openid.return_to": url_for("steam_callback", _external=True),
        "openid.realm": url_for("index", _external=True),
        "openid.identity": "http://specs.openid.net/auth/2.0/identifier_select",
        "openid.claimed_id": "http://specs.openid.net/auth/2.0/identifier_select",
    }
    return STEAM_OPENID + "?" + urllib.parse.urlencode(params)


def verify_steam_openid(args):
    params = dict(args)
    params["openid.mode"] = "check_authentication"
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(STEAM_OPENID_VERIFY, data=data)
    with urllib.request.urlopen(req, timeout=10) as resp:
        text = resp.read().decode()
    if "is_valid:true" not in text:
        return None
    claimed = params.get("openid.claimed_id", "")
    m = re.search(r"/id/(\d+)", claimed)
    if not m:
        return None
    return m.group(1)


@app.route("/health")
def health():
    return "ok", 200


@app.route("/")
def index():
    return render_template("index.html", user=get_user(session.get("steamid")) if session.get("steamid") else None)


@app.route("/login/steam")
def login_steam():
    return redirect(steam_login_url())


@app.route("/login/steam/callback")
def steam_callback():
    steamid = verify_steam_openid(request.args)
    if not steamid:
        return "Steam authentication failed", 400
    session["steamid"] = steamid
    upsert_user(steamid, name=request.args.get("openid.identity", ""))
    return redirect(url_for("index"))


@app.route("/logout")
def logout():
    session.pop("steamid", None)
    return redirect(url_for("index"))


@app.route("/me")
def me():
    if not session.get("steamid"):
        return jsonify({"error": "not logged in"}), 401
    return jsonify({"steamid": session["steamid"], "user": get_user(session["steamid"])})


@app.route("/profile/<steamid>")
def profile(steamid):
    user = get_user(steamid)
    hist = load_history(limit=10, steamid=steamid)
    return render_template("profile.html", steamid=steamid, user=user, history=hist)


@app.route("/analyze", methods=["POST"])
def analyze():
    if "demo" not in request.files:
        return jsonify({"error": "Файл не загружен"}), 400
    file = request.files["demo"]
    player = request.form.get("player", "").strip()
    if not player:
        return jsonify({"error": "Укажите ник"}), 400
    if not file.filename.lower().endswith(".dem"):
        return jsonify({"error": "Нужен файл .dem"}), 400

    future = _executor.submit(process_upload, file, player)
    try:
        result = future.result(timeout=300)
    except Exception as e:
        traceback.print_exc()
        result = {"error": f"Ошибка парсинга: {e}"}

    if "error" not in result:
        save_history({
            "file": file.filename,
            "player": result["player"],
            "steamid": session.get("steamid", ""),
            "stats": result["stats"],
            "highlights": result["highlights"],
            "extra": result.get("extra", {}),
        })

    return jsonify(result)


@app.route("/analyze-url", methods=["POST"])
def analyze_url():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    player = (data.get("player") or "").strip()
    if not url or not player:
        return jsonify({"error": "Нужны url и player"}), 400
    if not url.lower().endswith(".dem"):
        return jsonify({"error": "URL должен вести на .dem"}), 400

    future = _executor.submit(process_url, url, player)
    try:
        result = future.result(timeout=300)
    except Exception as e:
        traceback.print_exc()
        result = {"error": f"Ошибка загрузки/парсинга: {e}"}

    if "error" not in result:
        save_history({
            "file": url.split("/")[-1],
            "player": result["player"],
            "steamid": session.get("steamid", ""),
            "stats": result["stats"],
            "highlights": result["highlights"],
            "extra": result.get("extra", {}),
        })

    return jsonify(result)


@app.route("/compare", methods=["POST"])
def compare():
    if "demo1" not in request.files or "demo2" not in request.files:
        return jsonify({"error": "Нужны два файла .dem"}), 400
    f1, f2 = request.files["demo1"], request.files["demo2"]
    player = request.form.get("player", "").strip()
    if not player:
        return jsonify({"error": "Укажите ник"}), 400

    try:
        fut1 = _executor.submit(process_upload, f1, player)
        fut2 = _executor.submit(process_upload, f2, player)
        r1 = fut1.result(timeout=300)
        r2 = fut2.result(timeout=300)
    except Exception as e:
        traceback.print_exc()
        return jsonify({"error": f"Ошибка парсинга: {e}"}), 500

    return jsonify({"first": r1, "second": r2})


@app.route("/history")
def history():
    return jsonify(load_history())


@app.route("/compare-last", methods=["POST"])
def compare_last():
    if "demo" not in request.files:
        return jsonify({"error": "Файл не загружен"}), 400
    file = request.files["demo"]
    player = request.form.get("player", "").strip()
    if not player:
        return jsonify({"error": "Укажите ник"}), 400

    hist = load_history(1)
    if not hist:
        return jsonify({"error": "История пуста — сначала сделайте хотя бы один разбор."})

    try:
        current = process_upload(file, player)
    except Exception as e:
        traceback.print_exc()
        return jsonify({"error": f"Ошибка парсинга: {e}"}), 500

    return jsonify({"first": hist[0], "second": current})


@app.route("/yandex_e7db8ca8bae6a129.html")
def yandex_verify():
    return send_from_directory(STATIC_DIR, "yandex_e7db8ca8bae6a129.html")


@app.route("/robots.txt")
def robots():
    return send_from_directory(STATIC_DIR, "robots.txt")


@app.route("/sitemap.xml")
def sitemap():
    return send_from_directory(STATIC_DIR, "sitemap.xml")


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)