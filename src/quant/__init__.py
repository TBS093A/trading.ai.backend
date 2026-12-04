"""
Quant formula engine (docs/design/quant-formula-engine.md) - ścieżka niezależna od harmoników.

Moduły (każdy ma własne tabele quant_* i publiczne API tylko w swoim __init__.py):

- market_data - świece 1h i funding z Binance USDT-M Futures, katalog kontraktów, uniwersum w czasie,
                panel T x N dla wzorów (faza F0)
- formula     - DSL wzorów: parser, walidacja, kanonizacja, ewaluator na panelu (faza F1); czysty,
                bez importów z projektu
- wiring      - składanie zależności (composition root) dla tasków Celery i kontrolerów REST

Żaden moduł quant nie czyta danych harmoników (wzorce, setupy, confluences, model strength).
"""
