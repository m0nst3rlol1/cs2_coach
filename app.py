import os
import traceback
from flask import Flask, request, jsonify, render_template
from awpy import Demo
import tempfile

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 500 * 1024 * 1024  # 500 МБ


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

    advice = []

    if kast < 70:
        advice.append(
            "KAST ниже 70% — тренируй выживаемость: не умирай в одиночку, играй на trade."
        )
    if adr < 70:
        advice.append("ADR ниже 70 — тренируй урон: чаще участвуй в раундах, не прячься.")
    if kills / max(deaths, 1) < 1.0:
        advice.append("K/D ниже 1.0 — тренируй дуэли и пик-тайминг.")

    kills_df = demo.kills
    rounds_df = demo.rounds

    my_kills = kills_df.filter(kills_df["attacker_name"] == player_name)

    round_kill_counts = {}
    for kill in my_kills.iter_rows(named=True):
        kill_tick = kill["tick"]
        for r in rounds_df.iter_rows(named=True):
            start = r["start_tick"]
            end = r["end_tick"]
            if start is not None and end is not None and start <= kill_tick <= end:
                rn = r["round_num"]
                round_kill_counts[rn] = round_kill_counts.get(rn, 0) + 1
                break

    highlights = sorted([rn for rn, cnt in round_kill_counts.items() if cnt >= 2])

    if not highlights:
        advice.append("Мультикиллов нет — тренируй уверенность в дуэлях и второй фраг.")

    deaths_df = kills_df.filter(kills_df["victim_name"] == player_name)
    death_rounds = set()
    for death in deaths_df.iter_rows(named=True):
        death_tick = death["tick"]
        for r in rounds_df.iter_rows(named=True):
            start = r["start_tick"]
            end = r["end_tick"]
            if start is not None and end is not None and start <= death_tick <= end:
                death_rounds.add(r["round_num"])
                break

    kill_rounds = set(round_kill_counts.keys())
    bad_rounds = death_rounds - kill_rounds
    if bad_rounds:
        advice.append(
            f"Раундов со смертью без убийства: {len(bad_rounds)} — тренируй позиционирование и пик-тайминг."
        )

    return {
        "player": player_name,
        "stats": {
            "kills": kills,
            "deaths": deaths,
            "adr": round(adr, 1),
            "kast": round(kast, 1),
            "kd": round(kills / max(deaths, 1), 2),
        },
        "advice": advice,
        "highlights": [
            {"round": rn, "kills": round_kill_counts[rn]} for rn in highlights
        ],
        "bad_rounds_count": len(bad_rounds),
    }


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

    with tempfile.NamedTemporaryFile(delete=False, suffix=".dem") as tmp:
        file.save(tmp.name)
        tmp_path = tmp.name

    try:
        result = analyze_demo(tmp_path, player)
    except Exception as e:
        traceback.print_exc()
        result = {"error": f"Ошибка парсинга: {e}"}
    finally:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass

    return jsonify(result)


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 5000)),
        debug=True,
    )