# DoloView — mapa projektu

Stan sprawdzony 21 grudnia 2026 r. Aktualizuj ten plik przy zmianach architektury. Szczegóły pojedynczych wdrożeń zachowuj w historii zmian i prywatnych raportach.

## Gdzie wprowadzać zmiany

| Obszar | Źródło i publikacja | Jak potwierdzić wynik |
| --- | --- | --- |
| [Interfejs](https://doloview.pages.dev/) | Cloudflare Pages, projekt `doloview`, Direct Upload na `main`. Źródła interfejsu są w osobnym katalogu roboczym strony pod `local-previews/dolo-graphite-interface/`. | Porównaj wdrożenie z pakietem i odtwórz czynność użytkownika na docelowej zakładce. |
| [Dane](https://twojekrypto.github.io/DoloView/publisher.json) | [Twojekrypto/DoloView](https://github.com/Twojekrypto/DoloView) na `master`. Zadania GitHub Actions zbierają i weryfikują dane. `publish-recovery-data.yml` składa pliki w `_data` i publikuje je na GitHub Pages. | Odczytaj `publisher.json`, a potem właściwy plik pod `https://twojekrypto.github.io/DoloView/`. Sprawdź jego źródło i zawartość. |
| DOLO Liquidity Providers | `verify-liquidity.yml` odczytuje rejestr `data/dolo-liquidity-pools.json` na Ethereum, Berachain i Arbitrum. `publish-recovery-data.yml` publikuje zatwierdzony plik. | Sprawdź kursy według sieci i kontraktu w `assets_live.json`. Dla dużych pul suma płynności pozycji w zakresie musi odpowiadać odczytowi na tym samym bloku. Poprzedni rejestr 9 pul służy wyłącznie do odtworzenia stanu. Uruchom `python3 -m unittest tests.test_lp_coverage tests.test_generate_dolo_liquidity tests.test_validate_dolo_liquidity`. |
| Earn | `publish-earn-r2.yml` utrzymuje prywatną historię w R2. `earn-public-files.yml` publikuje dozwolone zestawy przez Worker. | Sprawdź anonimowy odczyt dziennego stanu, indeksowanych danych portfeli i raportu świeżości. Zakres określa `eligible()` w `scripts/publish_earn_web.py`. |

Jeśli katalog wskazuje na stare repozytorium `Dolomite-dashboard`, zachowaj lokalne zmiany i pracuj nad danymi w osobnej kopii DoloView. Wysłanie kodu na GitHub nie wdraża interfejsu Cloudflare. Do Cloudflare wysyłaj tylko sprawdzone pliki publiczne z pakietu ostatniego wydania i zamierzone zmiany. Zachowaj wersję do wycofania.

## Jak sprawdzić awarię

1. Ustal adres zasobu faktycznie pobieranego przez przeglądarkę. Sprawdź sieć, zakres, czas UTC źródła, blok i pokrycie. Porównaj dane publiczne z ostatnim zweryfikowanym raportem źródłowym.
2. Przejrzyj zakończone przebiegi z badanego okna, także te uruchomione wcześniej. W [aktywnych zadaniach](https://github.com/Twojekrypto/DoloView/tree/master/.github/workflows) sprawdź zebranie danych, przekazanie raportu i publikację. Ponowieniami steruje `scripts/recovery_cadence.py`.
3. Część starszych ustawień w `config/dashboard_freshness.json` wskazuje poprzednie repozytorium. Przed ponowieniem zweryfikuj cel i progi w aktualnym zadaniu. Przykładowo `scripts/recovery_token_feeds.py` stosuje własny limit 240 minut. Po naprawie sprawdź zawartość raportu mimo poprawnego statusu publikacji.
4. Dla CEX sprawdź kolejno `audit-dolo-cex-labels.yml`, rejestr `dolo-address-labels.js`, eksport `dolo-confirmed-cex.js`, przeliczenie `dolo-flows` i szczegóły CEX Supply Over Time. Harmonogram przewiduje do 20 kandydatów co 4 h. Pełna rotacja trwa dłużej.

## Historia

Pełne wersje sprzed porządkowania są w historii Git DoloView. W pełnym klonie użyj `git show f3e31eeba9343d1fd3c31db80d73ee7eb5da0a97:lessons.md` lub zamień nazwę na `PROJECT_STATE.md`. Historyczne polecenia wdrożeniowe wymagają porównania z aktywnym workflow.
