import csv
from datetime import date, datetime
from zoneinfo import ZoneInfo
import json
import os
import time
import requests

from argus_core import ArgusCore

DATA_DIR = "data"
WATCHLIST_FILE = os.path.join(DATA_DIR, "watchlist.json")
WATCHLIST_HISTORY_FILE = os.path.join(DATA_DIR, "watchlist_history.csv")
DISCORD_WEBHOOK_URL = (
    os.environ.get("DISCORD_WATCHLIST_WEBHOOK_URL", "").strip()
    or os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
)

PL_TZ = ZoneInfo("Europe/Warsaw")
HISTORY_HEADERS = [
    "ID zadania",
    "Data pomiaru",
    "origin_key",
    "dest_key",
    "Trasa",
    "Data kursu",
    "Godzina odjazdu",
    "Cena (PLN)",
    "Wolne miejsca",
]


def get_pl_now_str() -> str:
    return datetime.now(PL_TZ).strftime("%Y-%m-%d %H:%M:%S")


def send_discord_watch_alerts(messages: list):
    if not DISCORD_WEBHOOK_URL or not messages:
        return
    for chunk in [messages[i:i + 5] for i in range(0, len(messages), 5)]:
        body = "\n\n".join(chunk)
        try:
            requests.post(
                DISCORD_WEBHOOK_URL,
                json={"username": "Argus Snajper 🎯", "content": body},
                timeout=8,
            )
        except Exception as e:
            print(f"⚠️ [WATCHLIST DISCORD] Błąd wysyłki: {e}", flush=True)


def append_history_if_changed(rows_to_add: list):
    if not rows_to_add:
        return
    os.makedirs(DATA_DIR, exist_ok=True)
    file_exists = os.path.isfile(WATCHLIST_HISTORY_FILE)
    with open(WATCHLIST_HISTORY_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=HISTORY_HEADERS)
        if not file_exists:
            writer.writeheader()
        writer.writerows(rows_to_add)


def run_watchlist_scan():
    if not os.path.isfile(WATCHLIST_FILE):
        print("ℹ️ Brak pliku data/watchlist.json — pomijam skan snajpera.", flush=True)
        return

    try:
        with open(WATCHLIST_FILE, "r", encoding="utf-8") as f:
            watchlist = json.load(f)
    except Exception as e:
        print(f"⚠️ Błąd odczytu watchlist.json: {e}", flush=True)
        return

    if not watchlist:
        print("ℹ️ Lista obserwowanych (watchlist.json) jest pusta.", flush=True)
        return

    today = date.today()
    now_str = get_pl_now_str()
    core = ArgusCore(max_capacity=70, data_dir=DATA_DIR)

    # Grupowanie zapytań po (origin_key, dest_key, date), aby 1 zapytanie obsłużyło kilka godzin tego samego dnia
    grouped_queries = {}
    active_items = []

    for item in watchlist:
        try:
            d_kurs = datetime.strptime(item["date"], "%d.%m.%Y").date()
            if d_kurs < today:
                continue  # Automatyczne czyszczenie przeterminowanych kursów
        except Exception:
            pass
        active_items.append(item)
        q_key = (item["origin_key"], item["dest_key"], item["date"])
        grouped_queries.setdefault(q_key, []).append(item)

    if not active_items:
        with open(WATCHLIST_FILE, "w", encoding="utf-8") as f:
            json.dump([], f, ensure_ascii=False, indent=2)
        print("ℹ️ Wszystkie obserwowane kursy już minęły — wyczyszczono listę.", flush=True)
        return

    print(f"🎯 [SNAJPER] Sprawdzanie {len(active_items)} obserwowanych kursów ({len(grouped_queries)} zapytań)...", flush=True)

    alerts = []
    history_rows = []

    for (orig_key, dest_key, date_str), items in grouped_queries.items():
        time.sleep(0.15)
        try:
            there_courses, _ = core.fetch_roundtrip_day(
                orig_key, dest_key, date_str, check_seats=True
            )
        except Exception as e:
            print(f"  ❌ Błąd pobierania {orig_key} -> {dest_key} ({date_str}): {e}", flush=True)
            continue

        by_time = {c.departure_time: c for c in there_courses}

        for item in items:
            target_t = item["time"]
            course = by_time.get(target_t)
            if not course:
                print(f"  ⚠️ Nie znaleziono kursu {orig_key} -> {dest_key} {date_str} o {target_t}", flush=True)
                continue

            old_price = item.get("last_price")
            old_seats = item.get("last_seats")
            new_price = course.price
            new_seats = course.free_seats

            price_changed = (old_price is None) or (abs(new_price - float(old_price)) >= 0.01)
            seats_changed = (old_seats is None) or (new_seats != int(old_seats))

            if price_changed or seats_changed:
                history_rows.append({
                    "ID zadania": item["id"],
                    "Data pomiaru": now_str,
                    "origin_key": orig_key,
                    "dest_key": dest_key,
                    "Trasa": f"{item['origin_name']} -> {item['dest_name']}",
                    "Data kursu": date_str,
                    "Godzina odjazdu": target_t,
                    "Cena (PLN)": f"{new_price:.2f}",
                    "Wolne miejsca": "B/D" if new_seats < 0 else str(new_seats),
                })

            # Logika alertów snajpera
            seat_thresh = int(item.get("seat_threshold", 5))
            max_price = item.get("max_price")

            reasons = []
            if old_price is not None and new_price < float(old_price):
                reasons.append(f"📉 **SPADEK CENY:** ~~{float(old_price):.2f}~~ ➔ **{new_price:.2f} zł**")
            elif max_price is not None and new_price <= float(max_price) and (old_price is None or float(old_price) > float(max_price)):
                reasons.append(f"💰 **OSIĄGNIĘTO PRÓG CENOWY (≤ {float(max_price):.2f} zł):** **{new_price:.2f} zł**")

            if new_seats >= 0 and new_seats <= seat_thresh and (old_seats is None or int(old_seats) > seat_thresh):
                reasons.append(f"⚠️ **KOŃCÓWKA MIEJSC:** zostało tylko **{new_seats} msc.** (próg ≤ {seat_thresh})")

            if old_seats is not None and int(old_seats) == 0 and new_seats > 0:
                reasons.append(f"🎟️ **ZWROT BILETÓW:** kurs znów dostępny (**{new_seats} msc.**)")

            if reasons:
                msg = (
                    f"🎯 **ALERT SNAJPERA** | 📅 `{date_str}` o `{target_t}`\n"
                    f"🚌 **{item['origin_name']}** ➔ **{item['dest_name']}**\n"
                    + "\n".join(reasons)
                    + f"\n💵 Aktualna cena: **{new_price:.2f} zł** | 💺 Wolne miejsca: **{new_seats}**"
                )
                alerts.append(msg)

            item["last_price"] = new_price
            item["last_seats"] = new_seats
            item["last_checked"] = now_str

    append_history_if_changed(history_rows)

    with open(WATCHLIST_FILE, "w", encoding="utf-8") as f:
        json.dump(active_items, f, ensure_ascii=False, indent=2)

    if alerts:
        send_discord_watch_alerts(alerts)
        print(f"  🚀 Wysłano {len(alerts)} alertów snajpera na Discorda!", flush=True)
    else:
        print(f"  ✅ Zaktualizowano {len(active_items)} zadań (brak nowych alertów progowych).", flush=True)


if __name__ == "__main__":
    run_watchlist_scan()
