# DoloView

Przed większą zmianą przeczytaj [mapę projektu](PROJECT_STATE.md) i [zasady weryfikacji](lessons.md). Do archiwum zaglądaj tylko po konkretną decyzję lub incydent.

## Zakres pracy

- Określ oczekiwany wynik i sposób jego sprawdzenia. Przy niejasności podaj założenia. Uzyskaj zgodę przed zmianą obliczeń lub publikowanych danych, jeśli użytkownik jej jeszcze nie udzielił.
- Sprawdź bieżący katalog, gałąź, repozytorium i lokalne zmiany. Kod danych jest w `Twojekrypto/DoloView` na `master`. Interfejs publikuje się osobno w Cloudflare Pages jako `doloview` na `main`.
- Używaj `rg`, gdy jest dostępne. Zachowaj pracę użytkownika, ogranicz zmiany do zadania i stosuj istniejące wzorce. Parametry operacyjne trzymaj w konfiguracji, reguły klasyfikacji w kodzie z testami.
- Przy awarii odtwórz błąd, znajdź przyczynę i sprawdź poprawkę testem regresji. Tryb Persistent rozważ przy długich zadaniach z mierzalnym celem i warunkiem zakończenia. Wznawiaj od ostatniego zweryfikowanego punktu.

## Kryteria zakończenia

- Sprawdź **świeżość danych** według czasu źródła. Zweryfikuj kompletność i sumy. Cel dla bieżących danych to maksymalnie 4 h opóźnienia, dla DOLO Liquidity 24 h. Wyraźnie oznacz brak lub starsze dane.
- Po naprawie **GitHub Actions** sprawdź właściwy przebieg, wynikowy plik i publiczny odczyt. Ustal, czy publikacja zachowała poprzednie dane.
- Zachowaj styl Graphite + Gold. Wzorcem dla tabel jest **DOLO Holders**. Zweryfikuj konkretną stronę, interakcje i układ na szerokim oraz wąskim ekranie.
- Po **wdrożeniu** potwierdź wersję i działanie zmienionej funkcji pod publicznym adresem. Przy samych zmianach dokumentacji sprawdź odnośniki i testy zależne od treści.
- W **podsumowaniu** podaj wynik, wykonane sprawdzenia i ograniczenia. Rozróżnij zmianę lokalną, opublikowany kod i potwierdzony efekt na stronie.

## Ochrona danych

- Sekrety trzymaj w magazynie sekretów. Przed wysłaniem sprawdź też logi, metadane autora, adresy e-mail, prywatne ścieżki i przykładowe portfele. Nie ujawniaj związku użytkownika z adresem.
- Cykliczne raporty i kopie robocze trzymaj poza historią Git. Nowy raport wymaga walidacji, sposobu publikacji, limitu przechowywania i testu odczytu. Przed usuwaniem starszych kopii sprawdź możliwość odtworzenia danych.
