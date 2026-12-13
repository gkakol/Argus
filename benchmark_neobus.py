import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
import requests

GATEWAY_ENDPOINT = "https://neobus.pl/"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:154.0) Gecko/20100101 Firefox/154.0",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "pl,en-US;q=0.9,en;q=0.8",
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    "X-Requested-With": "XMLHttpRequest",
    "Origin": "https://neobus.pl",
    "Referer": "https://neobus.pl/",
}

def make_payload(day_offset: int) -> dict:
    d_str = (date.today() + timedelta(days=day_offset)).strftime("%d.%m.%Y")
    return {
        "ajax": "true",
        "dataType": "json",
        "module": "neotickets",
        "step": "1",
        "ticket_type": "normal",
        "initial_stop": "75",
        "final_stop": "17",
        "passengers": "1",
        "date_there": d_str,
        "date_return": d_str,
        "initial_stop_name": "WARSZAWA Dw. Zach. st.7",
        "final_stop_name": "SANOK D.A. Lipińskiego",
    }

def single_req(session: requests.Session, day_offset: int, timeout: float = 5.0):
    t0 = time.time()
    try:
        r = session.post(GATEWAY_ENDPOINT, data=make_payload(day_offset), headers=HEADERS, timeout=timeout)
        dt = time.time() - t0
        if r.status_code != 200:
            return False, dt, f"HTTP_{r.status_code}"
        raw = r.json()
        content = raw.get("neotickets", raw) if isinstance(raw, dict) else raw
        data = json.loads(content) if isinstance(content, str) else content
        ga4 = data.get("ga4_data") if isinstance(data, dict) else None
        count = len(ga4[0].get("items", [])) if isinstance(ga4, list) and ga4 else 0
        return True, dt, f"OK(kursów={count})"
    except requests.exceptions.Timeout:
        return False, time.time() - t0, "TIMEOUT"
    except Exception as e:
        return False, time.time() - t0, type(e).__name__

def run_test(name: str, fn):
    print(f"\n--- {name} ---", flush=True)
    t0 = time.time()
    ok, fail, details = fn()
    total_t = time.time() - t0
    print(f"Wynik: OK={ok}/{ok+fail} | Łączny czas: {total_t:.2f}s | Szczegóły: {details}", flush=True)

# TEST 1: 1 wspólna sesja (z GET /) - 15 zapytań sekwencyjnie (pauza 0.1s)
def test_1_shared_cookie_seq():
    s = requests.Session()
    s.get(GATEWAY_ENDPOINT, headers=HEADERS, timeout=10)
    ok = fail = 0
    log = []
    for i in range(1, 16):
        res, dt, info = single_req(s, i)
        if res: ok += 1
        else: fail += 1
        log.append(f"d{i}:{info}({dt:.2f}s)")
        time.sleep(0.1)
    return ok, fail, ", ".join(log)

# TEST 2: Bez GET / (czysty requests.post bez ciasteczek) - 15 zapytań sekwencyjnie
def test_2_stateless_seq():
    ok = fail = 0
    log = []
    for i in range(16, 31):
        s = requests.Session()
        res, dt, info = single_req(s, i)
        if res: ok += 1
        else: fail += 1
        log.append(f"d{i}:{info}({dt:.2f}s)")
        time.sleep(0.1)
    return ok, fail, ", ".join(log)

# TEST 3: 4 osobne sesje (każdy wątek ma swoje własne GET /) - 20 zapytań równolegle
def test_3_separate_sessions_parallel():
    sessions = []
    for _ in range(4):
        s = requests.Session()
        try:
            s.get(GATEWAY_ENDPOINT, headers=HEADERS, timeout=10)
        except Exception:
            pass
        sessions.append(s)
        time.sleep(0.4)

    ok = fail = 0
    log = []
    def worker(idx):
        s = sessions[idx % 4]
        return single_req(s, 31 + idx)

    with ThreadPoolExecutor(max_workers=4) as ex:
        for i, (res, dt, info) in enumerate(ex.map(worker, range(20))):
            if res: ok += 1
            else: fail += 1
            log.append(f"#{i+1}:{info}({dt:.2f}s)")
    return ok, fail, ", ".join(log)

# TEST 4: 4 wątki BEZ ciasteczek (stateless POST) - 20 zapytań równolegle
def test_4_stateless_parallel():
    ok = fail = 0
    log = []
    def worker(idx):
        s = requests.Session()
        return single_req(s, 51 + idx)

    with ThreadPoolExecutor(max_workers=4) as ex:
        for i, (res, dt, info) in enumerate(ex.map(worker, range(20))):
            if res: ok += 1
            else: fail += 1
            log.append(f"#{i+1}:{info}({dt:.2f}s)")
    return ok, fail, ", ".join(log)

if __name__ == "__main__":
    print("=== NEOBUS BENCHMARK DIAGNOSTYCZNY (TRWA OK. 30-45 SEKUND) ===", flush=True)
    run_test("TEST 1: 1 sesja z GET / (sekwencyjnie, 15 req)", test_1_shared_cookie_seq)
    time.sleep(2)
    run_test("TEST 2: Bez ciasteczek / brak GET / (sekwencyjnie, 15 req)", test_2_stateless_seq)
    time.sleep(2)
    run_test("TEST 3: 4 osobne sesje z własnym GET / (równolegle, 20 req)", test_3_separate_sessions_parallel)
    time.sleep(2)
    run_test("TEST 4: 4 wątki bez ciasteczek (równolegle, 20 req)", test_4_stateless_parallel)
    print("\n=== KONIEC TESTU ===", flush=True)
