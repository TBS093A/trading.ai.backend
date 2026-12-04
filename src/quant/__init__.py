"""
Quant formula engine (docs/design/quant-formula-engine.md) - ścieżka niezależna od harmoników.

Moduły (każdy ma własne tabele quant_* i publiczne API tylko w swoim __init__.py):

- market_data - świece 1h i funding z Binance USDT-M Futures, katalog kontraktów, uniwersum w czasie,
                panel T x N dla wzorów (faza F0)
- formula     - DSL wzorów: parser, walidacja, kanonizacja, ewaluator na panelu (faza F1); czysty,
                bez importów z projektu
- portfolio   - score'y -> wagi docelowe (ta sama funkcja w backteście i na żywo) (faza F2)
- research    - backtest, metryki, protokół DEV / VALIDATION / HOLDOUT, deflated Sharpe, sito z księgą
                prób, baseline'y (faza F2)
- registry    - rejestr wzorów i cykl życia, promocja z HOLDOUT, sloty, outbox (faza F3)
- generator   - propozycje LLM-a (OpenAI / Anthropic), kontekst promptu, limit kosztu (faza F3)
- execution   - rebalans kont strategy='formula': plan zleceń, guardy, PaperVenue (F4), BinanceVenue z
                rekoncyliacją (testnet, F5), pozycje netto
- monitor     - realne IC aktywnych wzorów, reguły emerytury, raport real vs backtest, alerty z outboxu (F4)
- wiring     - składanie zależności (composition root) dla tasków Celery i kontrolerów REST

Żaden moduł quant nie czyta danych harmoników (wzorce, setupy, confluences, model strength).
"""
