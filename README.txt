# Anonymous Agent (Nemo) - szybki start

To jest lekka aplikacja na Windows oparta o nanoMuse, przygotowana pod starszy laptop.

## Jak uruchomić
- Najłatwiej: kliknij ikonę **Anonymous Agent** na pulpicie (jeśli jest) albo plik `Uruchom Anonymous Agent.cmd` w tym folderze.
- Aplikacja otworzy się w osobnym oknie.

## Pierwsze ustawienie (ważne)
1. Po lewej stronie wpisz ustawienia modelu AI:
   - **Adres API (base URL)** - adres usługi, np. dla NVIDIA NIM: `https://integrate.api.nvidia.com/v1`
   - **Klucz API** - Twój klucz (jeśli dany dostawca go wymaga)
   - **Nazwa modelu** - nazwa modelu u dostawcy
2. Kliknij **Zapisz ustawienia**.
3. Napisz wiadomość do Nemo i wyślij.

## Ważne funkcje
- **Nemo** to nazwa Twojego agenta.
- **Stała instrukcja**: możesz wpisać własną instrukcję (system prompt). Nemo dostaje ją na początku każdej nowej sesji i przypomnienie co 5 Twoich wiadomości (możesz zmienić liczbę).
- **Dostęp w sesji**: na początku sesji (i w trakcie) możesz wybrać tryb:
  - tylko folder roboczy `workspace` (w tym folderze aplikacji),
  - pełny dostęp do plików na komputerze.
- **Język interfejsu**: polski / angielski.
- **Bez blokad nanoMuse po stronie aplikacji**: aplikacja jest ustawiona tak, aby nie zatrzymywać działań na pytania/blokady Sentinel (zgodnie z Twoim wyborem).

## Foldery
- `workspace` - własny folder roboczy Nemo
- `data` - ustawienia i dane aplikacji

## Uwagi
- To lokalna aplikacja: działa na tym komputerze. Do działania modelu online potrzebne jest połączenie z wybranym dostawcą AI.
- Tryb pełnego dostępu i brak blokad oznaczają większe ryzyko (np. zmiany w plikach, polecenia). Używaj świadomie.
- Jeśli coś nie działa po zmianach w kodzie/ustawieniach, zamknij okno i uruchom aplikację ponownie.
