import os
import json
import sqlite3
import traceback
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from flask import Flask, request, jsonify, render_template, send_from_directory
from awpy import Demo

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 500 * 1024 * 1024  # 500 МБ

BASE_DIR = os.path.dirname(__file__)
DB_PATH = os.path.join(BASE_DIR, "history.db")
STATIC_DIR = os.path.join(BASE_DIR, "static")

# Очередь: не более 2 одновременных парсингов
_executor = ThreadPoolExecutor(max_workers=2)
_db_lock = threading.Lock()


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                file TEXT,
                player TEXT,
                stats TEXT,
                highlights TEXT,
                extra TEXT
            )
        """)
        conn.commit()


def save_history(entry):
    with _db_lock, sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO history (file, player, stats, highlights, extra) VALUES (?, ?, ?, ?, ?)",
            (
                entry.get("file", ""),
                entry.get("player", ""),
                json.dumps(entry.get("stats", {}), ensure_ascii=False),
                json.dumps(entry.get("highlights", []), ensure_ascii=False),
                json.dumps(entry.get("extra", {}), ensure_ascii=False),
            ),
        )
        conn.commit()


def load_history(limit=20):
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, created_at, file, player, stats, highlights, extra FROM history ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    result = []
    for r in rows:
        result.append({
            "id": r["id"],
            "created_at": r["created_at"],
            "file": r["file"],
            "player": r["player"],
            "stats": json.loads(r["stats"] or "{}"),
            "highlights": json.loads(r["highlights"] or "[]"),
            "extra": json.loads(r["extra"] or "{}"),
        })
    result.reverse()
    return result


def round_for_tick(tick, rounds):
    for r in rounds:
        start, end = r["start_tick"], r["end_tick"]
        if start is not None and end is not None and start <= tick <= end:
            return r["round_num"]
    return None


def analyze_demo(dem_path: str, player_name: str):
    demo = Demo(dem_path)
    stats = demo.stats
    me = stats.filter(stats["name"] == player_name)

    if me.is_empty():
        return {
            "error": f"Игрок '{player_name}' не найден",
            "available": stats["name"].to_list(),
        }

    row = me.row(0, named=True)
    kills = row["kills"]
    deaths = row["deaths"]
    adr = row["adr"]
    kast = row["kast"]

    kills_df = demo.kills
    rounds_df = demo.rounds
    rounds_list = list(rounds_df.iter_rows(named=True))

    my_kills = list(kills_df.filter(kills_df["attacker_name"] == player_name).iter_rows(named=True))
    my_deaths = list(kills_df.filter(kills_df["victim_name"] == player_name).iter_rows(named=True))

    # Хайлайты и счётчики убийств по раундам
    round_kill_counts = {}
    for k in my_kills:
        rn = round_for_tick(k["tick"], rounds_list)
        if rn is not None:
            round_kill_counts[rn] = round_kill_counts.get(rn, 0) + 1

    highlights = sorted([rn for rn, cnt in round_kill_counts.items() if cnt >= 2])

    # Смерти без убийств
    death_rounds = set()
    for d in my_deaths:
        rn = round_for_tick(d["tick"], rounds_list)
        if rn is not None:
            death_rounds.add(rn)
    kill_rounds = set(round_kill_counts.keys())
    bad_rounds = death_rounds - kill_rounds

    # HS%
    hs_count = sum(1 for k in my_kills if k.get("headshot"))
    hs_pct = round(100.0 * hs_count / max(len(my_kills), 1), 1)

    # Клатчи: убийства в раундах, где игрок остался один
    # Упрощённо считаем клатчами раунды с 1, 2, 3 убийствами, где игрок выжил
    clutches = {"1v1": 0, "1v2": 0, "1v3": 0, "1vX": 0}
    for rn in highlights:
        cnt = round_kill_counts[rn]
        if rn not in death_rounds:
            if cnt == 1:
                clutches["1v1"] += 1
            elif cnt == 2:
                clutches["1v2"] += 1
            elif cnt == 3:
                clutches["1v3"] += 1
            else:
                clutches["1vX"] += 1

    # Opening kills: первое убийство раунда
    opening_kills = 0
    for r in rounds_list:
        rn = r["round_num"]
        r_kills = [k for k in kills_df.filter(kills_df["attacker_name"] == player_name).iter_rows(named=True)
                   if round_for_tick(k["tick"], rounds_list) == rn]
        if r_kills:
            opening_kills += 1

    # Trade kills (упрощённо: убийство в том же раунде после смерти тиммейта)
    trade_kills = 0
    for k in my_kills:
        if k.get("is_trade"):
            trade_kills += 1

    # Лучшее оружие
    weapons = Counter(k["weapon"] for k in my_kills if k.get("weapon"))
    best_weapon = weapons.most_common(1)[0] if weapons else ("—", 0)

    # Разбивка по картам (если есть)
    maps = {}
    try:
        map_names = demo.header.get("map_name") if hasattr(demo, "header") else None
    except Exception:
        map_names = None

    # Рейтинг 0–100
    score = 0
    score += min(100, max(0, (kills / max(deaths, 1)) * 30))
    score += min(100, max(0, adr * 0.4))
    score += min(100, max(0, kast * 0.3))
    score = round(min(100, score))

    # Лучший раунд
    best_round = None
    if round_kill_counts:
        best_rn = max(round_kill_counts, key=round_kill_counts.get)
        best_round = {"round": best_rn, "kills": round_kill_counts[best_rn]}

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

    return {
        "player": player_name,
        "stats": {
            "kills": kills,
            "deaths": deaths,
            "adr": round(adr, 1),
            "kast": round(kast, 1),
            "kd": round(kills / max(deaths, 1), 2),
            "hs_pct": hs_pct,
            "score": score,
        },
        "extra": {
            "clutches": clutches,
            "opening_kills": opening_kills,
            "trade_kills": trade_kills,
            "best_weapon": {"name": best_weapon[0], "kills": best_weapon[1]},
            "best_round": best_round,
            "bad_rounds_count": len(bad_rounds),
        },
        "advice": advice,
        "highlights": [{"round": rn, "kills": round_kill_counts[rn]} for rn in highlights],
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


@app.route("/")
def index():
    return render_template("index.html")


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
        result = future.result(timeout=120)
    except Exception as e:
        traceback.print_exc()
        result = {"error": f"Ошибка парсинга: {e}"}

    if "error" not in result:
        save_history({
            "file": file.filename,
            "player": result["player"],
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
        r1 = fut1.result(timeout=120)
        r2 = fut2.result(timeout=120)
    except Exception as e:
        traceback.print_exc()
        return jsonify({"error": f"Ошибка парсинга: {e}"}), 500

    return jsonify({"first": r1, "second": r2})


@app.route("/history")
def history():
    return jsonify(load_history())


@app.route("/compare-last", methods=["POST"])
def compare_last():
    """Сравнить текущую демку с последней из истории."""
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

    prev = hist[0]
    return jsonify({"first": prev, "second": current})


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