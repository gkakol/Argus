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
WATCHLIST_STATUS_FILE = os.path.join(DATA_DIR, "watchlist_status.json")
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


def get_pl_now() -> datetime:
    return datetime.now(PL_TZ)


def get_pl_now_str() -> str:
    return get_pl_now().strftime("%Y-%m-%d %H:%M:%S")


def is_suspicious_seat_drop(prev_seats, new_seats: int, date_str: str, dep_time: str, price_increased: bool) -> bool:
    """
    Zwraca True, jeśli spadek liczby miejsc wygląda na błąd wyszukiwania binarnego
    (np. z ~40 miejsc nagle na 1 miejsce bez zmiany ceny i daleko przed odjazdem).
    Skok w górę (np. 1 -> 40) jest zawsze akceptowany.
    """
    if prev_seats is None or int(prev_seats) < 0 or new_seats < 0:
        return False
    prev_s = int(prev_seats)
    if new_seats >= prev_s:
        return False

    drop = prev_s - new_seats
    # Jeśli było >= 12 miejsc, spadło o >= 15 i wylądowało na 0..2 bez wzrostu ceny
    if prev_s >= 12 and drop >= 15 and new_seats <= 2 and not price_increased:
        try:
            course_dt = datetime.strptime(f"{date_str} {dep_time}", "%d.%m.%Y %H:%M").replace(tzinfo=PL_TZ)
            hours_to_dep = (course_dt - get_pl_now()).total_seconds() / 3600.0
            if hours_to_dep > 18:
                return True
        except Exception:
            return True
    return False


