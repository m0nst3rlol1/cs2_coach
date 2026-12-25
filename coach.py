from awpy import Demo
import sys

def analyze_demo(dem_path: str, player_name: str):
    demo = Demo(dem_path)

    # 1. Базовая статистика игрока
    stats = demo.stats
    me = stats.filter(stats["name"] == player_name)

    if me.is_empty():
        print(f"Игрок '{player_name}' не найден. Доступные: {stats['name'].to_list()}")
        return

    row = me.row(0, named=True)
    kills = row["kills"]
    deaths = row["deaths"]
    adr = row["adr"]
    kast = row["kast"]

    print(f"=== {player_name} ===")
    print(f"Kills: {kills} | Deaths: {deaths} | ADR: {adr:.1f} | KAST: {kast:.1f}%\n")

    # 2. Правила: что тренировать
    advice = []

    if kast < 70:
        advice.append("KAST ниже 70% — тренируй выживаемость: не умирай в одиночку, играй на trade.")
    if adr < 70:
        advice.append("ADR ниже 70 — тренируй урон: чаще участвуй в раундах, не прячься.")
    if kills / max(deaths, 1) < 1.0:
        advice.append("K/D ниже 1.0 — тренируй дуэли и пик-тайминг.")

    # 3. Мультикиллы (хайлайты) — исправленная логика
    kills_df = demo.kills
    rounds_df = demo.rounds

    my_kills = kills_df.filter(kills_df["attacker_name"] == player_name)

    # Сопоставление каждого убийства с номером раунда по диапазону тиков
    round_kill_counts = {}
    for kill in my_kills.iter_rows(named=True):
        kill_tick = kill["tick"]
        for r in rounds_df.iter_rows(named=True):
            start = r["start_tick"]
            end = r["end_tick"]
            if start is not None and end is not None:
                if start <= kill_tick <= end:
                    rn = r["round_num"]
                    round_kill_counts[rn] = round_kill_counts.get(rn, 0) + 1
                    break

    highlights = sorted([rn for rn, cnt in round_kill_counts.items() if cnt >= 2])

    if not highlights:
        advice.append("Мультикиллов нет — тренируй уверенность в дуэлях и второй фраг.")
    else:
        print(f"Мультикиллы (2+ убийства в раунде): {len(highlights)} раундов")
        for rn in highlights:
            print(f"  Раунд {rn}: {round_kill_counts[rn]} убийств")

    # 4. Смерти без убийств (провальные раунды)
    deaths_df = kills_df.filter(kills_df["victim_name"] == player_name)
    death_rounds = set()
    for death in deaths_df.iter_rows(named=True):
        death_tick = death["tick"]
        for r in rounds_df.iter_rows(named=True):
            start = r["start_tick"]
            end = r["end_tick"]
            if start is not None and end is not None:
                if start <= death_tick <= end:
                    death_rounds.add(r["round_num"])
                    break

    kill_rounds = set(round_kill_counts.keys())
    bad_rounds = death_rounds - kill_rounds

    if len(bad_rounds) > 0:
        advice.append(f"Раундов со смертью без убийства: {len(bad_rounds)} — тренируй позиционирование и пик-тайминг.")

    # 5. Вывод рекомендаций
    print("\n=== Что тренировать ===")
    if advice:
        for a in advice:
            print(f"• {a}")
    else:
        print("• Базовые метрики в норме. Смотри хайлайты для разбора конкретных ситуаций.")


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("Использование: python coach.py <путь_к_демке.dem> <ваш_ник>")
        sys.exit(1)
    analyze_demo(sys.argv[1], sys.argv[2])