# 🚌 ARGUS // Radar Połączeń & Centrum Obserwacji

Zautomatyzowany system monitorowania taryf, dostępności miejsc oraz horyzontu sprzedaży biletów **Neobus** w oparciu o **GitHub Actions** oraz **GitHub Pages**, wyposażony w inteligentne powiadomienia **Discord**.

---

## 🌐 Panele WWW (GitHub Pages)

* **🔥 [ARGUS // Radar Połączeń](https://gkakol.github.io/Argus/index.html)** — główny panel analityczny: centrum okazji cenowych, tabela wszystkich 18 relacji (korytarze N1/N2 Warszawa, N3 Wrocław, N4 Łódź), tablica fal przesiadkowych (Niebylec / Rzeszów), archiwum przejazdów oraz zdalne wyzwalanie skanów `LITE` i `FULL`.
* **🎯 [SENTINEL // Centrum Obserwacji (Snajper)](https://gkakol.github.io/Argus/watch.html)** — spersonalizowany snajper tras dla dowolnej pary z 53 przystanków (np. Domaradz ↔ Gliwice): śledzenie wybranych godzin, wykresy historii ceny i wolnych foteli oraz dedykowane alerty Discord.

---

## ⚙️ Jak działa system

1. **Tryb `LITE` (co 2 godziny):** Szybkie skanowanie cen wszystkich 18 kierunków bez obciążania API wyszukiwaniem binarnym foteli (zachowuje ostatnią znaną liczbę miejsc z poprzedniego pomiaru).
2. **Tryb `FULL` (raz dziennie rano):** Pełny pomiar cen oraz dokładnej liczby wolnych miejsc z wykorzystaniem współdzielenia fal przesiadkowych i ochroną przed anomaliami odczytów.
3. **Skaner Snajpera (`watch_scanner.py`):** Działa po każdym cyklu głównym oraz na żądanie ze strony (`⚡ Skanuj teraz`), aktualizując `data/watchlist.json` oraz `data/watchlist_history.csv`.

---

## 📂 Struktura repozytorium

```text
├── index.html                        # Panel główny: ARGUS // Radar Połączeń
├── watch.html                        # Panel Snajpera: SENTINEL // Centrum Obserwacji
├── argus_sentinel.py                 # Orkiestrator skanowania i konsolidacji alertów Discord
├── argus_core.py                     # Silnik pełny (ceny + wyszukiwanie binarne miejsc)
├── argus_core_lite.py                # Silnik szybki (tylko taryfy cenowe)
├── watch_scanner.py                  # Skaner indywidualnych celów z watchlist.json
├── data/
│   ├── manifest.json                 # Metadane cykli (czas PL), horyzont i lista plików CSV
│   ├── watchlist.json                # Aktywne zadania Snajpera (edytowane z poziomu strony)
│   ├── watchlist_status.json         # Znacznik czasu ostatniego testu Snajpera (PL)
│   ├── watchlist_history.csv         # Historia zmian cen i miejsc dla zadań Snajpera
│   ├── ceny_*.csv                    # Aktualne tabele cen i miejsc dla 18 relacji
│   └── archive/arch_ceny_*.csv       # Automatycznie archiwizowane kursy historyczne
└── .github/workflows/
    ├── sentinel.yml                  # Harmonogram cykliczny (LITE / FULL) + Snajper
    └── watchlist_ping.yml            # Szybki skan wyzwalany ręcznie ze strony watch.html