def write_status_file(now_str: str, checked_count: int, alerts_count: int):
    os.makedirs(DATA_DIR, exist_ok=True)
    status = {
        "last_scan_pl": now_str,
        "timezone": "Europe/Warsaw",
        "active_tasks": checked_count,
        "alerts_sent": alerts_count,
    }
    with open(WATCHLIST_STATUS_FILE, "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=2)


def send_discord_watch_alerts(messages: list):
    if not DISCORD_WEBHOOK_URL or not messages:
        return
    for chunk in [messages[i:i + 5] for i in range(0, len(messages), 5)]:
        body = "\n\n".join(chunk)
        for attempt in range(4):
            try:
                r = requests.post(
                    DISCORD_WEBHOOK_URL,
                    json={"username": "Argus Snajper 🎯", "content": body},
                    timeout=10,
                )
                if r.status_code in (200, 204):
                    time.sleep(0.6)
                    break
                elif r.status_code == 429:
                    retry_after = 1.5
                    try:
                        retry_after = float(r.json().get("retry_after", 1.5)) + 0.25
                    except Exception:
                        pass
                    time.sleep(retry_after)
                else:
                    print(f"⚠️ [WATCHLIST DISCORD] Kod odpowiedzi {r.status_code}: {r.text}", flush=True)
                    break
            except Exception as e:
                print(f"⚠️ [WATCHLIST DISCORD] Błąd wysyłki: {e}", flush=True)
                time.sleep(1.0)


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


def resolve_stop_params(core: ArgusCore, stop_id: str, stop_key: str, stop_name: str) -> tuple:
    if stop_id and stop_name:
        return str(stop_id), stop_name
    st = core.resolve_stop(stop_key)
    return st["id"], st["name"]


def query_custom_day_with_seats(
    core: ArgusCore,
    orig_id: str,
    orig_name: str,
    dest_id: str,
    dest_name: str,
    date_str: str,
    target_hours: set,
) -> dict:
    """
    Pobiera ceny i dokładną liczbę miejsc dla wybranych godzin.
    Jeśli w trakcie binary search wystąpi błąd sieci (t_m is None),
    zwraca seats = -1 (odczyt niepewny), aby nie zapisać fałszywego '1'.
    """
    there_base, _ = core.query_roundtrip_raw(
        orig_id, orig_name, dest_id, dest_name, date_str, passengers=1
    )
    if not there_base:
        return {}

    result = {}
    for dep, info in there_base.items():
        if dep not in target_hours:
            continue

        low, high, best = 1, core.max_capacity, 1
        aborted = False
        while low <= high:
            mid = (low + high) // 2
            t_m, _ = core.query_roundtrip_raw(
                orig_id, orig_name, dest_id, dest_name, date_str, passengers=mid
            )
            if t_m is None:
                aborted = True
                break
            if dep in t_m:
                best = mid
                low = mid + 1
            else:
                high = mid - 1

        # Dodatkowa weryfikacja, jeśli binary search wskazał 1 miejsce (sprawdzamy dla 2 pasażerów)
        if not aborted and best == 1:
            t_check2, _ = core.query_roundtrip_raw(
                orig_id, orig_name, dest_id, dest_name, date_str, passengers=2
            )
            if t_check2 is None:
                aborted = True
            elif dep in t_check2:
                # Skoro dla 2 pasażerów kurs nadal istnieje, wcześniejsze '1' było błędem API
                aborted = True

        result[dep] = {
            "price": info["price"],
            "seats": -1 if aborted else best,
        }
    return result


def run_watchlist_scan():
    now_str = get_pl_now_str()

    if not os.path.isfile(WATCHLIST_FILE):
        print("ℹ️ Brak pliku data/watchlist.json — pomijam skan snajpera.", flush=True)
        write_status_file(now_str, 0, 0)
        return

    try:
        with open(WATCHLIST_FILE, "r", encoding="utf-8") as f:
            raw_data = json.load(f)
            watchlist = raw_data if isinstance(raw_data, list) else raw_data.get("targets", [])
    except Exception as e:
        print(f"⚠️ Błąd odczytu watchlist.json: {e}", flush=True)
        return

    if not watchlist:
        print("ℹ️ Lista obserwowanych (watchlist.json) jest pusta.", flush=True)
        write_status_file(now_str, 0, 0)
        return

    today = date.today()
    core = ArgusCore(max_capacity=70, data_dir=DATA_DIR)

    grouped_queries = {}
    active_items = []

    for item in watchlist:
        try:
            d_kurs = datetime.strptime(item["date"], "%d.%m.%Y").date()
            if d_kurs < today:
                continue
        except Exception:
            pass
        active_items.append(item)
        orig_id, orig_name = resolve_stop_params(core, item.get("origin_id"), item.get("origin_key", ""), item.get("origin_name", ""))
        dest_id, dest_name = resolve_stop_params(core, item.get("dest_id"), item.get("dest_key", ""), item.get("dest_name", ""))
        q_key = (orig_id, orig_name, dest_id, dest_name, item["date"])
        grouped_queries.setdefault(q_key, []).append(item)

    if not active_items:
        with open(WATCHLIST_FILE, "w", encoding="utf-8") as f:
            json.dump([], f, ensure_ascii=False, indent=2)
        write_status_file(now_str, 0, 0)
        print("ℹ️ Wszystkie obserwowane kursy już minęły — wyczyszczono listę.", flush=True)
        return

    print(f"🎯 [SNAJPER] Sprawdzanie {len(active_items)} obserwowanych kursów ({len(grouped_queries)} zapytań)...", flush=True)

    alerts = []
    history_rows = []

    for (orig_id, orig_name, dest_id, dest_name, date_str), items in grouped_queries.items():
        time.sleep(0.15)
        target_hours = {it["time"] for it in items}
        try:
            courses_map = query_custom_day_with_seats(
                core, orig_id, orig_name, dest_id, dest_name, date_str, target_hours
            )
        except Exception as e:
            print(f"  ❌ Błąd pobierania {orig_name} -> {dest_name} ({date_str}): {e}", flush=True)
            continue

        for item in items:
            target_t = item["time"]
            course = courses_map.get(target_t)
            if not course:
                print(f"  ⚠️ Nie znaleziono kursu {orig_name} -> {dest_name} {date_str} o {target_t}", flush=True)
                continue

            old_price = item.get("last_price")
            old_seats = item.get("last_seats")
            new_price = course["price"]
            raw_seats = course["seats"]

            price_increased = (old_price is not None) and (new_price > float(old_price) + 0.01)

            # Zabezpieczenie przed fałszywym spadkiem miejsc (np. 45 -> 1)
            if raw_seats < 0 or is_suspicious_seat_drop(old_seats, raw_seats, date_str, target_t, price_increased):
                if raw_seats >= 0:
                    print(
                        f"  🛡️ [OCHRONA CSV] Odrzucono podejrzany spadek miejsc dla {orig_name} -> {dest_name} "
                        f"({date_str} {target_t}): {old_seats} -> {raw_seats} msc. Zachowuję {old_seats}.",
                        flush=True,
                    )
                effective_seats = int(old_seats) if (old_seats is not None and int(old_seats) >= 0) else -1
            else:
                effective_seats = raw_seats

            price_changed = (old_price is None) or (abs(new_price - float(old_price)) >= 0.01)
            seats_changed = (effective_seats >= 0) and (old_seats is None or effective_seats != int(old_seats))

            if price_changed or seats_changed:
                history_rows.append({
                    "ID zadania": item["id"],
                    "Data pomiaru": now_str,
                    "origin_key": item.get("origin_key", orig_id),
                    "dest_key": item.get("dest_key", dest_id),
                    "Trasa": f"{orig_name} -> {dest_name}",
                    "Data kursu": date_str,
                    "Godzina odjazdu": target_t,
                    "Cena (PLN)": f"{new_price:.2f}",
                    "Wolne miejsca": "B/D" if effective_seats < 0 else str(effective_seats),
                })

            seat_thresh = int(item.get("seat_threshold", 5))
            max_price = item.get("max_price")

            reasons = []
            if old_price is not None and new_price < float(old_price):
                reasons.append(f"📉 **SPADEK CENY:** ~~{float(old_price):.2f}~~ ➔ **{new_price:.2f} zł**")
            elif max_price is not None and new_price <= float(max_price) and (old_price is None or float(old_price) > float(max_price)):
                reasons.append(f"💰 **OSIĄGNIĘTO PRÓG CENOWY (≤ {float(max_price):.2f} zł):** **{new_price:.2f} zł**")

            if effective_seats >= 0 and effective_seats <= seat_thresh and (old_seats is None or int(old_seats) > seat_thresh):
                reasons.append(f"⚠️ **KOŃCÓWKA MIEJSC:** zostało tylko **{effective_seats} msc.** (próg ≤ {seat_thresh})")

            if old_seats is not None and int(old_seats) == 0 and effective_seats > 0:
                reasons.append(f"🎟️ **ZWROT BILETÓW:** kurs znów dostępny (**{effective_seats} msc.**)")

            if reasons:
                seats_label = f"**{effective_seats}**" if effective_seats >= 0 else "`B/D`"
                msg = (
                    f"🎯 **ALERT SNAJPERA** | 📅 `{date_str}` o `{target_t}`\n"
                    f"🚌 **{orig_name}** ➔ **{dest_name}**\n"
                    + "\n".join(reasons)
                    + f"\n💵 Aktualna cena: **{new_price:.2f} zł** | 💺 Wolne miejsca: {seats_label}"
                )
                alerts.append(msg)

            item["last_price"] = new_price
            if effective_seats >= 0:
                item["last_seats"] = effective_seats
            item["last_checked"] = now_str

    append_history_if_changed(history_rows)

    with open(WATCHLIST_FILE, "w", encoding="utf-8") as f:
        json.dump(active_items, f, ensure_ascii=False, indent=2)

    write_status_file(now_str, len(active_items), len(alerts))

    if alerts:
        send_discord_watch_alerts(alerts)
        print(f"  🚀 Wysłano {len(alerts)} alertów snajpera na Discorda!", flush=True)
    else:
        print(f"  ✅ Zaktualizowano {len(active_items)} zadań (brak nowych alertów progowych).", flush=True)


if __name__ == "__main__":
    run_watchlist_scan()
