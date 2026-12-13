from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import glob
import json
import os
import sys
import threading
import time
from typing import Dict, List, Tuple
import requests

# Wymuszenie natychmiastowego wypisywania logów w konsoli (bez buforowania w GitHub Actions)
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

from argus_core import ArgusCore, Departure
from argus_core_lite import ArgusCoreLite

# =====================================================================
#                        KONFIGURACJA SENTINELA
# =====================================================================

PARALLEL_WORKERS = 12
MAX_CAPACITY = 70
SUPER_PROMO_PRICE = 40.00
TARGET_PROMO_PRICE = 70.00

# Filtry antyspamowe dla alertów miejsc na Discordzie:
TICKET_RETURN_HORIZON_DAYS = 14     # Powiadamiaj o odblokowaniu wyprzedanego kursu (0 -> >0) w najbliższych 14 dniach
LOW_SEATS_HORIZON_DAYS = 21         # Powiadamiaj o końcówce miejsc (<=5) w weekend w najbliższych 21 dniach

SCAN_MODE = os.environ.get("SCAN_MODE", "full").lower()  # "full" lub "lite"
DATA_DIR = "data"
HORIZON_FILE = os.path.join(DATA_DIR, "horizon_boundary.txt")
MANIFEST_FILE = os.path.join(DATA_DIR, "manifest.json")
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")

DAYS_PL = ["Pn", "Wt", "Śr", "Cz", "Pt", "Sb", "Nd"]
PL_TZ = ZoneInfo("Europe/Warsaw")

_print_lock = threading.Lock()


def log_live(msg: str):
    """Wypisuje komunikat natychmiast na ekran z wymuszonym flush (bez mieszania linii między wątkami)."""
    with _print_lock:
        print(msg, flush=True)


def get_pl_now() -> datetime:
    return datetime.now(PL_TZ)


# Posortowane relacje: Warszawa -> Wrocław -> Łódź (18 kierunków w CSV)
TARGET_ROUTES = [
    # 1. Warszawa
    ("warszawa", "sanok"),
    ("warszawa", "krosno"),
    ("warszawa", "przemysl"),
    # 2. Wrocław
    ("wroclaw", "sanok"),
    ("wroclaw", "krosno"),
    ("wroclaw", "przemysl"),
    # 3. Łódź
    ("lodz", "sanok"),
    ("lodz", "krosno"),
    ("lodz", "przemysl"),
]

HUB_CITIES = {"warszawa", "wroclaw", "lodz"}


