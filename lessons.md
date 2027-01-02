# DoloView — zasady weryfikacji

Zachowuj tu krótkie reguły, które chronią przed powrotem błędu. Szczegóły dawnych przypadków wyszukuj przez [mapę projektu](PROJECT_STATE.md).

## Dane i odtwarzanie

- Licz wei na liczbach całkowitych. Nie używaj `parseFloat` do kwot źródłowych. Zachowuj precyzję tokena i zaokrąglaj dopiero do prezentacji. Limit 1 wei i limit 0 mogą mieć różne znaczenie.
- Przy RPC sprawdzaj sieć, blok, zakres logów i kompletność stron. Porównuj niezależne źródła, gdy zakres jest podejrzanie pusty. Obsługuj błędy jawnie. Unikaj `except: pass`. Zapisuj postęp po sprawdzonym zakresie.
- W Borrow P&L na Arbitrum oddziel pobieranie logów od odczytu stanu archiwalnego. Przed wyceną potwierdź sieć i hash bloku. W Earn zapasowy węzeł nie może potwierdzać własnych logów. Po awarii RPC powtórz odczyt tego samego zakresu i sprawdź zgodność zdarzeń. W Revenue ponawiaj przejściowe błędy odczytu w ramach limitu czasu dostawcy.
- Deduplikuj zdarzenia według sieci, transakcji i indeksu logu. Zachowaj rynek, subkonto i kolejność operacji. Po wznowieniu uzgodnij stan końcowy ze stanem kontraktu w tym samym bloku.
- Pilnuj czasu pochodzenia danych. Przy ponownej publikacji zachowaj datę odczytu sald, cen i historii. Przy awarii zachowaj ostatni poprawny zestaw z jego datą. Nie zastępuj braków zerem ani nie zatrzymuj niezależnych raportów.
- W Earn wybieraj dzień z najnowszego zweryfikowanego indeksu. Po północy UTC sprawdź czas skanu (maksymalnie 4 h), komplet trzech sieci i zgodność dat z publicznymi plikami. Test przejścia przez północ jest w `tests.test_earn_web`.
- W Borrow po przerwanym odczycie ponów tę samą stronę. Dla metadanych rabatów TVL i Revenue stosuj wspólną serię prób z ograniczonym czasem oczekiwania. Sprawdź `tests.test_borrow_risk_source` i `tests.test_rebate_metadata`.
- Testy wycofanych zadań czytają definicje z `.github/workflow-reference/`. W `.github/workflows/` trzymaj tylko aktywne zadania. Pełny zestaw sprawdzisz przez `npm run check:earn-audit`.
- Do wznowień używaj ograniczonej pamięci podręcznej. Duże raporty kompresuj, ogranicz retencję artefaktów i sprawdź odtworzenie archiwum przed rotacją. Do Git trafiają kod, testy i trwałe decyzje, w tym potwierdzone etykiety.

## Wskaźniki i adresy

- W **DOLO i CEX** sprawdzaj etykiety przez wspólny rejestr w aplikacji na różnych sieciach. Przelew do giełdy wskazuje kandydata. Automatyczna etykieta wymaga oznaczenia właściciela na właściwym profilu. Błąd odczytu wymaga ponowienia. Zachowaj ręczne rozstrzygnięcia. Safe może być portfelem użytkownika.
- W **historii sald** uzgodnij sumy grup i listy adresów na ten sam dzień, blok i wersję klasyfikacji. Nie podstawiaj dzisiejszych sald za historyczne. Przy LP sprawdź pokrycie każdej puli i wyklucz podwójne liczenie aktywów w depozycie.
- W **Earn i Borrow** odróżniaj aktualne saldo od kompletnej historii dochodu. Wyceniaj wpłaty i wypłaty w chwili operacji. P&L to końcowy kapitał własny minus początkowy, minus dopłaty i plus wypłaty. Simple APR ma w mianowniku zabezpieczenie, Relative APR kapitał własny. Sprawdzaj zamknięte pozycje i zerowy mianownik. Dla E-Mode odczytuj właściciela subkonta (`user.id`) przy wywołaniu `getAccountRiskOverride()`.
- W **TVL i Supply** rozdziel wpływ cen od przepływów i zmian zadłużenia. Spłata wymaga wyceny spłacanego aktywa. Brak ceny oznacz jako brak wyceny. WLFI Markets przypisuj do subkonta, bez rozszerzania na pozostałe konta właściciela. Używaj sieci i identyfikatora rynku przy zbieżnych symbolach.
- W **Revenue** przyjęty udział 20% dotyczy całego przychodu protokołu na Ethereum. Zachowaj osobne wartości brutto. Maksymalny rabat wyliczaj z odsetek pożyczającego z korektami dla rynku i okresu aktywności. Odejmuj rozliczony rabat tylko raz. Oddziel symulację od naliczeń. Przy obliczaniu odsetek skarbca wyłącz dopłaty i wypłaty kapitału.
- W **Rewards** rozróżniaj opcje oDOLO i DOLO. Zachowaj liczbę opcji oddzielnie od wyceny i nie przypisuj im ceny tokena bazowego.

## History Report Direction

- **History TX first.** Dolomite Transaction History dokumentuje operacje w Dolomite. Zachowaj dowody transakcji, gaz, czas ceny oraz oznaczenia niepełnych danych. Przypisuj nagrody na podstawie zdarzeń i właściwego dystrybutora.
- **Opening/closing balances need real snapshots.** Ruchy na koncie nie wystarczą do ustalenia salda otwarcia i zamknięcia.
- **Tax-tool exports should be generic/mappable.** Opisz zakres i niepewność danych. Eksport nie rozstrzyga obowiązków podatkowych.

## Interfejs i testy

- Przy przebudowie wyglądu lub nowym komponencie użyj `skills/frontend-design/SKILL.md`, przy kontroli przeglądarkowej `skills/webapp-testing/SKILL.md`. Uruchom `python3 -m http.server --bind 127.0.0.1` z katalogu publicznego podglądu. Do pomocników powłoki przekazuj wyłącznie sprawdzone polecenia.
- Sprawdzaj w przeglądarce `getComputedStyle()` lub wymiary elementów. Porównaj nagłówek, sortowanie, filtry, paginację, podświetlenia, adres, kopiowanie i DeBank z DOLO Holders. Uwzględnij puste wyniki, ładowanie i nieaktualne dane.
- Po zmianie kolumn sprawdź wszystkie powiązane `nth-child` i `colspan`. Przy zmianie ID wyszukaj odwołania w JS. Sprawdź rozwinięte wiersze, położenie menu i dymków przy krawędzi, przewijanie na telefonie oraz uchwyty minimalnego zakresu wykresu.
- Dobierz testy do zmiany. Sprawdź składnię przez `python3 -m py_compile` lub `node --check` ze ścieżką pliku. W DoloView dostępne są m.in. `python3 -m unittest tests.test_pages_delivery tests.test_recovery_cadence`, `python3 -m unittest tests.test_cex_discovery` i `npm run check:earn-audit`.
- Przed publikacją przejrzyj diff i rzeczywisty pakiet i uruchom `python3 scripts/check_secret_leak.py` dla zmienionych plików. Sprawdź też ręcznie prywatne dane oraz autora commita. Przy publikacji danych porównaj zawartość, rozmiar i datę z publicznym odczytem.
