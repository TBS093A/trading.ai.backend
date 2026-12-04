from importlib import import_module

_EXPORTS = {
    "TechnicalAnalysisFacade": ".sync_technical_analysis",
    "DatabaseFacade": ".db",
    "ApiFacade": ".api",
    "Exchanges": ".sync_exchanges",
}
__all__ = list(_EXPORTS)


def __getattr__(name):
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module, __name__), name)
    globals()[name] = value
    return value