class ArgusSentinel:
    def __init__(self, mode: str = SCAN_MODE):
        self.mode = mode
        if self.mode == "lite":
            self.core = ArgusCoreLite(data_dir=DATA_DIR)
        else:
            self.core = ArgusCore(max_capacity=MAX_CAPACITY, data_dir=DATA_DIR)
        os.makedirs(DATA_DIR, exist_ok=True)

    @staticmethod
    def format_date_with_weekday(date_str: str) -> str:
        """Zwraca datę ze skrótem dnia tygodnia, np. '12.12.2026 (Sb)'."""
        try:
            dt = datetime.strptime(date_str, "%d.%m.%Y")
            return f"{date_str} ({DAYS_PL[dt.weekday()]})"
        except Exception:
            return date_str

    def sanitize_seat_anomalies(
        self,
        courses: List[Departure],
        prev_dict: Dict[Tuple[str, str], dict],
        route_label: str,
    ):
        """
        Chroni bazy CSV oraz alerty przed nagłym przekłamaniem binary search (np. skok z 42 miejsc na 1).
        Skok w górę (np. 1 -> 42) jest zawsze akceptowany.
        """
        now_pl = get_pl_now()
        suppressed = 0

        for c in courses:
            if c.free_seats < 0:
                continue
            prev = prev_dict.get((c.date, c.departure_time))
            if not prev:
                continue

            prev_seats = prev.get("seats", -1)
            prev_price = prev.get("price", 0.0)
            if prev_seats < 0 or c.free_seats >= prev_seats:
                continue

            drop = prev_seats - c.free_seats
            price_increased = (prev_price > 0) and (c.price > prev_price + 0.01)

            if prev_seats >= 12 and drop >= 15 and c.free_seats <= 2 and not price_increased:
                try:
                    course_dt = datetime.strptime(f"{c.date} {c.departure_time}", "%d.%m.%Y %H:%M").replace(tzinfo=PL_TZ)
                    hours_to_dep = (course_dt - now_pl).total_seconds() / 3600.0
                except Exception:
                    hours_to_dep = 999.0

                if hours_to_dep > 18:
                    c.free_seats = prev_seats
                    c.is_sold_out = (prev_seats == 0)
                    suppressed += 1

        if suppressed > 0:
            log_live(f"  🛡️ [OCHRONA CSV] {route_label}: odfiltrowano {suppressed} podejrzanych spadków miejsc (np. 40 -> 1).")

    # =====================================================================
    #                  1. RADAR HORYZONTU SPRZEDAŻY
    # =====================================================================

    def detect_sales_horizon(self, prev_furthest: str = "") -> Tuple[str, int]:
        today = date.today()
        anchor = today + timedelta(days=30)
        if prev_furthest:
            try:
                p_dt = datetime.strptime(prev_furthest, "%d.%m.%Y").date()
                if p_dt >= today:
                    anchor = p_dt
            except ValueError:
                pass

        t_base, r_base = self.core.query_roundtrip_raw(
            self.core.resolve_stop("warszawa")["id"],
            self.core.resolve_stop("warszawa")["name"],
            self.core.resolve_stop("sanok")["id"],
            self.core.resolve_stop("sanok")["name"],
            anchor.strftime("%d.%m.%Y"),
            passengers=1,
        )

        if not t_base and not r_base:
            if prev_furthest:
                try:
                    p_dt = datetime.strptime(prev_furthest, "%d.%m.%Y").date()
                    if p_dt >= today:
                        return prev_furthest, (p_dt - today).days + 1
                except ValueError:
                    pass
            low_days = 1
            high_days = max(1, (anchor - today).days)
        else:
            low_days = (anchor - today).days
            step = 7
            curr_probe = anchor
            while True:
                probe_d = curr_probe + timedelta(days=step)
                t_p, r_p = self.core.query_roundtrip_raw(
                    self.core.resolve_stop("warszawa")["id"],
                    self.core.resolve_stop("warszawa")["name"],
                    self.core.resolve_stop("sanok")["id"],
                    self.core.resolve_stop("sanok")["name"],
                    probe_d.strftime("%d.%m.%Y"),
                    passengers=1,
                )
                time.sleep(0.04)
                if t_p or r_p:
                    curr_probe = probe_d
                    low_days = (curr_probe - today).days
                    step *= 2
                else:
                    high_days = (probe_d - today).days
                    break

        last_valid_day = today + timedelta(days=low_days)
        low, high = low_days, high_days

        while low <= high:
            mid = (low + high) // 2
            d_mid = today + timedelta(days=mid)
            t_m, r_m = self.core.query_roundtrip_raw(
                self.core.resolve_stop("warszawa")["id"],
                self.core.resolve_stop("warszawa")["name"],
                self.core.resolve_stop("sanok")["id"],
                self.core.resolve_stop("sanok")["name"],
                d_mid.strftime("%d.%m.%Y"),
                passengers=1,
            )
            time.sleep(0.02)
            if t_m or r_m:
                last_valid_day = d_mid
                low = mid + 1
            else:
                high = mid - 1

        total_days = max(1, (last_valid_day - today).days + 1)
        return last_valid_day.strftime("%d.%m.%Y"), total_days

    def check_and_notify_horizon(self, new_furthest: str):
        if not new_furthest:
            return

        prev = ""
        if os.path.isfile(HORIZON_FILE):
            try:
                with open(HORIZON_FILE, "r", encoding="utf-8") as f:
                    prev = f.read().strip()
            except Exception:
                pass

        if not prev:
            with open(HORIZON_FILE, "w", encoding="utf-8") as f:
                f.write(new_furthest)
            return

        try:
            d_new = datetime.strptime(new_furthest, "%d.%m.%Y").date()
            d_prev = datetime.strptime(prev, "%d.%m.%Y").date()

            diff_days = (d_new - d_prev).days
            if diff_days >= 3:
                new_label = self.format_date_with_weekday(new_furthest)
                prev_label = self.format_date_with_weekday(prev)
                msg = (
                    f"📢 **NOWA PULA BILETÓW!** @everyone\n"
                    f"📅 Do: **{new_label}** (wcześniej: `{prev_label}`, **+{diff_days} dni**) | https://neobus.pl/"
                )
                self.send_discord_messages([msg])
                with open(HORIZON_FILE, "w", encoding="utf-8") as f:
                    f.write(new_furthest)
            elif d_new > d_prev:
                with open(HORIZON_FILE, "w", encoding="utf-8") as f:
                    f.write(new_furthest)
        except Exception as e:
            log_live(f"[WARN] Błąd sprawdzania horyzontu: {e}")

    # =====================================================================
    #        2. ANALIZA ZMIAN (ZDARZENIA STRUKTURALNE DO GRUPOWANIA)
    # =====================================================================

    def collect_raw_events(
        self,
        current_courses: List[Departure],
        prev_dict: Dict[Tuple[str, str], dict],
        hub_slug: str,
        podkarpacie_slug: str,
    ) -> List[dict]:
        events = []
        today = date.today()

        for c in current_courses:
            prev = prev_dict.get((c.date, c.departure_time))

            is_from_hub = (c.direction == "THERE")
            bus_anchor_time = c.departure_time if is_from_hub else c.arrival_time
            cluster_key = (
                hub_slug.upper(),
                "FROM_HUB" if is_from_hub else "TO_HUB",
                c.date,
                bus_anchor_time,
            )

            base_info = {
                "cluster_key": cluster_key,
                "hub_name": c.origin if is_from_hub else c.destination,
                "sub_city": podkarpacie_slug.capitalize(),
                "sub_stop": c.destination if is_from_hub else c.origin,
                "is_from_hub": is_from_hub,
                "date": c.date,
                "dep": c.departure_time,
                "arr": c.arrival_time,
                "price": c.price,
                "seats": c.free_seats,
            }

            if not prev:
                if c.price <= SUPER_PROMO_PRICE:
                    events.append({
                        **base_info,
                        "event_type": "SUPER_PROMO_NEW",
                        "old_price": None,
                        "old_seats": None,
                    })
                continue

            prev_price = prev.get("price", 0.0)
            prev_seats = prev.get("seats", -1)

            if prev_price > 0 and c.price < prev_price:
                ev_type = "SUPER_PROMO" if c.price <= SUPER_PROMO_PRICE else "PRICE_DROP"
                events.append({
                    **base_info,
                    "event_type": ev_type,
                    "old_price": prev_price,
                    "old_seats": prev_seats,
                })

            if c.free_seats >= 0 and prev_seats >= 0:
                try:
                    course_dt = datetime.strptime(c.date, "%d.%m.%Y").date()
                    days_ahead = (course_dt - today).days
                    weekday = course_dt.weekday()

                    if days_ahead <= LOW_SEATS_HORIZON_DAYS and weekday in [4, 6] and c.free_seats <= 5 and prev_seats > 5:
                        events.append({
                            **base_info,
                            "event_type": "WEEKEND_LOW_SEATS",
                            "old_price": prev_price,
                            "old_seats": prev_seats,
                        })

                    if days_ahead <= TICKET_RETURN_HORIZON_DAYS and prev_seats == 0 and c.free_seats > 0:
                        events.append({
                            **base_info,
                            "event_type": "TICKET_RETURN",
                            "old_price": prev_price,
                            "old_seats": prev_seats,
                        })
                except Exception:
                    pass

        return events

    def format_grouped_alerts(self, raw_events: List[dict]) -> List[str]:
        if not raw_events:
            return []

        grouped = defaultdict(list)
        for ev in raw_events:
            group_id = (ev["event_type"], ev["cluster_key"], round(ev["price"], 2))
            grouped[group_id].append(ev)

        messages = []
        for (ev_type, cluster_key, price), items in grouped.items():
            items.sort(key=lambda x: x["sub_city"])
            first = items[0]
            is_from_hub = first["is_from_hub"]
            hub_name = first["hub_name"]
            date_label = self.format_date_with_weekday(first["date"])

            if ev_type in ("PRICE_DROP", "SUPER_PROMO"):
                old_p = first["old_price"]
                diff = old_p - price
                icon = "🔥" if ev_type == "SUPER_PROMO" else "🟢"
                line1 = f"{icon} **-{diff:.2f} zł** (~~{old_p:.2f}~~ ➔ **{price:.2f} zł**) | 📅 `{date_label}`"
            elif ev_type == "SUPER_PROMO_NEW":
                line1 = f"🔥 **SUPER PROMO: {price:.2f} zł** | 📅 `{date_label}`"
            elif ev_type == "WEEKEND_LOW_SEATS":
                line1 = f"⚠️ **KOŃCÓWKA MIEJSC** (**{price:.2f} zł**) | 📅 `{date_label}`"
            elif ev_type == "TICKET_RETURN":
                line1 = f"🎟️ **ODBLOKOWANO WYPRZEDANY KURS** (**{price:.2f} zł**) | 📅 `{date_label}`"
            else:
                line1 = f"ℹ️ **ZMIANA: {price:.2f} zł** | 📅 `{date_label}`"

            sub_parts = []
            for it in items:
                time_str = it["arr"] if is_from_hub else it["dep"]
                seats_str = f" [{it['seats']} msc.]" if it["seats"] >= 0 else ""
                sub_parts.append(f"**{it['sub_city']}** (`{time_str}`{seats_str})")

            joined_subs = ", ".join(sub_parts)
            if is_from_hub:
                line2 = f"🚌 **{hub_name}** (`{first['dep']}`) ➔ {joined_subs}"
            else:
                line2 = f"🚌 {joined_subs} ➔ **{hub_name}** (`{first['arr']}`)"

            messages.append(f"{line1}\n{line2}")

        return messages

    def send_discord_messages(self, messages: List[str]):
        if not DISCORD_WEBHOOK_URL or not messages:
            return

        batches = []
        current_batch = []
        current_len = 0

        for msg in messages:
            if current_batch and (current_len + len(msg) + 2 > 1900 or len(current_batch) >= 10):
                batches.append("\n\n".join(current_batch))
                current_batch = [msg]
                current_len = len(msg)
            else:
                current_batch.append(msg)
                current_len += len(msg) + 2
        if current_batch:
            batches.append("\n\n".join(current_batch))

        for body in batches:
            for attempt in range(4):
                try:
                    r = requests.post(
                        DISCORD_WEBHOOK_URL,
                        json={"username": "Argus Radar", "content": body},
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
                        log_live(f"  ⚠️ [DISCORD] Kod odpowiedzi {r.status_code}: {r.text}")
                        break
                except Exception as e:
                    log_live(f"  ⚠️ [DISCORD] Błąd wysyłki: {e}")
                    time.sleep(1.0)

    # =====================================================================
    #                     3. ORKIESTRACJA SKANOWANIA
    # =====================================================================

    def scan_route_pair(
        self,
        origin: str,
        dest: str,
        dates: List[str],
    ) -> List[dict]:
        t0 = time.time()
        total_d = len(dates)
        route_tag = f"{origin.upper()} <-> {dest.upper()}"
        log_live(f"  ▶️ [START] {route_tag} ({total_d} dni do sprawdzenia)...")

        csv_there = self.core.get_csv_filename(origin, dest)
        csv_return = self.core.get_csv_filename(dest, origin)

        snap_there = self.core.load_previous_snapshot(csv_there)
        snap_return = self.core.load_previous_snapshot(csv_return)
        combined_prev = {**snap_there, **snap_return}

        collected_there: List[Departure] = []
        collected_return: List[Departure] = []

        for idx, d in enumerate(dates, start=1):
            time.sleep(0.03)
            if self.mode == "lite":
                t_courses, r_courses = self.core.fetch_roundtrip_day(
                    origin, dest, d, prev_snapshot=combined_prev
                )
            else:
                t_courses, r_courses = self.core.fetch_roundtrip_day(
                    origin, dest, d, check_seats=True, prev_snapshot=combined_prev
                )
            collected_there.extend(t_courses)
            collected_return.extend(r_courses)

            if idx == 1 or idx % 10 == 0 or idx == total_d:
                elapsed_r = time.time() - t0
                log_live(
                    f"     ⏳ {route_tag} | Dzień {idx}/{total_d} ({d}) | "
                    f"Pobrano łącznie: {len(collected_there) + len(collected_return)} kursów | {elapsed_r:.1f}s"
                )

        self.sanitize_seat_anomalies(collected_there, snap_there, f"{origin.upper()} -> {dest.upper()}")
        self.sanitize_seat_anomalies(collected_return, snap_return, f"{dest.upper()} -> {origin.upper()}")

        events_there = self.collect_raw_events(collected_there, snap_there, origin, dest)
        events_return = self.collect_raw_events(collected_return, snap_return, origin, dest)

        self.core.save_and_rotate_csv(csv_there, collected_there)
        self.core.save_and_rotate_csv(csv_return, collected_return)

        return events_there + events_return

    def scan_route_pair_with_cache(
        self,
        origin: str,
        dest: str,
        dates: List[str],
        shared_seats_map: Dict[Tuple[str, str, str, str], int],
        is_anchor: bool,
    ) -> List[dict]:
        t0 = time.time()
        total_d = len(dates)
        role_tag = "BAZA/MIEJSCA" if is_anchor else "ODNOGA/CENY"
        route_tag = f"[{role_tag}] {origin.upper()} <-> {dest.upper()}"
        log_live(f"  ▶️ START {route_tag} ({total_d} dni)...")

        csv_there = self.core.get_csv_filename(origin, dest)
        csv_return = self.core.get_csv_filename(dest, origin)

        snap_there = self.core.load_previous_snapshot(csv_there)
        snap_return = self.core.load_previous_snapshot(csv_return)
        combined_prev = {**snap_there, **snap_return}

        collected_there: List[Departure] = []
        collected_return: List[Departure] = []

        step_log = 5 if is_anchor else 15

        for idx, d in enumerate(dates, start=1):
            time.sleep(0.03)
            t_courses, r_courses = self.core.fetch_roundtrip_day(
                origin, dest, d, check_seats=is_anchor, prev_snapshot=combined_prev
            )

            for c in t_courses:
                key = (origin.upper(), "FROM_HUB", c.date, c.departure_time)
                if is_anchor and c.free_seats >= 0:
                    shared_seats_map[key] = c.free_seats
                elif not is_anchor and key in shared_seats_map:
                    c.free_seats = shared_seats_map[key]
                    c.is_sold_out = (c.free_seats == 0)

            for c in r_courses:
                key = (origin.upper(), "TO_HUB", c.date, c.arrival_time)
                if is_anchor and c.free_seats >= 0:
                    shared_seats_map[key] = c.free_seats
                elif not is_anchor and key in shared_seats_map:
                    c.free_seats = shared_seats_map[key]
                    c.is_sold_out = (c.free_seats == 0)

            collected_there.extend(t_courses)
            collected_return.extend(r_courses)

            if idx == 1 or idx % step_log == 0 or idx == total_d:
                elapsed_r = time.time() - t0
                sample_info = ""
                if t_courses:
                    sample_c = t_courses[0]
                    s_txt = f"{sample_c.free_seats} msc." if sample_c.free_seats >= 0 else "B/D"
                    sample_info = f" | np. {sample_c.departure_time}: {sample_c.price:.2f}zł ({s_txt})"
                log_live(
                    f"     ⏳ {route_tag} | Dzień {idx}/{total_d} ({d}) | "
                    f"Kursy: {len(collected_there) + len(collected_return)}{sample_info} | {elapsed_r:.1f}s"
                )

        self.sanitize_seat_anomalies(collected_there, snap_there, f"{origin.upper()} -> {dest.upper()}")
        self.sanitize_seat_anomalies(collected_return, snap_return, f"{dest.upper()} -> {origin.upper()}")

        events_there = self.collect_raw_events(collected_there, snap_there, origin, dest)
        events_return = self.collect_raw_events(collected_return, snap_return, origin, dest)

        self.core.save_and_rotate_csv(csv_there, collected_there)
        self.core.save_and_rotate_csv(csv_return, collected_return)

        return events_there + events_return

    def write_manifest(self, furthest_date: str, total_days: int):
        prev_manifest = {}
        if os.path.isfile(MANIFEST_FILE):
            try:
                with open(MANIFEST_FILE, "r", encoding="utf-8") as f:
                    prev_manifest = json.load(f)
            except Exception:
                prev_manifest = {}

        now_pl = get_pl_now().strftime("%Y-%m-%d %H:%M:%S")
        last_full = now_pl if self.mode == "full" else prev_manifest.get("last_full_at")
        last_lite = now_pl if self.mode == "lite" else prev_manifest.get("last_lite_at")

        active_files = sorted([
            os.path.basename(p) for p in glob.glob(os.path.join(DATA_DIR, "ceny_*.csv"))
        ])
        archive_files = sorted([
            os.path.basename(p) for p in glob.glob(os.path.join(DATA_DIR, "archive", "arch_ceny_*.csv"))
        ])
        manifest = {
            "updated_at": now_pl,
            "timezone": "Europe/Warsaw",
            "last_mode": self.mode,
            "last_full_at": last_full,
            "last_lite_at": last_lite,
            "horizon_date": furthest_date,
            "total_days": total_days,
            "max_capacity": MAX_CAPACITY,
            "active_files": active_files,
            "archive_files": archive_files,
        }
        with open(MANIFEST_FILE, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)

    def run(self):
        start_time = time.time()
        now_ts = get_pl_now().strftime("%Y-%m-%d %H:%M:%S")

        log_live("=" * 65)
        log_live(f"👁️ ARGUS SENTINEL: RADAR Z GRUPOWANIEM PRZESIADEK [TRYB: {self.mode.upper()}]")
        log_live(f"🕒 Czas rozpoczęcia (PL): {now_ts}")
        log_live("=" * 65)

        log_live("\n🔍 [1/3] Sprawdzanie aktywnego horyzontu sprzedaży...")
        prev_h = ""
        if os.path.isfile(HORIZON_FILE):
            try:
                with open(HORIZON_FILE, "r", encoding="utf-8") as f:
                    prev_h = f.read().strip()
            except Exception:
                pass

        furthest_date, total_days = self.detect_sales_horizon(prev_h)
        log_live(f"✅ Horyzont: {furthest_date} ({total_days} dni w kalendarzu)")
        self.check_and_notify_horizon(furthest_date)

        dates_to_scan = [
            (date.today() + timedelta(days=i)).strftime("%d.%m.%Y")
            for i in range(total_days)
        ]

        log_live(f"\n📡 [2/3] Skanowanie {len(TARGET_ROUTES)} relacji (18 plików CSV)...")

        anchor_routes = [r for r in TARGET_ROUTES if r[1] == "sanok"]
        branch_routes = [r for r in TARGET_ROUTES if r[1] != "sanok"]
        shared_seats_map: Dict[Tuple[str, str, str, str], int] = {}

        all_raw_events = []

        if self.mode == "full":
            log_live("🔹 Etap 2A: Skanowanie bazowych relacji (Sanok) z pomiarem wolnych foteli...")
            with ThreadPoolExecutor(max_workers=PARALLEL_WORKERS) as executor:
                futures = {
                    executor.submit(self.scan_route_pair_with_cache, orig, dst, dates_to_scan, shared_seats_map, True): (orig, dst)
                    for orig, dst in anchor_routes
                }
                for fut in as_completed(futures):
                    orig, dst = futures[fut]
                    try:
                        route_events = fut.result()
                        all_raw_events.extend(route_events)
                        log_live(f"  ✅ [BAZA GOTOWA] {orig.upper()} <-> {dst.upper()} (Wykryte zmiany: {len(route_events)})")
                    except Exception as e:
                        log_live(f"  ❌ Błąd skanowania {orig} <-> {dst}: {e}")

            log_live(f"\n🔹 Etap 2B: Skanowanie odnóg przesiadkowych (Krosno/Przemyśl) — zapamiętano {len(shared_seats_map)} fal miejsc...")
            with ThreadPoolExecutor(max_workers=PARALLEL_WORKERS) as executor:
                futures = {
                    executor.submit(self.scan_route_pair_with_cache, orig, dst, dates_to_scan, shared_seats_map, False): (orig, dst)
                    for orig, dst in branch_routes
                }
                for fut in as_completed(futures):
                    orig, dst = futures[fut]
                    try:
                        route_events = fut.result()
                        all_raw_events.extend(route_events)
                        log_live(f"  ✅ [ODNOGA GOTOWA] {orig.upper()} <-> {dst.upper()} (Wykryte zmiany: {len(route_events)})")
                    except Exception as e:
                        log_live(f"  ❌ Błąd skanowania {orig} <-> {dst}: {e}")
        else:
            with ThreadPoolExecutor(max_workers=PARALLEL_WORKERS) as executor:
                futures = {
                    executor.submit(self.scan_route_pair, orig, dst, dates_to_scan): (orig, dst)
                    for orig, dst in TARGET_ROUTES
                }
                for fut in as_completed(futures):
                    orig, dst = futures[fut]
                    try:
                        route_events = fut.result()
                        all_raw_events.extend(route_events)
                        log_live(f"  ✅ [GOTOWE] {orig.upper()} <-> {dst.upper()} (Wykryte zmiany: {len(route_events)})")
                    except Exception as e:
                        log_live(f"  ❌ Błąd skanowania {orig} <-> {dst}: {e}")

        self.write_manifest(furthest_date, total_days)

        grouped_messages = self.format_grouped_alerts(all_raw_events)

        log_live(
            f"\n📢 [3/3] Podsumowanie: {len(all_raw_events)} zmian cząstkowych "
            f"skonsolidowano do {len(grouped_messages)} powiadomień Discord."
        )
        if grouped_messages:
            self.send_discord_messages(grouped_messages)
            log_live("  🚀 Skonsolidowane alerty zostały wysłane na Discorda!")
        else:
            log_live("  ℹ️ Brak nowych zdarzeń alertowych w tym cyklu.")

        elapsed = time.time() - start_time
        log_live("\n" + "=" * 65)
        log_live(f"⏱️ CAŁOŚĆ WYKONANA W CZASIE: {elapsed:.2f} s")
        log_live("=" * 65)


if __name__ == "__main__":
    sentinel = ArgusSentinel()
    sentinel.run()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)
