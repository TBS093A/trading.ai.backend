"""AccountRepository na TradingTable: konta strategy='formula', kapitał (trading_equity), dziennik (trading_events)."""

from typing import Any, Dict, List, Optional


class TradingAccounts:
    def __init__(self, table):
        self.table = table

    async def formula_accounts(self, enabled_only: bool = True) -> List[Dict[str, Any]]:
        return [a for a in await self.table.list_accounts(enabled_only=enabled_only)
                if a.get("strategy") == "formula"]

    async def get(self, account_id: int) -> Optional[Dict[str, Any]]:
        return await self.table.get_account(account_id)

    async def update(self, account_id: int, **fields) -> None:
        await self.table.update_account(account_id, **fields)

    async def snapshot_equity(self, account_id: int, market_time: int, equity: float, cash: float,
                              open_positions: int) -> None:
        await self.table.snapshot_equity(account_id, market_time, equity, cash, open_positions)

    async def equity_before(self, account_id: int, market_time: int) -> Optional[float]:
        return await self.table.equity_before(account_id, market_time)

    async def log_event(self, account_id: int, kind: str, message: str, data: Optional[Dict[str, Any]] = None,
                        market_time: Optional[int] = None) -> None:
        await self.table.log_event(account_id, kind, message, data=data, market_time=market_time)
