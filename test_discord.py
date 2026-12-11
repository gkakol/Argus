from datetime import datetime
import os
import sys
import requests

WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()


def main():
    print("=" * 55)
    print("🔔 ARGUS: DIAGNOSTYKA WEBHOOKA DISCORD")
    print("=" * 55)

    # 1. Sprawdzenie czy zmienna środowiskowa w ogóle istnieje
    if not WEBHOOK_URL:
        print("❌ BŁĄD: Zmienna DISCORD_WEBHOOK_URL jest pusta!")
        print("👉 Sprawdź w GitHub: Settings -> Secrets and variables -> Actions.")
        sys.exit(1)

    # 2. Podstawowa walidacja formatu linku (bez ujawniania pełnego tokena w logach)
    if not WEBHOOK_URL.startswith("https://discord.com/api/webhooks/"):
        print(f"⚠️ OSTRZEŻENIE: Nietypowy początek URL: {WEBHOOK_URL[:35]}...")
    else:
        print(f"✅ Sekret wykryty (długość: {len(WEBHOOK_URL)} znaków).")

    # 3. Wysyłka testowej wiadomości
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    payload = {
        "username": "Argus Radar",
        "content": (
            f"🔔 **Test połączenia z GitHub Actions zakończony sukcesem!**\n"
            f"🕒 Czas serwera: `{now_str}`\n"
            f"📡 Kanał powiadomień dla bota **Argus** działa poprawnie."
        ),
    }

    print("🚀 Wysyłanie żądania POST do Discorda...")
    try:
        resp = requests.post(WEBHOOK_URL, json=payload, timeout=10)
        print(f"📥 Kod odpowiedzi HTTP: {resp.status_code}")

        if resp.status_code in (200, 204):
            print("✅ SUKCES! Wiadomość powinna być już widoczna na Twoim kanale Discord.")
        elif resp.status_code == 401:
            print("❌ BŁĄD 401 (Unauthorized): Nieprawidłowy token webhooka.")
            sys.exit(1)
        elif resp.status_code == 404:
            print("❌ BŁĄD 404 (Not Found): Webhook nie istnieje (został usunięty na Discordzie lub ma literówkę w URL).")
            sys.exit(1)
        else:
            print(f"❌ NIEOCZEKIWANY BŁĄD: {resp.text}")
            sys.exit(1)

    except requests.RequestException as e:
        print(f"❌ BŁĄD SIECIOWY: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
