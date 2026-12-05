# Quant formula engine: LLM proponuje wzór, skrypty handlują

Status: **projekt do dyskusji** (2026-12-04). Nic z tego nie jest jeszcze zaimplementowane.

Nowa, niezależna od harmoników ścieżka inwestycyjna. Raz dziennie LLM proponuje wzory matematyczne
(„alfy”). Deterministyczny pipeline je parsuje, backtestuje i odsiewa. Te, które przeżyją, wyznaczają
docelowe pozycje portfela, a skrypty wykonawcze realizują je na paper / Binance Futures testnet.
**LLM nigdy nie składa zleceń i nigdy nie dostarcza kodu do wykonania, tylko tekst w ograniczonym DSL-u.**

---

## Spis treści

1. [Zasady](#1-zasady)
2. [Decyzje wstępne (domyślne)](#2-decyzje-wstępne-domyślne)
3. [Architektura: moduły i ich granice](#3-architektura-moduły-i-ich-granice)
4. [DSL wzorów](#4-dsl-wzorów)
5. [Dane rynkowe](#5-dane-rynkowe)
6. [Backtest i metryki](#6-backtest-i-metryki)
7. [Protokół oceny: jak nie oszukać samego siebie](#7-protokół-oceny-jak-nie-oszukać-samego-siebie)
8. [Generator (LLM)](#8-generator-llm)
9. [Rejestr i cykl życia wzoru](#9-rejestr-i-cykl-życia-wzoru)
10. [Portfel i ryzyko](#10-portfel-i-ryzyko)
11. [Wykonanie: paper i Binance Futures](#11-wykonanie-paper-i-binance-futures)
12. [Monitoring i emerytura](#12-monitoring-i-emerytura)
13. [Harmonogram](#13-harmonogram)
14. [Baza danych](#14-baza-danych)
15. [REST API](#15-rest-api)
16. [Podział na mikroserwisy](#16-podział-na-mikroserwisy)
17. [Testy](#17-testy)
18. [Plan wdrożenia (fazy)](#18-plan-wdrożenia-fazy)
19. [Otwarte decyzje](#19-otwarte-decyzje)
20. [Wzorce projektowe](#20-wzorce-projektowe)

---

## 1. Zasady

1. **Rozdział myślenia od wykonania.** LLM działa w trybie offline (raz na dobę) i produkuje tylko kandydatów.
   Wszystko, co dotyka pieniędzy, jest deterministyczne, testowalne i odtwarzalne.
2. **Wzór to dane, nie kod.** Wynik LLM-a przechodzi przez własny parser DSL-a z białą listą operatorów.
   Żadnego `eval`, `exec` ani generowanego Pythona.
3. **Przyczynowość jak w setupach.** Ta sama dyscyplina co `harmonic_setups` i confluences: sygnał na
   świecy *t* używa wyłącznie świec zamkniętych do *t*, transakcja dzieje się najwcześniej na otwarciu *t+1*.
   Gwarantuje to konstrukcja DSL-a, a nie dobra wola autora wzoru (sekcja 4).
4. **Wartość jest w sicie, nie w LLM-ie.** Każdy kandydat jest liczony w księdze prób (`quant_trials`),
   także odrzucony. Bez tego nie da się skorygować wyników o liczbę testów (sekcja 7).
5. **Zmiany są rzadkie.** LLM proponuje codziennie, ale podmiana wzoru w portfelu wymaga przewagi
   z marginesem i okresu na paper. Codzienne przewracanie pozycji zjada zysk na kosztach.
6. **Moduły = przyszłe serwisy.** Każdy moduł ma własne tabele (prefiks), komunikuje się przez jawne
   interfejsy i zdarzenia. Podział na mikroserwisy to przeniesienie granic, nie przepisywanie (sekcja 16).
7. **Zero zależności od harmoników.** Żadne dane z wzorców XABCD, setupów, confluences ani modelu
   strength nie są wejściem do wzorów, generatora ani portfela. Jedyne wejścia to surowe dane rynkowe
   (OHLCV, wolumen, funding). Z istniejącego kodu reużywana jest tylko infrastruktura: adapter giełdy,
   symulacja wypełnień, ustawienia ryzyka, tabele kont i scheduler.
8. **Człowiek zatwierdza przejście na pieniądze.** Promocja `paper → live` jest ręczna (endpoint admina),
   tak jak merge w agent factory.

---

## 2. Decyzje wstępne (domyślne)

Wartości startowe. Każdą można zmienić; te z gwiazdką warto potwierdzić przed fazą F1.

| Decyzja | Domyślnie | Dlaczego |
|---------|-----------|----------|
| Rynek* | Binance USDT-M perpetual futures | adapter i testnet już są; łatwy short; funding jako dodatkowe dane |
| Uniwersum* | top 30 perpów wg 30-dniowego wolumenu, bez stablecoinów, przeliczane co miesiąc | podejście przekrojowe potrzebuje ≥ 15–20 aktywów naraz |
| Interwał danych | 1h | wystarczy do sygnałów dziennych i kilkugodzinnych, mało danych |
| Rebalans* | co 24h o 00:00 UTC (opcja: co 4h) | mniej obrotu = mniej kosztów; zgodne z dziennym cyklem LLM |
| Horyzont prognozy | stopa zwrotu z następnych 24h | spójne z rebalansem |
| Typ portfela | long/short, neutralny rynkowo (suma wag ≈ 0) | sygnał przekrojowy, mniejsza zależność od kierunku BTC |
| Liczba aktywnych wzorów | do 5 równocześnie (sloty), łączonych w jeden sygnał | dywersyfikacja reżimów |
| Kapitał | paper + testnet; live dopiero po fazie F5 | jak obecne konta trading |

**Przekrojowo zamiast „kiedy wejść”.** Obecny silnik trading odpowiada na pytanie „czy wejść w ten setup”.
Wzory odpowiadają na inne: „które aktywa są dziś relatywnie lepsze od pozostałych”. Wynik wzoru to
ranking aktywów, a nie pojedynczy sygnał, dlatego wykonanie to **rebalans do wag docelowych**, a nie
zlecenia z SL/TP (sekcja 11).

---

## 3. Architektura: moduły i ich granice

Nowy pakiet `src/quant/`, obok `src/trading/` i `src/analysis_services/`. Każdy podpakiet to jeden
bounded context z własnymi tabelami.

```
                      ┌───────────────────────────── src/quant ─────────────────────────────┐
                      │                                                                      │
 Binance fapi ──────▶ │  market_data  ──bars/funding──▶  research  ◀──formula AST──  formula │
 (klines, funding)    │   (bar store,                    (backtest,                 (DSL:    │
                      │    universe)                      metryki,                   parser, │
                      │       │                           ocena)                     eval)   │
                      │       │                              ▲  │ wyniki               ▲     │
                      │       │                   kandydaci  │  ▼                      │     │
 LLM provider ◀─────▶ │       │                generator ──▶ registry ──aktywne wzory──┘     │
 (Claude/OpenAI)      │       │                 (prompt,     (cykl życia,                    │
                      │       │                  dedupe)      księga prób)                   │
                      │       │                                 │                            │
                      │       └──────────bars──────────▶  portfolio  ◀──aktywne wzory        │
                      │                                  (sygnał → wagi docelowe, ryzyko)    │
                      │                                         │ target weights             │
                      │                                         ▼                            │
                      │                                    execution ──▶ src/trading         │
                      │                                    (rebalans)    (paper_exchange,    │
                      │                                         │         binance_futures,   │
                      │                                         ▼         trading_* tables)  │
                      │                                     monitor (live IC, drift, kill)   │
                      └──────────────────────────────────────────────────────────────────────┘
```

| Moduł | Odpowiedzialność | I/O | Własne tabele |
|-------|------------------|-----|---------------|
| `quant/formula` | gramatyka DSL, parser → AST, walidacja, kanoniczna postać + hash, ewaluator na panelu `T×N` | **czysty**: zero DB i sieci | brak |
| `quant/market_data` | pobieranie i przechowywanie świec 1h i fundingu, uniwersum w czasie (bez survivorship bias) | Binance fapi, DB | `quant_contracts`, `quant_bars`, `quant_funding`, `quant_universe` |
| `quant/research` | backtest przekrojowy, metryki, protokół oceny, deflated Sharpe | DB (odczyt barów), czysta matematyka | `quant_trials`, `quant_backtests` |
| `quant/generator` | budowa kontekstu, wywołanie LLM-a, structured output, deduplikacja | LLM API, DB | `quant_generation_runs` |
| `quant/registry` | cykl życia wzoru, sloty, reguły promocji | DB | `quant_formulas`, `quant_formula_events` |
| `quant/risk` | faktory ryzyka (`market`, `size`, `momentum`, `volatility`) i ich ekspozycje w chwili *t*, `ExposureCache` współdzielony przez sito i monitor | **czysty**: zero DB i sieci, nie importuje niczego z projektu | brak |
| `quant/portfolio` | łączenie sygnałów aktywnych wzorów → neutralizacja na faktory → wagi docelowe z limitami ryzyka | czysta matematyka + DB | `quant_targets` |
| `quant/execution` | różnica wag docelowych i bieżących → zlecenia; paper i live | `src/trading` | `quant_rebalances` (+ istniejące `trading_*`) |
| `quant/monitor` | IC na żywo, dryf, kill rules, alerty | DB | `quant_formula_daily` |

### Zasady zależności

- `formula` i `risk` nie importują niczego z projektu. `formula` to przyszła wspólna biblioteka (pakiet pip)
  dla wielu serwisów.
- Granice pilnuje `import-linter` (kontrakty w `.importlinter`, krok w bramce lint CI): `formula` i `risk`
  bez zależności od reszty, tylko `execution` (i `wiring.py`) woła `src/trading`, moduły quant nie sięgają
  do `src/db` (tabele dostają przez porty z `wiring.py`).
- `research`, `portfolio` i `monitor` używają `formula` do ewaluacji. Wzór zawsze liczy się tym samym kodem
  w backteście i na żywo, więc nie ma rozjazdu „backtest liczy inaczej niż produkcja”.
- Moduły nie czytają nawzajem swoich tabel. Komunikują się przez:
  - **interfejsy Pythona** (np. `market_data.BarStore.panel(...)`, `registry.active_formulas()`), które
    później zamienią się w klienty REST / gRPC;
  - **zdarzenia** w `quant_formula_events` (np. `formula.promoted`, `formula.retired`), które później
    trafią na kolejkę (RabbitMQ już jest).
- `execution` jest jedynym modułem, który woła `src/trading`. Silnik setupów i harmoniki zostają nietknięte.
- Wewnętrzna budowa modułów i wzorce projektowe: [sekcja 20](#20-wzorce-projektowe).

### Integracja z tym, co jest

| Istniejący element | Jak go używamy |
|--------------------|----------------|
| `KlinesSource` / `harmonic_scan.fetch_klines_range` | tylko jako wzorzec stronicowania; `market_data` ma własną tabelę świec |
| `src/api/exchanges/binance_futures.py` | wspólny klient REST /fapi (`ApiFabric`): podpisany dla zleceń, publiczny (`BinanceFuturesClient.public`) dla danych rynkowych `market_data` |
| `src/trading/binance_futures.py` | `BinanceFuturesExchange.place/position/rules` do rebalansu na testnecie (nad klientem z `src/api`) |
| `src/trading/paper_exchange.py` | `fee`, `pnl`, reguły poślizgu dla rebalansu paper |
| `src/trading/risk.py` | `RiskSettings` rozszerzone o pola portfelowe (sekcja 10), ta sama walidacja i opisy pól |
| tabele `trading_accounts/orders/positions/events`, equity snapshots | konto z `strategy = 'formula'`; ten sam dziennik zdarzeń i kill switch |
| `main_controller_sync.py` + `cron_system_sync_job` | nowe procesy `_run_quant_*` sterowane z panelu cron |
| Celery | nowa kolejka `quant_queue` (backtesty są CPU-heavy, nie mogą blokować `analysis_queue`) |
| `src/db/postgresql/migrations.py` | nowe tabele jako kolejne `Migration(n, ...)` |
| `src/db/janitor.py` | `CleanupRule` dla starych prób i barów spoza retencji |
| `src/api/llms/` | nowy klient obok `openai.py`, za wspólnym interfejsem (sekcja 8) |
| `controller_rest_domain_*.py` | nowy `controller_rest_domain_quant.py`, `PREFIX = "/quant"` |

---

## 4. DSL wzorów

### Model danych

Ewaluator działa na **panelu**: macierzach `T × N` (czas × aktywa), wyrównanych do siatki 1h, z `NaN`
tam, gdzie aktywa nie było w uniwersum. Wynik wzoru to macierz `T × N` score'ów. Liczy się tylko wiersz
z chwili rebalansu.

### Zmienne wejściowe (liście)

| Nazwa | Znaczenie |
|-------|-----------|
| `open`, `high`, `low`, `close` | ceny świecy |
| `volume`, `quote_volume` | wolumen w bazie / w USDT |
| `trades` | liczba transakcji |
| `taker_buy_ratio` | udział wolumenu kupującego agresora |
| `returns` | `close / delay(close, 1) - 1` (pochodna, dla wygody) |
| `funding` | ostatnia stawka fundingu, przeniesiona forward-fill |
| `btc_returns` | stopa zwrotu BTC rozgłoszona na wszystkie kolumny (kontekst rynku) |

### Operatory

| Grupa | Operatory |
|-------|-----------|
| arytmetyka | `+ - * /` (dzielenie chronione: `/0 → NaN`), `abs`, `sign`, `log` (chroniony), `sqrt`, `pow(x, k)` z `k ∈ {2, 3, 0.5}`, `min(x, y)`, `max(x, y)`, `clip(x, lo, hi)` |
| szeregi czasowe (po osi T, tylko wstecz) | `delay(x, d)`, `delta(x, d)`, `ts_mean`, `ts_std`, `ts_sum`, `ts_min`, `ts_max`, `ts_rank`, `ts_zscore`, `ts_argmax`, `ts_argmin`, `ts_corr(x, y, d)`, `ts_cov(x, y, d)`, `ts_skew`, `ts_decay_linear(x, d)`, `ema(x, d)` |
| przekrojowe (po osi N, w jednej chwili) | `rank(x)` (0..1), `zscore(x)`, `demean(x)`, `scale(x)` (suma abs = 1), `winsorize(x, k)` |
| warunkowe | `where(cond, a, b)`, porównania `> < >= <=` (dają 0/1) |

### Ograniczenia (egzekwowane przez walidator)

- **Okna `d` tylko z zestawu**: `{1, 2, 3, 6, 12, 24, 48, 72, 168, 336, 720}` (godziny). Mniej swobody
  oznacza mniej dopasowania do szumu, a do tego okna są czytelne (doba, tydzień, miesiąc).
- **Brak operatorów patrzących w przód.** Nie istnieje nic, co sięga po `t+k`. `delay` przyjmuje tylko `d ≥ 1`.
  Look-ahead jest więc niemożliwy *składniowo*, a test z sekcji 17 sprawdza to empirycznie.
- **Złożoność**: maks. 30 węzłów AST, głębokość ≤ 7, maks. 3 stałe liczbowe (spoza okien).
  Proste wzory słabiej przeuczają się do szumu.
- **Typy**: walidator rozróżnia serie `T×N` od skalarów; `rank(5)` lub `ts_mean(x, close)` to błąd.
- **Rozgrzewka**: wzór deklaruje (wyliczoną z AST) długość historii potrzebną do pierwszej wartości.
  Backtest nie liczy wyników przed jej końcem.

### Implementacja

- Parser: własny tokenizer + parser Pratta (~200 linii). **Nie** `ast.parse` z Pythona: gramatyka
  Pythona jest za szeroka, a biała lista na jego AST łatwo przepuszcza za dużo.
- AST jako niemutowalne dataclassy. **Kanoniczna postać**: posortowane argumenty operacji przemiennych,
  znormalizowane stałe. `sha256` postaci kanonicznej daje `formula_hash`, który służy do deduplikacji.
  Dzięki temu `rank(a) + rank(b)` i `rank(b) + rank(a)` to ten sam wzór.
- Ewaluator: numpy, wektorowo po całym panelu, deterministyczny bit w bit (`float64`). Każde okno liczone
  jest niezależnie, więc wartość w wierszu *t* **nie zależy od początku panelu** (backtest i produkcja
  liczą to samo); dlatego bez kumulatywnych sum, które by od niego zależały.
  - Średnie, sumy, min i max to redukcje na widoku okien (`sliding_window_view`), bez kopii.
  - Std, z-score, skośność, kowariancja i korelacja liczone są z momentów kroczących (x, x², x³, xy).
  - `ts_rank`, `ts_argmax`/`ts_argmin` i średnie ważone liczone są pętlą po przesunięciach.
  - Pamięć to O(T×N) nawet dla okna 720.
  - Wydajność na 3 latach × 60 kontraktów (26k × 60): typowy wzór ok. 2 s, najcięższy `ts_rank(x, 720)` ok. 5 s.
- `ema(x, d)` to EMA z `alpha = 2/(d+1)` **obcięta do 3d świec** (wagi znormalizowane). Pełna EMA
  rekurencyjna ma nieskończoną pamięć, więc zależałaby od początku panelu.
- Okno 1 jest dozwolone tylko dla `delay`, `delta` i `ema`; pozostałe `ts_*` wymagają `d ≥ 2`.
- Komunikaty błędów są po angielsku (trafiają do LLM-a i na front), błędy składni mają pozycję w tekście.
- Cache poddrzew: wiele kandydatów dzieli fragmenty (`ts_std(returns, 24)`), więc memoizacja po tekście
  poddrzewa w ramach jednego panelu (słownik współdzielony między wzorami).

Przykład poprawnego wzoru:

```
rank(ts_mean(returns, 24) / ts_std(returns, 168)) - rank(funding)
```

„Krótkoterminowe momentum skorygowane o zmienność, minus aktywa z drogim fundingiem (przegrzane longi).”

---

## 5. Dane rynkowe

### Źródło

- Świece: Binance USDT-M `GET /fapi/v1/klines` (1h, 1000 na stronę, waga 5). Futures, nie spot: ceny muszą
  zgadzać się z rynkiem, na którym handlujemy.
- Funding: `GET /fapi/v1/fundingRate` (zwykle co 8h, niektóre kontrakty częściej).
- Katalog kontraktów (`quant_contracts`): `exchangeInfo` (perpetual, kwotowane w USDT) + `ticker/24hr`.
  Śledzonych jest top 60 kontraktów `TRADING` wg wolumenu 24h (bez stablecoinów). Raz śledzony kontrakt
  zostaje śledzony, a synchronizacja pomija go dopiero, gdy przestanie być `TRADING`.
- Ranking **uniwersum** liczony jest z własnych barów (30 dni przed snapshotem), a nie z bieżącego tickera,
  żeby historyczne uniwersum dało się odtworzyć.

### Przechowywanie

W przeciwieństwie do harmoników (świece na żądanie + cache) tu **świece trzymamy w DB**, bo backtest setek
wzorów dziennie po API się nie da. Skala: 30–60 symboli × 24 × 365 × 3 lata ≈ 1,6 mln wierszy. To mało jak
na Postgresa, ale warto dać `PRIMARY KEY (symbol, open_time)` i partycjonowanie po roku, gdy przybędzie danych.

### Uniwersum bez survivorship bias

`quant_universe(snapshot_time, symbol, rank, quote_volume)`: snapshot na początek każdego miesiąca UTC,
top 30 wg wolumenu USDT ze świec zamkniętych **przed** snapshotem, z min. 90% pokrycia świec w oknie
(świeże listingi odpadają). Snapshot obowiązuje do następnego. Backtest dla chwili *t* bierze tylko
symbole ze snapshotu obowiązującego w *t*. Nigdy nie bierzemy „dzisiejszego top 30” dla całej historii, bo
dzisiejszy top 30 to z definicji te monety, które przetrwały i urosły.

Przeliczenie jest pełne, deterministyczne i idempotentne (codziennie; doładowana historia od razu poprawia
stare miesiące). Znane ograniczenie: kontrakty zdjęte z giełdy przed startem pobierania nie mają świec,
więc dla najstarszych lat część survivorship bias zostaje.

### Jakość

- Luki w świecach (przerwy w notowaniach, nowe listingi) dają `NaN`, nie interpolację.
- Delisting: ostatnia cena zamyka pozycję w backteście (z kosztem), a symbol wypada z uniwersum.
- Pobieranie przyrostowe co godzinę: każdy kontrakt od ostatniej zapisanej świecy, a nowy od początku
  backfillu (3 lata). Przebieg ma budżet zapytań (600, z przerwą 0,25 s), więc pierwszy backfill rozkłada
  się na kilka godzinnych przebiegów. Kontrakty aktualne idą przed backfillem, więc bieżące dane się
  nie opóźniają. Zapisywane są tylko zamknięte świece, a zapis to upsert.

---

## 6. Backtest i metryki

### Mechanika (wektorowa, przekrojowa)

Dla każdej chwili rebalansu *t* (domyślnie 00:00 UTC):

1. `score[t] = eval(formula)[t]`, maskowany uniwersum w *t*;
2. `w[t] = portfolio.weights(score[t])`: ta sama funkcja co na żywo (sekcja 10);
3. stopa zwrotu portfela od otwarcia *t+1* do otwarcia następnego rebalansu (wejście **po** sygnale, nigdy
   na tej samej świecy). Wagi zależą wyłącznie od danych do *t*: to, czy świeca *t+1* istnieje, nie wpływa
   na wybór kontraktów. Brak świecy wejścia = zlecenie niewykonane: nowa pozycja się nie otwiera, a
   dotychczasowa zostaje (po dryfie cen, wyceniana od ostatniego close) - tak jak na żywo, gdzie decyzja
   zapada przed poznaniem następnej świecy;
4. koszty: `(fee_pct + slippage_pct) × Σ|w_wykonane − w_po_dryfie|` (taker, domyślnie 0,05%) - obrót od
   pozycji po dryfie cen, jak na koncie - + funding z prawdziwych rozliczeń w czasie trzymania (interwał
   8 h / 4 h / 1 h z danych), od ekspozycji w chwili rozliczenia: waga wykonana × cena rozliczenia / cena
   wejścia, czyli stała ilość kontraktu jak w paper (long płaci dodatni funding, short go dostaje). Cena
   rozliczenia = close świecy, w której nastąpiło rozliczenie (przybliżenie ceny rozliczeniowej giełdy) -
   ta sama reguła w backteście, paper i śledzeniu modelu.

Brak SL/TP na poziomie pojedynczego aktywa. Ryzyko kontrolują wagi, limity i stop na poziomie portfela.

### Metryki (na wzór)

| Metryka | Co mówi |
|---------|---------|
| `ic_mean`, `rank_ic_mean` | średnia korelacja (Pearson / Spearman) score'u z przyszłą 24h stopą zwrotu, przekrojowo, po dniach |
| `icir` | `ic_mean / std(ic)`; stabilność sygnału |
| `ic_t_stat` | istotność IC (z korektą Newey-West na autokorelację) |
| `sharpe_net` | roczny Sharpe portfela po kosztach |
| `max_drawdown`, `calmar` | ból po drodze |
| `turnover` | średnie `Σ|Δw|` na rebalans; koszt w praktyce |
| `ic_decay` | IC dla horyzontów 4h, 24h, 72h, 168h; jak szybko sygnał wygasa |
| `long_short_spread` | wynik górnego minus dolnego kwintyla; czy działa monotonicznie |
| `coverage` | odsetek (chwila × aktywo) z wartością ≠ NaN |
| `max_corr_active` | maks. korelacja score'u z aktywnymi wzorami; czy wnosi coś nowego |
| `deflated_sharpe` | Sharpe skorygowany o liczbę prób (sekcja 7) |

Raport per wzór zapisuje też roczne cięcia (2023, 2024, …) i wyniki osobno dla reżimów (BTC w trendzie
wzrostowym / spadkowym / bocznym, liczone deterministycznie z EMA). Wzór, który zarabia tylko w jednym
reżimie, jest oznaczany.

### Wydajność

Jeden backtest = ewaluacja panelu ~26k × 30 + wagi + koszty. W numpy to ułamek sekundy. 50 kandydatów
dziennie to mniej niż minuta na jednym workerze. Fan-out na Celery (`run_quant_backtest` per kandydat)
przyda się dopiero przy setkach.

### Implementacja (F2)

- `src/quant/portfolio/weights.py`: z-score → winsoryzacja ±3σ → demean → skala do `gross_leverage` → limit
  `max_weight` per strona. Mniej niż 5 kontraktów z sygnałem = brak pozycji.
- `src/quant/research/backtest.py`: rebalans na zamknięciu świecy sygnału (`times[t] + 1h`), wejście po
  `open[t+1]`, wyjście po `open[t+1+H]`; delisting w trakcie = ostatnie dostępne `close`. Funding z pola
  panelu `funding_settled` (stawka w świecy, w której nastąpiło rozliczenie) przez
  `market_data.settlement_rates` - to samo źródło dla backtestu, paper i śledzenia modelu. Pozycje między
  rebalansami dryfują z cenami, obrót liczony od nich. `ENGINE_VERSION` w każdej próbie i backteście
  (obecnie 6):
  - 3: sygnał przez `portfolio.portfolio_signal` (normalizacja + neutralizacja), ten sam co na koncie;
  - 4: wybór kontraktów bez `open[t+1]`. Wcześniej kontrakt bez świecy w następnej godzinie wypadał z wag
    przed ich policzeniem, czyli decyzja w *t* „wiedziała”, czy *t+1* nastąpi. Teraz brak świecy wejścia
    = zlecenie niewykonane (wynik 0, koszt naliczony).
  - 5: okna metryk po chwili wyjścia (rebalans przecinający granicę okna nie należy do żadnego); obrót od
    pozycji po dryfie; brak ceny wejścia nie otwiera pozycji, zostawia dotychczasową; funding z prawdziwych
    rozliczeń od wykonanej ekspozycji.
  - 6: okno `[start, end)` także dla wyjścia - rebalans z wyjściem dokładnie w `end` (cena = open pierwszej
    świecy następnego okna) nie należy do okna, decay IC tak samo; funding od ekspozycji w chwili rozliczenia
    (cena rozliczenia / cena wejścia), zgodnie z paper.
- `BacktestResult.weights` (R×N): wagi docelowe z chwili rebalansu. Testy porównują je wprost z wagami konta
  i między panelem oryginalnym a podmienionym po *t*. `BacktestResult.held`: wagi wykonane (po zleceniach,
  które nie przeszły) - od nich liczony jest wynik, obrót i funding.
- Testy chroniące silnik:
  - `test_quant_formula.TestNoLookAhead`: 1000 losowych wzorów, podmiana danych po chwili t nie zmienia
    wyniku do t; test pada, gdy któryś operator albo zmienna DSL-a nie został w nim użyty;
  - `test_quant_lookahead`: brak look-ahead w całym potoku (ekspozycje na faktory, neutralizacja, wagi,
    wynik backtestu). Przyszłość po wierszu *k* zastępuje szum z ~20% brakujących świec i losowym
    uniwersum; wagi docelowe każdego rebalansu z sygnałem do *k* włącznie (także w samym *k*) muszą być
    identyczne, a wykonanie (obrót, wagi wykonane) - gdy cena wejścia *t+1* ≤ *k*. Do tego zgodność backtest - konto: wagi z `build_targets` = `BacktestResult.weights`
    (`atol=1e-15`) i odtwarzają wynik brutto rebalansu;
  - `test_quant_golden`: metryki baseline'ów na deterministycznym panelu (z późnym listingiem, delistingiem,
    dziurami i zmiennym fundingiem) vs snapshot `tests/unit/data/quant_golden.json`. Zmiana liczb bez
    podbicia `ENGINE_VERSION` = czerwony CI z tabelą różnic; po świadomej zmianie
    `QUANT_GOLDEN_UPDATE=1 python -m unittest tests.unit.test_quant_golden` i commit snapshotu.
- Reżimy: BTC w chwilach rebalansu, średnia 30 okresów i jej nachylenie z 7 okresów (`up` / `down` / `side`);
  flaga `single_regime`, gdy Sharpe > 0 tylko w jednym reżimie (min. 30 okresów).
- `icir` jest liczony per okres rebalansu (nie rocznie), stąd próg 0,1 zamiast 0,3.
- DEV wzoru zaczyna się dopiero po jego warmupie (pierwszy uniwersum ≥ 5 kontraktów + najdłuższe okno), żeby
  coverage i Sharpe nie karały wzoru za brak historii.
- Sito: `Parse → Dedupe → Backtest → Sanity → Dev → Validation`. Sanity na DEV: `coverage ≥ 0,8`,
  `turnover ≤ 0,6`, `n_periods ≥ 180`. `max_corr_active` dochodzi z rejestrem (F3), HOLDOUT przy promocji (F3):
  panel sita kończy się przed początkiem HOLDOUT.
- Księga prób: `N` dla deflated Sharpe = liczba **różnych** wzorów (fingerprint) ocenionych w **dowolnej**
  wersji silnika (na tych samych danych to nadal były próby), wariancja z `sr_period` DEV ostatniej oceny
  każdego - tylko z **bieżącej** wersji (Sharpe'y różnych mechanik nie są porównywalne). Powtórna ocena tego
  samego wzoru (baseline'y, backtest na żądanie) dopisuje próbę, ale nie zawyża `N`. Generatory (`random`,
  później `llm`) mają dedupe z księgą bieżącej wersji: wzór oceniony tylko starszym silnikiem dostaje nową
  ocenę. Historia prób wszystkich wersji zostaje w `quant_trials` do audytu.
- HOLDOUT przy promocji zapisuje się z `engine_version`. Gdy wzór ma już użyty HOLDOUT (`holdout_checked_at`)
  z innej (albo nieznanej) wersji silnika niż bieżąca, rejestr nie promuje go automatycznie (powód
  w `waiting`, decyzja człowieka): nowy HOLDOUT nie byłby już ślepy, a stary pochodzi z innej mechaniki niż
  DEV. Sprawdza to **przed** wywołaniem researchu, więc taki wzór nie ładuje ani nie zapisuje HOLDOUT. HOLDOUT
  liczy się i zapisuje tylko przy pierwszym użyciu (`promotion_metrics(..., holdout_for=...)`); ponowna próba
  w tej samej wersji przelicza DEV i korelacje, a decyduje z zapisanego HOLDOUT.
- Raporty offline (nocny, eksperyment) liczą deflated Sharpe po ocenie całej paczki, z jednego zbioru prób
  (`offline.batch_deflated_sharpe`) - wynik nie zależy od kolejności wzorów; `report.json` podaje N prób.
  Produkcyjne sito liczy go w trakcie, bo księga rośnie między przebiegami.
- Generatory w F2: `baseline` (17 wzorów ręcznych, w tym 4 względem BTC: `btc_returns`, `resid_returns`), `random` (losowe drzewa z gramatyki, seed), `adhoc`
  (`POST /quant/formulas/backtest`). Przebiegi w `quant_generation_runs` (docelowo tabela modułu generator).
- Taski `quant_tasks.research_run` i `quant_tasks.formula_backtest` na `analysis_queue` (CPU, jak fit modeli
  harmonicznych); osobna `quant_queue` dopiero, gdy research zacznie blokować analizy.
- REST: `POST /quant/research/runs` (admin), `GET /quant/research/runs[/{id}]`, `GET /quant/trials`,
  `GET /quant/trials/stats`, `POST /quant/formulas/backtest` (202), `GET /quant/backtests/{fingerprint}`.

---

## 7. Protokół oceny: jak nie oszukać samego siebie

To najważniejsza sekcja: tu ten typ systemów zwykle się wykłada.

### Podział czasu

```
 ──────────────────────────────────────────────────────────────────────────────▶ czas
 │◀────────── DEV (selekcja) ──────────▶│◀── VALIDATION ──▶│◀── HOLDOUT ──▶│ dziś
                                         T-210d             T-90d
```

- **DEV**: wszystko do *T−210 dni*. Na tym LLM dostaje informację zwrotną (metryki), na tym się iteruje.
- **VALIDATION**: *T−210d … T−90d* (`QUANT_VALIDATION_DAYS=120`). Kandydat musi przejść progi także tutaj.
  LLM widzi tylko „przeszedł / nie przeszedł”, **nigdy liczb**, żeby nie dopasowywał się do tego okresu.
- **HOLDOUT**: ostatnie 90 dni (`QUANT_HOLDOUT_DAYS`, sekcja 19). Sprawdzane tylko przy promocji do
  `paper`, raz na wzór. Wynik trafia do rejestru, ale nie do promptu.
- Okna przesuwają się z czasem (walk-forward). Holdout zawsze jest „świeży”.

### Wiedza LLM-a o przeszłości

Model zna historię rynku sprzed swojej daty odcięcia wiedzy (np. „SOL urósł w 2023”). Wzory mogą się do
niej nieświadomie dopasowywać. Dlatego:

- Konfiguracja trzyma `LLM_KNOWLEDGE_CUTOFF` per model. **Tylko wyniki po tej dacie** liczą się do decyzji
  o promocji. Okres sprzed niej to tylko sanity check.
- Ostatecznym testem jest **paper trading na żywo** (min. 60 dni przed live), którego żaden model nie mógł widzieć.
- Prompt nie zawiera nazw symboli ani dat. Wzory działają na anonimowym panelu.

### Korekta za wielokrotne testowanie

- Każdy oceniony kandydat ląduje w `quant_trials`, także odrzucony na parserze. Liczba prób `N` rośnie
  monotonicznie i nigdy się nie zeruje.
- `deflated_sharpe` (Bailey & López de Prado) używa `N`, wariancji Sharpe'ów prób, skośności i kurtozy.
  Promocja wymaga `DSR > 0,95` (prawdopodobieństwo, że prawdziwy Sharpe > 0).
- Dodatkowo t-stat IC > 3 (zamiast klasycznego 2) jako prosty, konserwatywny próg.

### Progi akceptacji (domyślne, do kalibracji)

| Etap | Warunki |
|------|---------|
| `candidate → backtested` | parsuje się, `coverage > 0,8`, `turnover < 0,6`, nie duplikat (`formula_hash`) |
| `backtested → validated` | DEV: `rank_ic_mean > 0,02`, `icir > 0,1` (per okres rebalansu, ≈ 1,9 rocznie), `sharpe_net > 1,0`; VALIDATION: `sharpe_net > 0,5` i ten sam znak IC; `max_corr_active < 0,7` |
| `validated → paper` | HOLDOUT: `sharpe_net > 0`; `deflated_sharpe > 0,95`; wolny slot **albo** lepszy od najsłabszego aktywnego o ≥ 0,3 Sharpe'a |
| `paper → live` | ≥ 60 dni paper (`QUANT_MIN_PAPER_DAYS`); realny IC na żywo > 0 i w 1σ od backtestu; **ręczna akceptacja admina** |

### Baseline'y (bez nich nie wiadomo, czy LLM coś daje)

- **Wzory ręczne**: 10–20 klasycznych (momentum 7d/30d, reversal 24h, low-vol, funding carry, volume shock).
- **Generator losowy / genetyczny**: losowe drzewa z tej samej gramatyki o tej samej złożoności, w tej
  samej liczbie prób dziennie, przez to samo sito.
- **Pytanie kontrolne**: czy wzory LLM-a przechodzą sito częściej niż losowe i czy lepiej działają na
  paper? Jeśli nie, LLM jest drogim generatorem losowym i warto to wiedzieć wcześnie.

### Kalibracja sita i raport nocny (`.github/workflows/quant-nightly.yml`)

Oba bez bazy, przez `research/offline.py` (ten sam `SieveContext`, `default_stages` i progi co produkcja;
panel obcięty przed HOLDOUT). Zależności z `tox -e quant-nightly`.

- **Kalibracja Monte Carlo** (`research/calibration.py`): rynki syntetyczne (czynnik rynkowy z betami,
  szum idiosynkratyczny, funding) bez przewidywalności. 17 baseline'ów + 40 losowych wzorów na 4 panelach;
  każdy zwalidowany to fałszywy alarm (próg: ≤ 5%). Na tych samych rynkach wszczepiony sygnał o znanym IC
  (pole `trades`, AR(1) 0,95, dryf następnego dnia): czułość `rank(trades)` per IC (0,02 / 0,03 / 0,04 /
  0,06), przy IC 0,06 ≥ 75%; kontrola `-rank(trades)` nigdy. Naruszenie = czerwony przebieg. Pierwszy
  pomiar (1 panel): 0 / 27 fałszywych alarmów, IC 0,02 odpada na `dev_rank_ic` (granica progu), od 0,04
  wykrywany zawsze.
- **Raport na prawdziwych danych** (`src/quant/nightly.py`): archiwa miesięczne Binance Data Vision
  (`src/api/exchanges/binance_data_vision.py`, cache na dysku i w `actions/cache`; działa z runnerów w USA,
  gdzie /fapi zwraca 451) dla stałej listy 40 kandydatów; uniwersum w czasie tym samym `select_members` co
  produkcja (`market_data/adapters/data_vision.py`). HOLDOUT nie jest nawet pobierany. 17 baseline'ów +
  30 losowych wzorów (seed 42), raport DEV / VALIDATION + etapy odrzuceń + sumy SHA-256 archiwów. Nie pada
  na wynikach - to regresja silnika na prawdziwych danych (archiwa zmieniają się raz w miesiącu).
- **Ręczny eksperyment** (`src/quant/experiment.py`, `.github/workflows/quant-experiment.yml`, tylko
  `workflow_dispatch`): własne wzory DSL (rozdzielone `;`, opcjonalnie `nazwa: wzór`, do tego baseline'y)
  na tym samym oknie danych co raport nocny (`nightly.research_window`), z wybranym ostatnim miesiącem,
  długością historii i kosztami. Wszystkie wzory jednego przebiegu dostają ten sam panel, uniwersum
  i koszty. Liczone są tylko DEV i VALIDATION - HOLDOUT nie jest pobierany i zostaje dla promocji.
  Artefakty: `report.md`, `report.json` (metryki, fingerprint, ustawienia, wersja silnika, sumy SHA-256)
  i `series.csv` (per rebalans: brutto, funding, koszt, netto, obrót, kapitał).

---

## 8. Generator (LLM)

### Interfejs (niezależny od dostawcy)

```python
class FormulaGenerator(Protocol):
    async def propose(self, context: GenerationContext, n: int) -> List[Proposal]: ...

@dataclass
class Proposal:
    formula: str          # tekst DSL
    hypothesis: str       # 1-3 zdania: dlaczego miałoby działać
    family: str           # momentum | reversal | volatility | volume | funding | mixed
    parent_hash: str|None # gdy to mutacja istniejącego wzoru
```

Implementacje: `LLMFormulaGenerator` (dostawca z konfiguracji: Anthropic albo istniejący OpenAI w
`src/api/llms/`), `RandomFormulaGenerator` (baseline), `ManualFormulaGenerator` (wzory z API).
Wszystkie trzy przechodzą przez **to samo** sito.

### Kontekst w prompcie

Liczony deterministycznie, mały (kilka tysięcy tokenów):

- specyfikacja DSL-a: operatory, okna, ograniczenia; wygenerowana z kodu walidatora, więc zawsze aktualna;
- aktywne wzory z metrykami DEV i z paper;
- ostatnie ~30 prób z wynikami DEV i powodem odrzucenia (także błędy parsera, żeby model się uczył składni);
- skrót reżimu rynku: zmienność, korelacja przekrojowa, trend BTC, średni funding (liczby, bez nazw),
  z ostatnich 30 dni **DEV**: okno kończy się przed początkiem VALIDATION (`walk_forward(...).validation.start`).
  Gdyby prompt widział reżim VALIDATION, LLM mógłby dopasować wzór do okresu, na którym sito go potem
  sprawdza (test `test_market_context_ends_before_validation`);
- zadanie: np. „4 mutacje najlepszych + 4 nowe pomysły z rodzin, których brakuje w portfelu”.

**Czego nie ma w prompcie**: nazw symboli, dat, liczb z VALIDATION/HOLDOUT, newsów (na start; newsy to
osobny, późniejszy eksperyment z wyraźną ochroną przed prompt injection).

### Wyjście

Structured output (JSON Schema / tool call) z listą `Proposal`. Każda propozycja przechodzi przez parser;
błędna jest zapisywana jako próba z `status = 'rejected_parse'`, nie znika.

### Koszt i limity

- `QUANT_LLM_DAILY_BUDGET_USD` (twardy limit), tokeny i koszt zapisywane w `quant_generation_runs`.
- Jedno wywołanie dziennie, 8–20 propozycji. Retry tylko przy błędzie sieci, nigdy „aż wyjdzie dobry wzór”.
- Model w konfiguracji (`QUANT_LLM_PROVIDER`, `QUANT_LLM_MODEL`) razem z `LLM_KNOWLEDGE_CUTOFF`.
  Zmiana modelu = nowa seria w rejestrze (jak `params version` w setupach).

### Implementacja (F3)

- Dostawca: **oba, domyślnie OpenAI** (`QUANT_LLM_PROVIDER=openai|anthropic`, decyzja 2026-12-04).
  Klienci są wspólni dla projektu i tworzeni przez `ApiFabric`: `OpenaiAPI.complete_structured`
  (`src/api/llms/openai.py`, Chat Completions z `response_format` `json_schema` strict, domyślnie `gpt-4o`)
  i `AnthropicAPI.complete_structured` (`src/api/llms/anthropic.py`, Messages API z `output_config.format`
  i `effort: medium`, domyślnie `claude-opus-5-5`; wymuszony `tool_choice` zwraca 400 na nowych modelach,
  więc structured output idzie przez `output_config`; server-side fallback przy odmowie,
  `fallbacks: "default"`). Oba zwracają `StructuredCompletion` (dane, model, który odpowiedział, usage, błąd).
  Port `LLMClient` generatora implementuje jeden adapter `StructuredLLM` (`generator/adapters/llm.py`):
  koszt wg cennika modelu, który odpowiedział, i `GeneratorError` z usage przy odmowie / obcięciu / złym JSON-ie.
  Paczka `anthropic==2.17.0` w `tox.ini`, SDK ładowane leniwie w `AnthropicAPI`.
- `BudgetGuard` sprawdza koszt dzisiejszych przebiegów (`quant_generation_runs.cost_usd`) przed wywołaniem.
  Koszt zapisuje się także, gdy odpowiedź jest nieużywalna (odmowa, obcięcie, zły JSON).
- `PromptContextBuilder`: spec DSL-a, aktywne wzory (hash, rodzina, DEV), ostatnie 30 prób LLM-a z powodem
  odrzucenia (odrzucenie na VALIDATION bez liczb), reżim rynku z **30 dni przed HOLDOUT**, zadanie (połowa
  mutacji z `parent_hash`, reszta z brakujących rodzin). `context_hash` = sha256 promptu.
  `GET /quant/generator/context` pokazuje prompt bez wywołania.
- Propozycje spoza schematu → próba `stage = 'schema'`; `parent_hash` spoza kontekstu → `null`.
- Grupa kontrolna: po każdym przebiegu LLM-a tyle samo wzorów losowych (seed = dzień) przez to samo sito;
  porównanie w `GET /quant/trials/stats` (`generators.llm` vs `generators.random`).
- `LLM_KNOWLEDGE_CUTOFF` per model w `params_json` przebiegu (`QUANT_LLM_KNOWLEDGE_CUTOFF` nadpisuje).
  HOLDOUT (ostatnie 90 dni) leży po dacie odcięcia obu domyślnych modeli.
- Cron `_run_quant_generate` (01:00 UTC) jest dodany **wyłączony**: włącza się w panelu cron po ustawieniu
  klucza i budżetu. Sekret `ANTHROPIC_API_KEY` w k8s / Jenkinsie trzeba dodać przed przełączeniem na Anthropic.

---

## 9. Rejestr i cykl życia wzoru

```
           parse ok           progi DEV+VAL          HOLDOUT, DSR, slot         60 dni + admin
 proposed ─────────▶ backtested ─────────▶ validated ──────────────▶ paper ──────────────▶ live
    │                    │                     │                       │                     │
    ▼                    ▼                     ▼                       ▼                     ▼
 rejected_parse      rejected              expired (nie         retired (monitor,      retired
 duplicate                                 dostał slotu         gorszy od nowego,      (monitor / admin)
                                           w 14 dni)            admin)
```

- **Sloty**: maks. 5 wzorów `paper` i 5 `live`. Nowy wzór wchodzi na wolny slot albo wypiera najsłabszego,
  jeśli jest lepszy o margines (histereza). Maks. **jedna podmiana na tydzień** na portfel, co ogranicza churn.
- Każda zmiana stanu to wiersz w `quant_formula_events` (kto / co / dlaczego / metryki w chwili decyzji),
  tak jak `trading_events`. `GET /quant/formulas/{id}/trace` pokazuje pełną historię.
- Wzór jest niemutowalny. „Poprawka” LLM-a to nowy wzór z `parent_hash`, więc da się odtworzyć genealogię.

### Implementacja (F3)

- `src/quant/registry`: `TRANSITIONS` (tablica `(z, do) -> guard`), `SlotPolicy`, `RegistryService`; tabele
  `quant_formulas`, `quant_formula_events`, `quant_outbox`. Status + zdarzenie + outbox w jednej transakcji,
  `UPDATE ... WHERE status = <poprzedni>` chroni przed równoległą zmianą.
- Do rejestru trafia każdy wzór, który się sparsował i przeszedł przez sito w przebiegu generatora (`baseline`,
  `random`, `manual`, później `llm`) - jako `validated` albo `rejected`. Backtest na żądanie (`adhoc`) zapisuje
  tylko próbę. Research oddaje werdykty przez port `VerdictSink`, nie importuje modułu registry.
- Ponowna ocena zmienia status (`rejected/expired → validated`, `validated → rejected`). Wzór odrzucony na
  HOLDOUT nie wraca: HOLDOUT sprawdza się **raz na wzór**, wynik jest zapamiętany w `metrics_json`.
- Promocja (`_run_quant_promote`, codziennie 01:30 UTC): wygaszanie po 14 dniach, potem w kolejności DEV
  Sharpe'a: bramka HOLDOUT (`sharpe_net > 0`) i `deflated_sharpe > 0,95` z bieżącym N → albo `rejected`;
  `max_corr_active ≤ 0,7` (średnia przekrojowa korelacja rangowa score'ów w rebalansach DEV + VALIDATION,
  wartość bezwzględna) → inaczej czeka; slot albo podmiana najsłabszego. **Jedna promocja na przebieg**, żeby
  korelacja następnego kandydata liczyła się już z nowym aktywnym. `max_corr_active` przeniesione z
  `backtested → validated` do promocji, bo zależy od aktualnego zestawu aktywnych.
- `paper → live` tylko ręcznie (admin): guard 60 dni na paper (`QUANT_MIN_PAPER_DAYS`) i wolny slot live. Porównanie z wynikami
  na żywo (IC live w 1σ od backtestu) dochodzi z modułem `monitor`.
- Outbox: `formula.promoted` (→ paper, → live) i `formula.retired`. Wysyłkę (e-mail) robi `monitor` (F4);
  `execution` nie potrzebuje zdarzeń - aktywne wzory czyta z rejestru przy każdym rebalansie.

---

## 10. Portfel i ryzyko

### Od score'ów do wag

Dla każdego aktywnego wzoru *k* w chwili *t*:

1. `s_k = winsorize(zscore(score_k[t]), 3)`: porównywalna skala między wzorami;
2. łączenie: `s = Σ α_k · s_k`, gdzie `α_k` ∝ `max(icir_k, 0)` z paper (na start: równe wagi);
3. neutralizacja: reszta z regresji przekrojowej `s` na `[1, ekspozycje]` (wyraz wolny = neutralność
   dolarowa). Domyślnie faktor `market` (beta do BTC, Blume-adjusted); konto wybiera listę w
   `settings.neutralize` (`market`, `size`, `momentum`, `volatility`; pusta = tylko demean). Kroki 1-3 to
   jedna funkcja `portfolio_signal`, wspólna dla backtestu i konta;
4. wagi surowe: `w = s / Σ|s|` × `gross_leverage`;
5. vol targeting: skalowanie do `target_vol_annual` z 30-dniowej kowariancji (shrinkage Ledoit-Wolf);
6. limity: `|w_i| ≤ max_weight`, `Σ|Δw| ≤ max_turnover`, minimalna zmiana pozycji
   (`min_trade_notional`, żeby nie mielić drobnicą).

Ta sama funkcja `portfolio.weights(...)` liczy wagi w backteście i na żywo.

### Ustawienia ryzyka

`RiskSettings` dostaje nowe pola portfelowe (z opisem, zakresem i wartością domyślną, jak obecne
`RISK_FIELDS`), aktywne tylko dla kont `strategy = 'formula'`:

| Pole | Domyślnie | Opis |
|------|-----------|------|
| `gross_leverage` | 1,0 | suma |wag|; 1,0 = 50% long + 50% short |
| `max_weight` | 0,10 | maks. udział jednego aktywa |
| `target_vol_annual` | 0,20 | docelowa roczna zmienność portfela |
| `max_turnover` | 0,5 | maks. Σ|Δw| na rebalans |
| `min_trade_notional` | 10 USDT | poniżej - brak zlecenia |
| `rebalance_hours` | 24 | co ile godzin rebalans |

Istniejące pola, które działają bez zmian: `daily_loss_limit_pct`, `max_drawdown_stop_pct`, `fee_pct`,
`slippage_pct`, `leverage` (dźwignia giełdowa na symbol), kill switch.

`POST /trading/risk/preview` dostaje wariant dla kont portfelowych: replay wag z backtestu aktywnych wzorów.

### Implementacja (F4)

- `src/quant/portfolio/combine.py`: `normalize`, `formula_alphas`, `combine_scores`, `ledoit_wolf`,
  `vol_target`, `limit_turnover`, `build_targets` (pełny potok); kroki 3-4 i `max_weight` to ta sama
  `target_weights`, której używa backtest. Vol targeting ma górny limit `max_gross` (domyślnie 2,0).
- Pierwsze budowanie portfela (brak pozycji) idzie bez limitu obrotu - inaczej trwałoby kilka dni.
- Ustawienia portfela i wykonania nie są w `RiskSettings` (to model kont setupów), tylko w
  `FormulaAccountSettings` (`PortfolioSettings` + `ExecutionSettings` + `formula_statuses`), zapisywanym w
  `risk_json` konta `formula`. `POST /trading/risk/preview` dla kont portfelowych - później (F6).

---

## 11. Wykonanie: paper i Binance Futures

### Rebalans

```
targets(t)  ──▶  bieżące pozycje (z trading_positions / z giełdy po reconcile)
                         │
                         ▼
            Δqty_i = (w_i · equity / price_i) - qty_i   →  zaokrąglenie do SymbolRules
                         │
          ┌──────────────┴───────────────┐
          ▼                              ▼
  najpierw zmniejszenia            potem zwiększenia
  (reduceOnly MARKET)              (MARKET, sprawdzenie marginu)
```

- Kolejność „najpierw redukcje” zwalnia margin przed nowymi pozycjami.
- Paper: wypełnienie po **otwarciu następnej świecy 1h** + `slippage_pct`, opłata `fee_pct` (funkcje z
  `paper_exchange`), funding z prawdziwych rozliczeń (8 h / 4 h / 1 h) naliczany do equity.
- Testnet / live: `BinanceFuturesExchange.place` z idempotentnym `client_order_id` =
  `q{account}-{rebalance_id}-{symbol}`, więc powtórzony task nie zdubluje zleceń. Przed rebalansem i po nim
  wykonywany jest `reconcile` (giełda wygrywa, rozbieżności idą do `trading_events`, jak teraz).
- Rebalans jest **transakcją logiczną**: wiersz `quant_rebalances` (status `planned → executing → done |
  partial | failed`) z wagami docelowymi, zleceniami i odchyleniem wykonania od celu.

### Model danych w `trading_*`

- `trading_accounts.strategy`: `'setups'` (dotychczasowe) | `'formula'`. Silnik setupów pomija konta
  `formula`, a `quant/execution` pomija `setups`.
- `trading_positions` dla kont `formula`: jedna pozycja netto na symbol, bez SL/TP, `signal_id = NULL`,
  `rebalance_id` w nowej kolumnie.
- Equity snapshots, `trading_events` i kill switch bez zmian. Frontendowe widoki konta działają od razu
  dla obu typów.

### Bezpieczniki

- Kill switch konta zatrzymuje rebalans i (opcjonalnie) zamyka wszystko.
- Jeśli dzisiejsze wagi różnią się od wczorajszych o więcej niż `2 × max_turnover`, wykonywane jest tylko
  `max_turnover`, a reszta czeka na kolejny rebalans. Chroni to przed błędem danych.
- Brak świeżych barów (> 2h opóźnienia) albo pokrycie uniwersum < 80% oznacza brak rebalansu i zdarzenie `stale_data`.

### Implementacja (F4, paper)

- `src/quant/execution`: `plan_rebalance` (czysta funkcja; przejście przez zero = dwa zlecenia `-r` / `-i`,
  zamknięcie do zera zawsze, nawet poniżej `min_trade_notional`), `PaperVenue` (port `ExecutionVenue`),
  guardy jako łańcuch (`KillSwitchGuard`, `StaleDataGuard`, `DailyLossGuard`, `TurnoverSpikeGuard`),
  `ExecutionService.rebalance_all` (`_run_quant_rebalance`, 00:05 UTC).
- **Odstępstwo od modelu danych**: pozycje netto są w `quant_positions` (PK konto + symbol), wypełnienia w
  `quant_fills` (`client_order_id` UNIQUE), a nie w `trading_positions` - tamta tabela ma `signal_id`, `sl`,
  `tp` jako NOT NULL i obsługuje sygnały setupów. Wspólne zostają: `trading_accounts` (`strategy`, migracja
  10), `trading_equity`, `trading_events`, kill switch. Silnik setupów pomija konta `formula`.
- Cena wypełnienia paper = close ostatniej zamkniętej świecy (= open następnej) ± `slippage_pct`.
  Funding: rozliczenia z panelu (`settlement_rates`) między poprzednim a bieżącym rebalansem.
- Gotówka konta jest liczona z pozycji (`starting_equity + Σ(realized − fees + funding)`), nie przyrostowo,
  więc wznowienie przerwanego przebiegu (status `planned` / `executing`) nic nie liczy podwójnie; zlecenia
  wznowionego przebiegu mają te same `client_order_id` i nie są składane drugi raz.
- `TurnoverSpikeGuard` tylko ostrzega (zdarzenie + alert): obrót i tak jest przycięty do `max_turnover` w
  `build_targets`. Drawdown od szczytu ≥ `max_drawdown_stop_pct` włącza kill switch konta.
- Tabele: `quant_rebalances` (UNIQUE konto + slot), `quant_targets` (wagi i wzory z `alpha` per rebalans),
  `quant_positions`, `quant_fills`. Konto: `POST /quant/accounts` (admin).

### Implementacja (F5, testnet)

- `src/quant/execution/binance.py`: `BinanceVenue` na adapterze `src/trading/binance_futures.py` (ten sam
  podpisany klient, filtry symbolu i idempotencja co konta setupów; moduł quant nie czyta przy tym danych
  harmoników). Zlecenie MARKET (`reduceOnly` dla redukcji) z `client_order_id` z planu; przed wystawieniem
  pytanie giełdy o ten id, więc zlecenie przyjęte w przerwanym przebiegu (zgubiona odpowiedź) nie idzie drugi
  raz. Ilość, średnia cena i prowizja (`userTrades`) pochodzą z giełdy.
- Symbol, którego giełda nie ma (testnet ma mniej kontraktów niż mainnet) dostaje nieosiągalne minimum -
  plan go pomija (`below_exchange_minimum`).
- Reconcile przed planowaniem i po wykonaniu: giełda wygrywa (ilość i cena wejścia z `positionRisk` →
  `quant_positions`), każda rozbieżność → `trading_events` (`reconcile`). Rozbieżność **po** wykonaniu (giełda
  zrobiła co innego, niż zapisaliśmy) → alert `reconcile.mismatch`. Liczby z obu przebiegów są w podsumowaniu
  rebalansu (`reconcile_before`, `reconcile_after`) - to miara kryterium F5.
- Gotówka konta giełdowego = saldo portfela z giełdy; funding nalicza giełda (venue `simulates_funding =
  False`). Kapitał startowy przy tworzeniu konta = saldo.
- Margin: suma |w| ≤ `leverage × margin_buffer` (domyślnie 2 × 0,95), dźwignia ustawiana na symbolu przed
  pierwszym zwiększeniem (margin isolated, one-way). Ten sam limit działa na paper, żeby paper i giełda
  były porównywalne.
- Cena odniesienia (sizing, wycena) pochodzi z panelu (mainnet). Testnet bywa daleko od mainnetu - wypełnienie
  dalej niż `max_fill_deviation_pct` (2%) zapisuje zdarzenie `fill_deviation`.
- Klucz API = jedno konto: pozycja netto na symbolu jest wspólna dla klucza, więc REST nie pozwala założyć
  konta wzorów na giełdzie używanej przez inne aktywne konto (i odwrotnie w `/trading/accounts`).
- Mainnet (`binance_futures`) dla kont wzorów tylko z `QUANT_ALLOW_MAINNET=true`.

---

## 12. Monitoring i emerytura

Codziennie `quant/monitor` liczy dla każdego wzoru `paper` i `live` (wiersz w `quant_formula_daily`):
realne IC (score z wczoraj vs dzisiejsze stopy zwrotu), PnL wkładu wzoru, odchylenie od backtestu.

Reguły emerytury (automatyczne dla `paper`, z alertem i potwierdzeniem dla `live`):

- 30-dniowe kroczące IC < 0 **i** t-stat < −1, czyli sygnał się odwrócił;
- 20-dniowy drawdown wkładu wzoru > 3σ z backtestu;
- korelacja z innym aktywnym wzorem > 0,85 (zostaje lepszy).

Alerty: istniejący mechanizm e-mail (`harmonic_alerts`, szablony HTML) dostaje nowy typ zdarzeń
(`formula.promoted`, `formula.retired`, `rebalance.failed`, `stale_data`).

### Implementacja (F4)

- `src/quant/monitor` (`_run_quant_monitor`, 00:30 UTC): backtest każdego aktywnego wzoru na panelu z
  ostatnich 240 dni; dni od wejścia na paper (pierwszy zapisany dzień albo `status_changed_at`) trafiają do
  `quant_formula_daily` (`ic`, `rank_ic`, `net` - samodzielny wynik wzoru po kosztach, `turnover`). To dane,
  których selekcja nie widziała, więc to "realne IC".
- Reguły (`rules.py`): rank IC z 30 dni (min. 20) < 0 i t < −1; drawdown z 20 dni > 3σ·√20, gdzie σ to
  dzienna zmienność wyniku wzoru sprzed paper (min. 30 dni); korelacja score'ów > 0,85 → odpada niższy
  `score`. Paper → `retired` przez `RegistryService.retire` (aktor `monitor`), live → alert
  `formula.retire_suggested` (bez zmiany statusu; przypomnienie najwyżej raz na 7 dni na wzór,
  `MonitorSettings.suggest_repeat_days`, dopóki warunek trwa).
- `MonitorService.icirs` jest portem `AlphaSource` dla execution: `α_k` ∝ ICIR z ostatnich 30 dni paper
  (min. 10 dni, inaczej równe wagi).
- Raport celu F4: `GET /quant/monitor/report` - per wzór realne rank IC / IC / ICIR / Sharpe / drawdown
  obok DEV / VALIDATION / HOLDOUT z rejestru i `real_vs_dev_rank_ic`.
- Konto vs model (`execution/tracking.py`, w każdym rebalansie): za okres od poprzedniego rebalansu
  (`done` / `partial`) model = Σ w_docelowe · zmiana ceny − funding, realizacja = kapitał przed handlem /
  kapitał po poprzednim handlu − 1. Wynik w `summary.tracking` rebalansu, seria i podsumowanie (wynik
  skumulowany, tracking error, korelacja) w `GET /quant/accounts/{id}/tracking`. Średni |rozjazd| z
  `tracking_window` (7) okresów > `tracking_alert_pct` (0,5% na okres, min. 3 okresy) → zdarzenie
  `tracking_divergence` i alert `tracking.divergence`. Na paper rozjazd jest ~0 (test < 0,02% na okres), więc
  alert oznacza błąd księgowania; na giełdzie mierzy jakość wykonania (pominięte zlecenia, ceny wypełnień).
- Alerty: `AlertDispatcher` czyta `quant_outbox` (zdarzenia rejestru + execution + monitor), wysyła jeden
  mail zbiorczy (tekst + HTML z `src/templates/email/quant_alerts.html`, motyw i loader jak alerty setupów,
  przycisk do `FRONTEND_URL`) na adresy z `QUANT_ALERT_EMAILS` przez `SMTP_*` i oznacza
  zdarzenia jako opublikowane. Bez SMTP albo adresów zdarzenia czekają. Wywoływany na końcu tasków
  rebalansu i monitora.

---

## 13. Harmonogram

Nowe metody `_run_quant_*` w `main_controller_sync.py` (+ wpisy w `METHOD_TO_TASK_MAPPING`), sterowane przez `cron_system_sync_job` (panel cron).
Nowa kolejka Celery `quant_queue` (routing `src.celery_tasks.quant_tasks.*`).

| Proces | Kiedy (UTC) | Co |
|--------|-------------|----|
| `_run_quant_market_data_sync` | co godzinę :02 | katalog kontraktów, świece 1h i funding (kolejka `sync_queue`) |
| `_run_quant_universe_rebuild` | codziennie 00:10 | przeliczenie snapshotów uniwersum (kolejka `sync_queue`) |
| `_run_quant_rebalance` | codziennie 00:05 | sygnały aktywnych wzorów → wagi → rebalans kont `formula` |
| `_run_quant_monitor` | codziennie 00:30 | metryki na żywo, reguły emerytury |
| `_run_quant_generate` | codziennie 01:00 | LLM + random baseline → kandydaci |
| `_run_quant_evaluate` | codziennie 01:15 | backtesty kandydatów (fan-out), progi, promocje do `paper` |

Kolejność ma znaczenie: rebalans korzysta z wzorów zatwierdzonych **wczoraj**. Nowy wzór wchodzi do
portfela najwcześniej następnego dnia, więc nie ma szansy wpłynąć na decyzję w tym samym cyklu.

---

## 14. Baza danych

Nowe migracje (`Migration(n, ...)`). Wszystkie czasy w ms UTC, jak w reszcie projektu.

```sql
-- market_data
quant_bars        (symbol text, open_time bigint, open, high, low, close, volume, quote_volume double precision,
                   trades int, taker_buy_quote_volume double precision, PRIMARY KEY (symbol, open_time))
quant_funding     (symbol text, funding_time bigint, rate double precision, PRIMARY KEY (symbol, funding_time))
quant_contracts   (symbol text PRIMARY KEY, base, quote, status text, onboard_date bigint, tracked boolean)
quant_universe    (snapshot_time bigint, symbol text, rank int, quote_volume double precision,
                   PRIMARY KEY (snapshot_time, symbol))

-- generator
quant_generation_runs (id serial, created_at bigint, generator text, provider text, model text,
                       context_hash text, prompt_tokens int, output_tokens int, cost_usd numeric,
                       n_proposed int, n_valid int, error text NULL)

-- registry
quant_formulas    (id serial, formula_hash text UNIQUE, formula text, canonical text, family text,
                   hypothesis text, parent_hash text NULL, generation_run_id int NULL,
                   status text, slot int NULL, dsl_version int, created_at bigint, status_changed_at bigint)
quant_formula_events (id serial, formula_id int, at bigint, kind text, from_status text, to_status text,
                      actor text, reason text, metrics_json jsonb)
quant_outbox      (id bigserial, at bigint, topic text, payload_json jsonb,
                   published_at bigint NULL)                       -- transactional outbox (sekcja 20)

-- research
quant_trials      (id serial, formula_id int NULL, formula_hash text, generation_run_id int, at bigint,
                   outcome text, reject_reason text NULL)          -- księga prób: N dla deflated Sharpe
quant_backtests   (id serial, formula_id int, period text, -- dev | validation | holdout | year:2024 | regime:up
                   start_time bigint, end_time bigint, metrics_json jsonb, equity_json jsonb NULL,
                   engine_version int, created_at bigint)

-- portfolio / execution / monitor
quant_targets     (id serial, account_id int, at bigint, weights_json jsonb, formulas_json jsonb)
quant_rebalances  (id serial, account_id int, target_id int, status text, planned_at bigint,
                   done_at bigint NULL, deviation double precision NULL, detail_json jsonb)
quant_formula_daily (formula_id int, day date, ic double precision, rank_ic double precision,
                     pnl_contrib double precision, PRIMARY KEY (formula_id, day))

-- zmiany w istniejących
ALTER TABLE trading_accounts  ADD COLUMN strategy text NOT NULL DEFAULT 'setups';
ALTER TABLE trading_positions ADD COLUMN rebalance_id int NULL;
```

Janitor: `quant_backtests.equity_json` starsze niż 90 dni dla odrzuconych → NULL; `quant_trials` **nigdy**
nie jest kasowane (to podstawa korekty statystycznej).

---

## 15. REST API

`src/controller_rest_domain_quant.py`, `PREFIX = "/quant"`, `TAGS = ["Quant"]`.

| Metoda i ścieżka | Kto | Co |
|------------------|-----|----|
| `GET /quant/formulas?status=` | user | lista wzorów z ostatnimi metrykami |
| `GET /quant/formulas/{id}` | user | szczegóły, backtesty per okres, metryki na żywo |
| `GET /quant/formulas/{id}/trace` | user | historia zdarzeń, genealogia (`parent_hash`) |
| `POST /quant/formulas` | admin | ręczny wzór (przechodzi przez to samo sito) |
| `POST /quant/formulas/validate` | user | parsowanie + wyjaśnienie błędu, bez zapisu (edytor na froncie) |
| `POST /quant/formulas/{id}/backtest` | user | backtest na żądanie (`202` + polling, jak skan harmoników) |
| `POST /quant/formulas/{id}/promote` | admin | `paper → live` (jedyna ręczna promocja) |
| `POST /quant/formulas/{id}/retire` | admin | ręczna emerytura |
| `GET /quant/dsl` | user | specyfikacja DSL-a (operatory, okna, limity), generowana z walidatora |
| `GET /quant/generation-runs` | admin | historia wywołań LLM-a, koszt, odsetek poprawnych |
| `GET /quant/trials/stats` | user | N prób, odsetek przejść per generator (LLM vs random) |
| `GET /quant/universe?at=` | user | uniwersum w danej chwili |
| `GET /quant/accounts/{id}/targets` | user | wagi docelowe vs wykonane, historia rebalansów |
| `POST /quant/bars/backfill` | admin | jednorazowy backfill świec i fundingu |

Konta `formula` tworzy się istniejącym `POST /trading/accounts` z `strategy: "formula"`.

---

## 16. Podział na mikroserwisy

Granice modułów z sekcji 3 to granice przyszłych serwisów. Dziś to funkcje i taski Celery, później
osobne deploymenty z tego samego (lub osobnego) obrazu.

| Serwis docelowy | Z modułu | Posiada tabele | Wystawia | Konsumuje |
|-----------------|----------|----------------|----------|-----------|
| `quant-formula` (biblioteka) | `formula` | - | pakiet Python (`trading-ai-formula`), wersjonowany `dsl_version` | - |
| `market-data` | `market_data` | `quant_contracts`, `quant_bars`, `quant_funding`, `quant_universe` | `GET /bars/panel`, zdarzenie `bars.updated` | Binance fapi |
| `alpha-research` | `research` + `generator` + `registry` | `quant_formulas*`, `quant_trials`, `quant_backtests`, `quant_generation_runs` | `GET /formulas/active`, zdarzenia `formula.promoted/retired` | `market-data`, LLM API |
| `portfolio-execution` | `portfolio` + `execution` + `monitor` | `quant_targets`, `quant_rebalances`, `quant_formula_daily`, `trading_*` | API kont i rebalansów | `market-data`, `alpha-research`, Binance |
| `api-gateway` (dzisiejszy REST) | `controller_rest_domain_*` | users, sessions | REST dla frontu | wszystkie powyższe |

Uwagi praktyczne:

- **Najpierw biblioteka `formula`.** Musi dać identyczne wyniki w `alpha-research` i
  `portfolio-execution`, więc od początku jest czysta, z własnymi testami i `dsl_version`.
- `market-data` to najlepszy pierwszy kandydat do wydzielenia: prosty kontrakt (panel barów), duży ruch
  na DB, a później może obsłużyć także harmoniki zamiast `KlinesSource`.
- Na start wszystko komunikuje się przez wspólnego Postgresa (osobne prefiksy) i Celery. Przy podziale
  każdy serwis dostaje własny schemat, a zdarzenia idą przez RabbitMQ (exchange `quant.events`).
- `portfolio-execution` trzyma klucze giełdowe. Jako osobny serwis z osobnym `ServiceAccount` i
  NetworkPolicy (egress tylko do Binance) zmniejsza promień rażenia, co pasuje do narracji DevSecOps.
- `alpha-research` trzyma klucz LLM-a i nie ma żadnych kluczy giełdowych. Nawet całkowicie
  przejęty generator nie może złożyć zlecenia.

---

## 17. Testy

Wszystkie w `tests/unit/` (bez DB i sieci, jak reszta), na syntetycznych panelach.

- **Parser / walidator**: tabela poprawnych i błędnych wzorów, komunikaty błędów, kanonizacja
  (`a+b` i `b+a` → ten sam hash), limity złożoności.
- **Brak look-ahead (property test, najważniejszy)**: dla losowych poprawnych wzorów i losowego *t*
  podmień wszystkie dane po *t* na szum. Wynik wiersza *t* musi być bit w bit identyczny. Ten sam test
  dla `portfolio.weights` i dla całego backtestu (zmiana przyszłości nie zmienia wag z przeszłości).
- **Operatory**: każdy `ts_*` i przekrojowy względem prostej referencyjnej implementacji w pętli.
- **Backtest**: znane panele z ręcznie policzonym wynikiem (dwa aktywa, stały sygnał, znane koszty
  i funding); wejście najwcześniej na *t+1*, a wagi w *t* nie zależą od istnienia świecy *t+1*.
- **Deflated Sharpe**: wartości referencyjne z publikacji.
- **Portfel**: neutralność, limity wag i obrotu, vol targeting na znanej kowariancji.
- **Rebalans**: fake exchange (jak testy `binance_futures`): kolejność redukcje → zwiększenia,
  idempotencja `client_order_id`, częściowe wykonanie, reconcile.
- **Generator**: fake LLM zwracający mieszankę dobrych, złych i zduplikowanych wzorów; wszystkie lądują
  w `quant_trials` z właściwym `outcome`; limit budżetu przerywa przebieg.

---

## 18. Plan wdrożenia (fazy)

Każda faza to osobny PR (lub kilka) z testami. Fazy F0–F2 nie dotykają pieniędzy ani LLM-a.

| Faza | Zakres | Gotowe, gdy |
|------|--------|-------------|
| **F0 Dane** | `quant/market_data`, klient fapi, `quant_contracts`/`quant_bars`/`quant_funding`/`quant_universe`, backfill 3 lat, sync godzinowy, `GET /quant/market-data/status`, `GET /quant/universe` | panel 30 symboli × 3 lata w DB, uniwersum odtwarzalne w czasie |
| **F1 DSL** | `quant/formula`: parser, walidator, kanonizacja, ewaluator, `GET /quant/dsl`, `POST /quant/formulas/validate` | test braku look-ahead zielony dla 1000 losowych wzorów |
| **F2 Research** | backtester, metryki, protokół okien, deflated Sharpe, księga prób, 17 wzorów ręcznych, generator losowy | raport baseline'ów: które klasyczne wzory w ogóle przechodzą sito na tych danych |
| **F3 Rejestr + LLM** | `quant/registry`, `quant/generator`, cykl dzienny, koszty, API wzorów | 2 tygodnie pracy dziennej; porównanie LLM vs random w `GET /quant/trials/stats` |
| **F4 Paper** | `quant/portfolio`, `quant/execution` (paper), konta `strategy = 'formula'`, monitor, alerty | 60 dni paper; realne IC vs backtest w raporcie |
| **F5 Testnet** | rebalans na Binance Futures testnet, reconcile, bezpieczniki | 30 dni testnetu bez rozbieżności nierozwiązanych przez reconcile |
| **F6 Frontend** | widoki wzorów, genealogii, rebalansów, porównanie generatorów | - |
| ~~**F7 Podział**~~ | wydzielenie `quant-formula` (pakiet) i `market-data` (serwis) - **odłożone** 2026-12-04: jeden deployment i jeden zespół, więc podział dałby koszt (drugi serwis, transfer panelu przez sieć, wersjonowanie DSL) bez zysku. Granice modułów (porty, `wiring.py`) zostają, więc da się to zrobić później (sekcja 16) | - |

Decyzja „czy iść dalej” po **F2** (czy na tych danych da się w ogóle znaleźć coś, co przechodzi sito)
i po **F3** (czy LLM jest lepszy od losowego generatora). Obie odpowiedzi mogą być negatywne i to też
jest cenny wynik.

Fazy F1 i F2 (czysta matematyka, dobrze zdefiniowane testy) dobrze nadają się na issue dla agent factory.
Ograniczenie 600 zmienionych linii na PR wymusza podział na mniejsze kroki.

---

## 19. Decyzje (rozstrzygnięte 2026-12-04)

1. **Rynek i uniwersum: tylko krypto perpy (Binance USDT-M).** Rynek 24/7 daje jednolity panel bez
   kalendarzy sesji, jedna giełda to te same koszty, funding i łatwy short. Akcje / ETF-y miałyby inne
   godziny, koszty i dane; jeśli kiedyś, to jako **osobne uniwersum z własnym sitem**, nigdy w jednym panelu.
2. **Rebalans: co 24h.** Sygnały przekrojowe z barów 1h i dziennym horyzontem prognozy wygasają wolno;
   4h to ~6× większy obrót, a przy ~0,07% kosztu na stronę (fee + poślizg) koszty zjadają typowy IC 0,02-0,05.
   Krótszy rebalans ma sens tylko dla wzoru, który pokaże szybki zanik IC (IC przy opóźnieniu 4h vs 24h) -
   wtedy jako osobne ustawienie konta (`rebalance_hours`), nie zmiana globalna.
3. **Portfel: long/short neutralny dolarowo (demean, suma wag ≈ 0).** Wynik wzoru to ranking względny,
   a IC mierzy właśnie ranking; long-only zamieniłby go w ekspozycję na kierunek BTC i wymieszał alfę z betą.
   Znany kompromis: altcoiny mają betę > 1 do BTC, więc portfel neutralny dolarowo może mieć resztkową betę.
   Neutralizacja bety (krok 3 w sekcji 10) to następne ulepszenie, jeśli raport pokaże korelację wyniku z BTC.
4. **Dostawca LLM**: oba adaptery, domyślnie OpenAI (sekcja 8, F3).
5. **HOLDOUT 90 dni (było 60), paper → live po 60 dniach (było 30).** Przy dziennym rebalansie to 90 i 60
   obserwacji. Błąd standardowy rocznego Sharpe'a z *n* dni to ≈ √(365/n): 2,5 dla 60 dni, 2,0 dla 90 - już
   i tak szeroko, a 60 dni HOLDOUT przepuszczało wzory „Sharpe > 0” prawie losowo. Dzienny rank IC ma odchylenie
   ~0,15-0,2, więc dla IC 0,03 t-stat z 30 dni to ~0,9, a z 60 dni ~1,3: 30 dni nie odróżnia wzoru od szumu przed
   wejściem prawdziwymi pieniędzmi. Paper nic nie kosztuje, więc dłuższe czekanie przed live jest tanie.
   VALIDATION zostaje 120 dni (T−210d … T−90d), DEV traci 30 dni z ~3 lat. Wartości z env:
   `QUANT_HOLDOUT_DAYS`, `QUANT_VALIDATION_DAYS`, `QUANT_MIN_PAPER_DAYS`. Reguły emerytury monitora
   (okno 30 dni, t < −1) zostają: one tylko wyłapują psucie się wzoru, a nie potwierdzają go.

---

## 20. Wzorce projektowe

Wzorce dobrane tak, żeby **kontynuować to, co już jest w backendzie**, a nie wprowadzać drugi styl:
fasady (`DatabaseFacade`, `ApiFacade`), fabryka tabel (`DatabasePostgreSQLFactory`), klasy `*Table` jako
repozytoria, wstrzykiwanie zależności przez konstruktor (`TradingEngine(exchange_factory=..., strength_fn=...)`),
ustawienia jako dataclassy z rejestrem pól (`RiskSettings` + `RISK_FIELDS`), dziennik zdarzeń
(`trading_events`), serwisy wydzielone z orkiestratora (`analysis_services`).

### 20.1 Wzorce przekrojowe (wszystkie moduły)

| Wzorzec | Gdzie | Po co |
|---------|-------|-------|
| **Ports & Adapters (hexagonal), lekko** | każdy moduł: `ports.py` (Protocol), `adapters/`, `service.py` | logika nie wie, czy rozmawia z Postgresem, Binance czy fake'iem w teście; port to przyszły kontrakt REST/gRPC przy podziale na serwisy |
| **Functional core, imperative shell** | `formula`, `research`, `portfolio`, plan w `execution` | obliczenia to czyste funkcje na numpy (łatwe testy, determinizm); I/O tylko na brzegach, w serwisach |
| **Facade (publiczne API modułu)** | `quant/<moduł>/__init__.py` eksportuje tylko serwis i typy domenowe | inne moduły importują wyłącznie stąd; to granica przyszłego serwisu |
| **Constructor injection + composition root** | `quant/wiring.py` buduje graf obiektów dla Celery i REST | jak `TradingEngine` dziś, ale w jednym miejscu; przy podziale każdy serwis ma własny `wiring.py` |
| **Repository** | klasy `Quant*Table(AbstractTable)` | zgodne z obecną konwencją; bez ORM-a |
| **Value Object** | `Bar`, `Panel`, `FormulaNode`, `TargetWeights`, `OrderIntent` (`@dataclass(frozen=True)`) | niemutowalne, porównywalne, bezpieczne do cache'owania |
| **Settings jako dataclass + rejestr pól** | `QuantSettings`, nowe pola `RiskSettings` | ten sam mechanizm co `RISK_FIELDS`: opis, zakres, domyślna, formularz na froncie |
| **Domain events + transactional outbox** | `quant_formula_events`, `quant_outbox` | zdarzenie zapisywane w tej samej transakcji co zmiana stanu; dziś czyta je scheduler, po podziale relay publikuje na RabbitMQ bez zmian w logice |

Układ katalogów modułu:

```
src/quant/<moduł>/
    __init__.py      # fasada: eksport serwisu i typów domenowych, nic więcej
    domain.py        # value objects, enumy, wyjątki domenowe
    ports.py         # Protocol-y zależności (repozytoria, klienci zewnętrzni)
    service.py       # przypadki użycia (orkiestracja, I/O)
    <logika>.py      # czyste funkcje / klasy bez I/O
    adapters/        # cienkie adaptery portów (anti-corruption layer) nad klientami z src/api
```

**Tabele centralnie, jak reszta projektu.** Klasy `Quant*Table(AbstractTable)` leżą w
`src/db/postgresql/tables/quant_<moduł>_table.py`, są eksportowane z `tables/__init__.py` i dostępne przez
`DatabasePostgreSQLFactory.get_quant_<moduł>_table()`. Moduł quant zna tylko swój port (Protocol), a
`wiring.py` wstrzykuje tabelę z fabryki. Tabele importują typy domenowe z `src.quant.<moduł>.domain`
(kierunek zależności db → domena; `src/quant` nie importuje `src/db`).

**Klienci zewnętrzni w `src/api`, nie w modułach.** Jeden klient na zewnętrzne API: LLM
(`src/api/llms/openai.py`, `src/api/llms/anthropic.py`) i Binance USDⓈ-M futures
(`src/api/exchanges/binance_futures.py`), tworzeni przez `ApiFabric`. Adaptery w `quant/<moduł>/adapters/`
tylko tłumaczą odpowiedzi klienta na typy domenowe modułu (`LLMResult`, `Bar`, `Contract`).

**Granice egzekwowane w CI**: `import-linter` z kontraktami „`quant.formula` nie importuje nic z `src`”,
„moduły `quant.*` importują się nawzajem tylko przez fasady”, „tylko `quant.execution` importuje
`src.trading`”, „`quant.generator` nie importuje `src.trading` ani klientów giełd”. Dodatkowy krok lint
w gate PRE-MERGE (wymaga zmiany `tox.ini`, czyli ręcznego PR-a).

### 20.2 `formula`: DSL

| Wzorzec | Zastosowanie |
|---------|--------------|
| **Interpreter** | sedno modułu: gramatyka → AST → ewaluacja na panelu |
| **Composite** | AST to drzewo `Call(op, args)` / `Var(name)` / `Const(value)` / `Window(d)`; liście i węzły mają ten sam typ bazowy |
| **Visitor (przez `match` / `singledispatch`)** | każdy przebieg po drzewie to osobna funkcja: `typecheck`, `canonicalize`, `fingerprint`, `complexity`, `warmup`, `evaluate`, `render`. Bez metod `accept()` w węzłach: węzły to czyste dane, nowy przebieg = nowa funkcja, nie zmiana klas |
| **Registry (table-driven operators)** | jeden słownik `OPERATORS: Dict[str, OperatorSpec]` z nazwą, sygnaturą typów, rodzajem (`ts` / `cs` / `elementwise`), dozwolonymi oknami, implementacją numpy i opisem. Parser, walidator, ewaluator, `GET /quant/dsl` i prompt dla LLM-a czytają **to samo źródło** |
| **Hash-consing (Flyweight)** | identyczne poddrzewa po kanonizacji mają ten sam fingerprint; ewaluator memoizuje wyniki po fingerprincie w ramach jednego panelu |
| **Pratt parser** | parser operatorów z priorytetami; błędy z pozycją w tekście (`ParseError(pos, expected, got)`), które wracają do LLM-a jako informacja zwrotna |

```python
@dataclass(frozen=True)
class OperatorSpec:
    name: str
    kind: Literal["elementwise", "ts", "cs"]
    args: Tuple[ArgType, ...]          # SERIES | WINDOW | SCALAR
    impl: Callable[..., np.ndarray]
    doc: str                            # trafia do GET /quant/dsl i do promptu

OPERATORS: Dict[str, OperatorSpec] = {
    "ts_mean": OperatorSpec("ts_mean", "ts", (SERIES, WINDOW), ts_mean, "średnia z ostatnich d świec"),
    "rank":    OperatorSpec("rank", "cs", (SERIES,), cs_rank, "ranking przekrojowy 0..1"),
    ...
}
```

Nowy operator = jeden wpis + implementacja + test referencyjny. Nic więcej nie trzeba zmieniać.

### 20.3 `market_data`

| Wzorzec | Zastosowanie |
|---------|--------------|
| **Adapter + Anti-Corruption Layer** | `BinanceFapiClient` tłumaczy odpowiedzi Binance (listy list, stringi) na `Bar` / `FundingRate`; nic poza adapterem nie zna formatu Binance |
| **Repository** | `QuantBarsTable.upsert_many`, `panel(symbols, start, end)` |
| **Effective dating (temporal pattern)** | `quant_universe` jako snapshoty z `snapshot_time`; zapytanie „uniwersum w chwili *t*” (ostatni snapshot ≤ *t*) zamiast flag „aktywny” |
| **Read model / materialized view** | `Panel` (macierze `T×N` + maska uniwersum) budowany raz na przebieg i współdzielony przez backtesty; później wynik endpointu `GET /bars/panel` |
| **Idempotent upsert** | sync godzinowy i backfill mogą się nakładać i powtarzać bez skutków ubocznych |

### 20.4 `research`: sito

| Wzorzec | Zastosowanie |
|---------|--------------|
| **Pipeline (Chain of Responsibility)** | kandydat przechodzi przez etapy: `Parse → Dedupe → Sanity (coverage, turnover) → DevGate → ValidationGate → HoldoutGate`. Każdy etap zwraca `Pass` albo `Reject(stage, reason, metrics)`; pipeline zapisuje próbę w `quant_trials` **zawsze**, także przy odrzuceniu |
| **Specification** | progi akceptacji jako składalne predykaty z powodem: `MinMetric("rank_ic_mean", 0.02) & MinMetric("icir", 0.1) & MaxCorrActive(0.7)`. Wynik zawiera listę niespełnionych warunków (do promptu i do UI). Te same specyfikacje służą regułom emerytury w `monitor` |
| **Strategy** | `CostModel` (taker fee + slippage + funding), `SplitPolicy` (`WalkForwardSplit(dev_end=-180d, val_end=-60d)`), `MetricCalculator` w rejestrze metryk (jak operatory) |
| **Template: wersja silnika** | `ENGINE_VERSION` w wynikach backtestu, jak `engine_version` przy patternach: zmiana mechaniki = nowa seria, stare wyniki nie mieszają się z nowymi |

```python
class Stage(Protocol):
    name: str
    def run(self, candidate: Candidate, ctx: EvalContext) -> StageResult: ...

class Sieve:
    def __init__(self, stages: Sequence[Stage], trials: TrialLedger): ...
    def evaluate(self, candidate: Candidate, ctx: EvalContext) -> Verdict:
        for stage in self.stages:
            result = stage.run(candidate, ctx)
            if not result.passed:
                return self.trials.record(candidate, rejected_at=stage.name, result=result)
        return self.trials.record(candidate, passed=True, result=result)
```

### 20.5 `generator`: LLM

| Wzorzec | Zastosowanie |
|---------|--------------|
| **Strategy** | `FormulaGenerator` (Protocol) z implementacjami `LLMFormulaGenerator`, `RandomFormulaGenerator`, `ManualFormulaGenerator`; sito traktuje je identycznie, co umożliwia uczciwe porównanie |
| **Adapter** | `LLMClient` (Protocol: `complete_structured(prompt, schema) -> dict`) z adapterami Anthropic / OpenAI; generator nie zna SDK dostawcy |
| **Factory (z konfiguracji)** | `generator_from_settings(settings)` wybiera dostawcę i model, jak `binance_futures.from_env` |
| **Builder** | `PromptContextBuilder` składa kontekst krok po kroku (spec DSL z rejestru operatorów, aktywne wzory, ostatnie próby, reżim rynku); każdy krok testowalny osobno, a wynik ma `context_hash` do audytu |
| **Decorator** | `BudgetGuard(client, daily_limit_usd)` i `RecordingClient(client, runs_table)` owijają `LLMClient`: limit kosztu i zapis do `quant_generation_runs` bez zmiany logiki generatora |
| **DTO + walidacja schematu** | odpowiedź LLM-a parsowana do `Proposal`; wszystko poza schematem jest odrzucane jako próba `rejected_schema` |

### 20.6 `registry`: cykl życia

| Wzorzec | Zastosowanie |
|---------|--------------|
| **State machine (tablica przejść)** | `TRANSITIONS: Dict[(from, to), Guard]`, a nie klasy stanów GoF; `registry.transition(formula, to, actor, reason)` sprawdza, czy przejście jest dozwolone, wywołuje guard (Specification z 20.4) i zapisuje zdarzenie |
| **Append-only audit log** | `quant_formula_events`; stan w `quant_formulas.status` to projekcja, historia jest pełna (`/trace`) |
| **Transactional outbox** | zmiana statusu + zdarzenie + wpis w `quant_outbox` w jednej transakcji asyncpg |
| **Strategy (polityka slotów)** | `SlotPolicy`: „wolny slot albo lepszy od najsłabszego o margines, maks. 1 podmiana na tydzień”; łatwa do podmiany bez ruszania maszyny stanów |
| **Immutable entity + genealogia** | wzór nigdy nie jest edytowany; mutacja = nowy wiersz z `parent_hash` |

### 20.7 `portfolio`

| Wzorzec | Zastosowanie |
|---------|--------------|
| **Pipeline transformacji (kompozycja czystych funkcji)** | `normalize → combine → neutralize → vol_target → constrain`; każdy krok to `Callable[[Weights, Ctx], Weights]`, a kolejność to lista w konfiguracji |
| **Strategy** | `Combiner` (`EqualWeight`, `IcirWeighted`), `RiskModel` (`SampleCov`, `LedoitWolf`) |
| **Shared kernel** | ta sama funkcja `portfolio_signal()` + `target_weights()` w backteście (`research`) i na żywo (`execution`); test parzystości porównuje wagi wprost |

### 20.7a `risk`

| Wzorzec | Zastosowanie |
|---------|--------------|
| **Strategy + Registry** | `Factor(name, description, fn)`; słownik `FACTORS` to jedyna lista faktorów, ustawienia odwołują się po nazwie (jak `OPERATORS` w `formula`) |
| **Value object** | `RiskSettings` (frozen, walidacja nazw w `__post_init__`) |
| **Cache (memoizacja per panel)** | `ExposureCache`: ekspozycje liczone raz na wiersz i współdzielone przez wszystkie wzory w przebiegu sita i monitora |

### 20.8 `execution`: rebalans

| Wzorzec | Zastosowanie |
|---------|--------------|
| **Plan / Apply (Command)** | `plan_rebalance(targets, positions, prices, rules) -> RebalancePlan` (czysta funkcja: lista `OrderIntent`, najpierw redukcje), potem `apply(plan, venue)`. Plan zapisuje się w `quant_rebalances` przed wykonaniem, jak `terraform plan` przed `apply` |
| **Adapter (Venue)** | `ExecutionVenue` (Protocol: `positions`, `place_market`, `rules`, `reconcile`) z `PaperVenue` (na `paper_exchange`) i `BinanceVenue` (na `BinanceFuturesExchange`); reużycie istniejącego kodu bez jego zmiany |
| **Idempotency key** | `client_order_id = q{account}-{rebalance_id}-{symbol}`; powtórzony task niczego nie dubluje (jak w `LiveTrader.client_id`) |
| **Saga (lekka)** | `planned → executing → done / partial / failed`; nie ma kompensacji wstecz, bo kompensacją jest **następny rebalans** liczony od faktycznych pozycji po reconcile |
| **Reconciliation** | przed i po rebalansie; giełda wygrywa, rozbieżność = zdarzenie (jak teraz w `live.py`) |
| **Guards / circuit breaker** | `KillSwitchGuard`, `StaleDataGuard`, `TurnoverSpikeGuard`, `DailyLossGuard` jako lista Specification sprawdzana przed `apply`; pierwsza porażka zatrzymuje rebalans z powodem w `trading_events` |

### 20.9 `monitor`

| Wzorzec | Zastosowanie |
|---------|--------------|
| **Specification** | reguły emerytury (`RollingIcBelow(0, window=30, t=-1)`, `DrawdownBeyondSigma(3)`, `CorrelatedWith(0.85)`), te same klocki co progi sita |
| **Observer (przez zdarzenia z outboxa)** | alerty e-mail subskrybują zdarzenia `formula.*`, `rebalance.failed`, `stale_data`; monitor nie wie o e-mailach |

### 20.10 Czego świadomie nie używamy

- **ORM-a** (SQLAlchemy itp.): projekt ma spójne `AbstractTable` + asyncpg, drugi styl dostępu do DB
  to tylko koszt.
- **Klasycznego Visitora z `accept()`** i hierarchii klas węzłów: w Pythonie `match` na dataclassach
  jest krótszy i nie wiąże danych z przebiegami.
- **Generycznej szyny zdarzeń / CQRS / event sourcingu jako źródła prawdy**: outbox + tabela zdarzeń
  wystarcza i da się go później podpiąć pod RabbitMQ bez przepisywania.
- **Kontenera DI**: jeden ręczny `wiring.py` jest czytelniejszy i nie wymaga nowej zależności.
- **Jednego orkiestratora „QuantSystem”**: to był problem `TechnicalAnalysis`, który trzeba było
  później rozbijać na `analysis_services`. Tu orkiestracją są osobne taski Celery wołające serwisy
  modułów.
