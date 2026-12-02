# Changelog

## v1.1.0 (2026-12-02)

- **Vision i załączniki:** obsługa załączników i miniaturek, zwijana analiza Vision oraz wygodniejsze przekazywanie plików do rozmowy.
- **Pliki workspace:** możliwość pobierania plików roboczych z poziomu interfejsu.
- **Branch:** rozgałęzianie rozmów, aby bezpiecznie eksplorować alternatywne kierunki pracy.
- **Lazy MCP i kontekst:** ładowanie narzędzi MCP na żądanie, ograniczenie zbędnych opisów narzędzi oraz usprawniona kompresja tokenowa kontekstu.
- **Interfejs:** kompaktowy dolny pasek z `Plan`, `Tryb dokładny` i `Myślenie`, uporządkowany topbar oraz szybki przełącznik modeli z cache list modeli.
- **Stabilność:** LRU sesji w RAM, globalny budżet narzędzi, kontrola pętli oraz rozdzielenie 60-sekundowego timeoutu ciszy streamu od całkowitego Timeout LLM.
- **Bezpieczeństwo:** maskowanie sekretów API/MCP, ochrona dostępu LAN kodem PIN opartym na PBKDF2 i rate-limicie oraz dodatkowe poprawki bezpieczeństwa.
- **Uruchamianie:** poprawki launcherów i obsługi środowiska lokalnego.
