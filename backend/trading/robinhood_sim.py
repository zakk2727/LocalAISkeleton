import json
import re
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from core.database import db
from mcp_manager import MCPToolManager

_active_trading_session: ContextVar[Optional[Any]] = ContextVar("_active_trading_session", default=None)

SIM_TRADING_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "sim_get_account",
            "description": "Retrieve the simulated paper-trading account balance, total equity, unrealized P&L, and open positions from Postgres.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sim_place_order",
            "description": "Execute a simulated paper-trading BUY or SELL order priced using live Robinhood market quotes, persist to Postgres for analysis, and update Sector 04 HUD.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Ticker symbol (e.g., NVDA, AAPL, TSLA, SPY, BTC-USD)."},
                    "side": {"type": "string", "enum": ["BUY", "SELL"], "description": "Order direction."},
                    "qty": {"type": "number", "description": "Quantity of shares or coins to buy/sell."},
                    "order_type": {"type": "string", "enum": ["MARKET", "LIMIT"], "description": "Order type (default MARKET)."},
                    "limit_price": {"type": "number", "description": "Optional limit price for LIMIT orders."},
                    "rationale": {"type": "string", "description": "Agent's thesis and reasoning for this simulated trade (saved to Postgres for strategy evaluation)."},
                },
                "required": ["symbol", "side", "qty"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sim_get_order_history",
            "description": "Query past simulated paper-trading orders, fills, realized P&L, and rationales from Postgres for post-trade analysis.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Optional ticker symbol filter."},
                    "limit": {"type": "integer", "description": "Max orders to return (default 25)."},
                },
            },
        },
    },
]

class RobinhoodSimService:
    _mcp: Optional[MCPToolManager] = None
    _last_known_prices: Dict[str, float] = {
        "NVDA": 138.40,
        "AAPL": 228.15,
        "TSLA": 249.80,
        "MSFT": 422.60,
        "SPY": 584.20,
        "BTC-USD": 94250.00,
    }

    @staticmethod
    def bind_session(session: Any):
        return _active_trading_session.set(session)

    @staticmethod
    def reset_session(token) -> None:
        if token is not None:
            _active_trading_session.reset(token)

    @classmethod
    async def ensure_schema(cls) -> None:
        if not db.pool:
            return
        async with db.pool.acquire() as conn:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS public.sim_trading_accounts (
                    account_id text PRIMARY KEY,
                    starting_cash numeric(14, 4) NOT NULL DEFAULT 25000.0000,
                    cash_balance numeric(14, 4) NOT NULL DEFAULT 25000.0000,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now()
                );

                CREATE TABLE IF NOT EXISTS public.sim_trading_positions (
                    account_id text NOT NULL REFERENCES public.sim_trading_accounts(account_id) ON DELETE CASCADE,
                    symbol text NOT NULL,
                    shares numeric(16, 6) NOT NULL DEFAULT 0,
                    avg_cost numeric(14, 4) NOT NULL DEFAULT 0,
                    updated_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (account_id, symbol)
                );

                CREATE TABLE IF NOT EXISTS public.sim_trading_orders (
                    order_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
                    account_id text NOT NULL REFERENCES public.sim_trading_accounts(account_id) ON DELETE CASCADE,
                    session_id text,
                    source text NOT NULL DEFAULT 'ARIA-MCP',
                    symbol text NOT NULL,
                    side text NOT NULL CHECK (side IN ('BUY', 'SELL')),
                    order_type text NOT NULL DEFAULT 'MARKET',
                    qty numeric(16, 6) NOT NULL,
                    fill_price numeric(14, 4) NOT NULL,
                    notional_value numeric(14, 4) NOT NULL,
                    realized_pnl numeric(14, 4) NOT NULL DEFAULT 0,
                    rationale text DEFAULT '',
                    quote_snapshot jsonb DEFAULT '{}'::jsonb,
                    created_at timestamptz NOT NULL DEFAULT now()
                );
                CREATE INDEX IF NOT EXISTS idx_sim_orders_symbol_time
                    ON public.sim_trading_orders (symbol, created_at DESC);

                CREATE TABLE IF NOT EXISTS public.rh_quote_snapshots (
                    id bigserial PRIMARY KEY,
                    symbol text NOT NULL,
                    last_price numeric(14, 4) NOT NULL,
                    raw_payload jsonb DEFAULT '{}'::jsonb,
                    captured_at timestamptz NOT NULL DEFAULT now()
                );
                CREATE INDEX IF NOT EXISTS idx_rh_quotes_symbol_time
                    ON public.rh_quote_snapshots (symbol, captured_at DESC);
                """
            )
            await conn.execute(
                """
                INSERT INTO public.sim_trading_accounts (account_id, starting_cash, cash_balance)
                VALUES ('paper_default', 25000.00, 25000.00)
                ON CONFLICT (account_id) DO NOTHING;
                """
            )

    @classmethod
    def _parse_rh_quote_item(cls, sym_input: str, item: Dict[str, Any], is_crypto: bool) -> Optional[Dict[str, Any]]:
        if is_crypto:
            mark = float(item.get("mark_price") or 0)
            bid = float(item.get("bid_price") or 0)
            ask = float(item.get("ask_price") or 0)
            open_px = float(item.get("open_price") or 0)
            px = mark if mark > 0 else (bid if bid > 0 else ask)
            if px <= 0:
                return None
            return {
                "symbol": sym_input,
                "price": round(px, 4),
                "open_price": round(open_px if open_px > 0 else px, 4),
                "bid_price": round(bid, 4),
                "ask_price": round(ask, 4),
                "raw": item,
            }
        else:
            q = item.get("quote") or item
            last_reg = float(q.get("last_trade_price") or 0)
            last_ext = float(q.get("last_non_reg_trade_price") or 0)
            bid = float(q.get("bid_price") or 0)
            ask = float(q.get("ask_price") or 0)
            prev_close = float(q.get("adjusted_previous_close") or q.get("previous_close") or 0)
            # Prefer extended-hours trade price if populated and regular session isn't active
            state = str(q.get("state") or "active").lower()
            px = last_ext if (last_ext > 0 and state != "active") else (last_reg if last_reg > 0 else last_ext)
            if px <= 0:
                px = bid if bid > 0 else ask
            if px <= 0:
                return None
            return {
                "symbol": sym_input,
                "price": round(px, 4),
                "open_price": round(prev_close if prev_close > 0 else px, 4),
                "bid_price": round(bid, 4),
                "ask_price": round(ask, 4),
                "raw": item,
            }

    @classmethod
    async def fetch_batch_rh_quotes(cls, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        """Batch-fetch equity & crypto quotes in 2 MCP calls and persist snapshots to Postgres."""
        clean_syms = [s.strip().upper() for s in symbols if s.strip()]
        equities = [s for s in clean_syms if "-USD" not in s and s not in {"BTC", "ETH", "SOL", "DOGE", "XRP"}]
        cryptos = [s for s in clean_syms if s not in equities]

        results_map: Dict[str, Dict[str, Any]] = {}

        if cls._mcp is not None and equities:
            try:
                raw_str = await cls._mcp.execute_tool("get_equity_quotes", json.dumps({"symbols": equities}))
                parsed = json.loads(raw_str)
                for item in parsed.get("data", {}).get("results", []):
                    sym = str(item.get("symbol", "")).upper()
                    q_data = cls._parse_rh_quote_item(sym, item, is_crypto=False)
                    if q_data:
                        results_map[sym] = q_data
                        cls._last_known_prices[sym] = q_data["price"]
            except Exception:
                pass

        if cls._mcp is not None and cryptos:
            try:
                raw_str = await cls._mcp.execute_tool("get_crypto_quotes", json.dumps({"symbols": cryptos}))
                parsed = json.loads(raw_str)
                # Map unhyphenated response symbol ("BTCUSD") back to requested symbol ("BTC-USD")
                unhyphen_to_req = {c.replace("-", ""): c for c in cryptos}
                for item in parsed.get("data", {}).get("results", []):
                    raw_sym = str(item.get("symbol", "")).upper()
                    req_sym = unhyphen_to_req.get(raw_sym, raw_sym)
                    q_data = cls._parse_rh_quote_item(req_sym, item, is_crypto=True)
                    if q_data:
                        results_map[req_sym] = q_data
                        cls._last_known_prices[req_sym] = q_data["price"]
            except Exception:
                pass

        # Fallback for any symbol missing from live response & log snapshots to Postgres
        for sym in clean_syms:
            if sym not in results_map:
                fallback_px = cls._last_known_prices.get(sym, 100.0)
                results_map[sym] = {"symbol": sym, "price": fallback_px, "open_price": fallback_px, "raw": {}}

        if db.pool and results_map:
            try:
                async with db.pool.acquire() as conn:
                    for sym, q_data in results_map.items():
                        if q_data.get("raw"):
                            await conn.execute(
                                "INSERT INTO public.rh_quote_snapshots (symbol, last_price, raw_payload) VALUES ($1, $2, $3::jsonb)",
                                sym,
                                q_data["price"],
                                json.dumps(q_data["raw"]),
                            )
            except Exception:
                pass

        return results_map

    @classmethod
    async def fetch_live_rh_quote(cls, symbol: str) -> Dict[str, Any]:
        sym = symbol.strip().upper()
        batch = await cls.fetch_batch_rh_quotes([sym])
        return batch[sym]

    
    @classmethod
    async def get_account_state(cls, account_id: str = "paper_default") -> Dict[str, Any]:
        if not db.pool:
            return {"error": "Database pool unavailable"}

        async with db.pool.acquire() as conn:
            acct = await conn.fetchrow(
                "SELECT account_id, starting_cash, cash_balance FROM public.sim_trading_accounts WHERE account_id = $1",
                account_id,
            )
            pos_rows = await conn.fetch(
                "SELECT symbol, shares, avg_cost FROM public.sim_trading_positions WHERE account_id = $1 AND shares > 0 ORDER BY symbol ASC",
                account_id,
            )

        cash = float(acct["cash_balance"]) if acct else 25000.0
        starting_cash = float(acct["starting_cash"]) if acct else 25000.0
        positions: List[Dict[str, Any]] = []
        total_mkt_val = 0.0
        total_unrealized = 0.0

        for r in pos_rows:
            sym = r["symbol"]
            shares = float(r["shares"])
            avg_cost = float(r["avg_cost"])
            quote = await cls.fetch_live_rh_quote(sym)
            px = float(quote["price"])
            mkt_val = shares * px
            unrealized = (px - avg_cost) * shares
            total_mkt_val += mkt_val
            total_unrealized += unrealized
            positions.append(
                {
                    "symbol": sym,
                    "shares": round(shares, 6),
                    "avg_cost": round(avg_cost, 2),
                    "last_price": round(px, 2),
                    "market_value": round(mkt_val, 2),
                    "unrealized_pnl": round(unrealized, 2),
                }
            )

        equity = cash + total_mkt_val
        return {
            "account_id": account_id,
            "starting_cash": round(starting_cash, 2),
            "cash_balance": round(cash, 2),
            "market_value": round(total_mkt_val, 2),
            "total_equity": round(equity, 2),
            "total_return_pct": round(((equity - starting_cash) / max(1.0, starting_cash)) * 100.0, 2),
            "unrealized_pnl": round(total_unrealized, 2),
            "positions": positions,
        }

    @classmethod
    async def place_order(
        cls,
        symbol: str,
        side: str,
        qty: float,
        order_type: str = "MARKET",
        limit_price: Optional[float] = None,
        rationale: str = "",
        source: str = "ARIA-MCP",
        session_id: Optional[str] = None,
        account_id: str = "paper_default",
    ) -> Dict[str, Any]:
        if not db.pool:
            return {"status": "rejected", "reason": "Database pool unavailable"}

        sym = symbol.strip().upper()
        side_up = side.strip().upper()
        qty_f = float(qty)
        if side_up not in ("BUY", "SELL") or qty_f <= 0:
            return {"status": "rejected", "reason": "Invalid side or quantity"}

        quote = await cls.fetch_live_rh_quote(sym)
        fill_price = float(limit_price) if (order_type == "LIMIT" and limit_price) else float(quote["price"])
        notional = round(fill_price * qty_f, 4)
        order_id = uuid.uuid4()
        realized_pnl = 0.0

        async with db.pool.acquire() as conn:
            async with conn.transaction():
                acct = await conn.fetchrow(
                    "SELECT cash_balance FROM public.sim_trading_accounts WHERE account_id = $1 FOR UPDATE",
                    account_id,
                )
                if not acct:
                    return {"status": "rejected", "reason": f"Account '{account_id}' not found"}

                cash = float(acct["cash_balance"])
                pos = await conn.fetchrow(
                    "SELECT shares, avg_cost FROM public.sim_trading_positions WHERE account_id = $1 AND symbol = $2 FOR UPDATE",
                    account_id,
                    sym,
                )
                cur_shares = float(pos["shares"]) if pos else 0.0
                cur_avg = float(pos["avg_cost"]) if pos else 0.0

                if side_up == "BUY":
                    if cash < notional:
                        return {
                            "status": "rejected",
                            "reason": f"Insufficient paper buying power (${cash:,.2f} vs ${notional:,.2f} needed)",
                        }
                    new_shares = cur_shares + qty_f
                    new_avg = ((cur_shares * cur_avg) + notional) / new_shares
                    new_cash = cash - notional
                    await conn.execute(
                        "UPDATE public.sim_trading_accounts SET cash_balance = $2, updated_at = now() WHERE account_id = $1",
                        account_id,
                        new_cash,
                    )
                    await conn.execute(
                        """
                        INSERT INTO public.sim_trading_positions (account_id, symbol, shares, avg_cost, updated_at)
                        VALUES ($1, $2, $3, $4, now())
                        ON CONFLICT (account_id, symbol)
                        DO UPDATE SET shares = $3, avg_cost = $4, updated_at = now();
                        """,
                        account_id,
                        sym,
                        new_shares,
                        new_avg,
                    )
                else:
                    if cur_shares + 1e-6 < qty_f:
                        return {
                            "status": "rejected",
                            "reason": f"Insufficient paper shares ({cur_shares} held vs {qty_f} requested)",
                        }
                    new_shares = max(0.0, cur_shares - qty_f)
                    realized_pnl = round((fill_price - cur_avg) * qty_f, 4)
                    new_cash = cash + notional
                    await conn.execute(
                        "UPDATE public.sim_trading_accounts SET cash_balance = $2, updated_at = now() WHERE account_id = $1",
                        account_id,
                        new_cash,
                    )
                    if new_shares <= 1e-6:
                        await conn.execute(
                            "DELETE FROM public.sim_trading_positions WHERE account_id = $1 AND symbol = $2",
                            account_id,
                            sym,
                        )
                    else:
                        await conn.execute(
                            "UPDATE public.sim_trading_positions SET shares = $3, updated_at = now() WHERE account_id = $1 AND symbol = $2",
                            account_id,
                            sym,
                            new_shares,
                        )

                await conn.execute(
                    """
                    INSERT INTO public.sim_trading_orders
                        (order_id, account_id, session_id, source, symbol, side, order_type, qty, fill_price, notional_value, realized_pnl, rationale, quote_snapshot)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13::jsonb);
                    """,
                    order_id,
                    account_id,
                    session_id,
                    source,
                    sym,
                    side_up,
                    order_type,
                    qty_f,
                    fill_price,
                    notional,
                    realized_pnl,
                    rationale or "",
                    json.dumps(quote.get("raw", {})),
                )

        session = _active_trading_session.get()
        if session is not None:
            try:
                await session.emit(
                    "sim_trade",
                    order_id=str(order_id),
                    symbol=sym,
                    side=side_up,
                    qty=qty_f,
                    fill_price=round(fill_price, 2),
                    realized_pnl=round(realized_pnl, 2),
                    source=source,
                    rationale=rationale or "",
                )
            except Exception:
                pass

        return {
            "status": "SIM_FILLED",
            "order_id": str(order_id),
            "symbol": sym,
            "side": side_up,
            "qty": qty_f,
            "fill_price": round(fill_price, 2),
            "notional_value": round(notional, 2),
            "realized_pnl": round(realized_pnl, 2),
            "cash_remaining": round(new_cash, 2),
        }

    @classmethod
    async def get_order_history(
        cls, symbol: Optional[str] = None, limit: int = 25, account_id: str = "paper_default"
    ) -> List[Dict[str, Any]]:
        if not db.pool:
            return []
        capped = max(1, min(int(limit), 100))
        async with db.pool.acquire() as conn:
            if symbol:
                rows = await conn.fetch(
                    """
                    SELECT order_id::text, source, symbol, side, order_type, qty, fill_price, notional_value, realized_pnl, rationale, created_at
                    FROM public.sim_trading_orders
                    WHERE account_id = $1 AND symbol = $2
                    ORDER BY created_at DESC LIMIT $3
                    """,
                    account_id,
                    symbol.strip().upper(),
                    capped,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT order_id::text, source, symbol, side, order_type, qty, fill_price, notional_value, realized_pnl, rationale, created_at
                    FROM public.sim_trading_orders
                    WHERE account_id = $1
                    ORDER BY created_at DESC LIMIT $2
                    """,
                    account_id,
                    capped,
                )

        out = []
        for r in rows:
            item = dict(r)
            for k in ("qty", "fill_price", "notional_value", "realized_pnl"):
                item[k] = float(item[k])
            if item.get("created_at"):
                item["created_at"] = item["created_at"].isoformat()
            out.append(item)
        return out

    @classmethod
    def register_with_mcp(cls, mcp_manager: MCPToolManager) -> None:
        cls._mcp = mcp_manager

        async def _dispatch(tool_name: str, raw_args: str) -> str:
            args = json.loads(raw_args or "{}")
            session = _active_trading_session.get()
            sid = getattr(session, "session_id", None)

            if tool_name == "sim_get_account":
                return json.dumps(await cls.get_account_state())
            if tool_name == "sim_place_order":
                return json.dumps(
                    await cls.place_order(
                        symbol=args.get("symbol", ""),
                        side=args.get("side", "BUY"),
                        qty=float(args.get("qty", 1)),
                        order_type=args.get("order_type", "MARKET"),
                        limit_price=args.get("limit_price"),
                        rationale=args.get("rationale", ""),
                        source="ARIA-MCP",
                        session_id=sid,
                    )
                )
            if tool_name == "sim_get_order_history":
                return json.dumps(
                    {
                        "orders": await cls.get_order_history(
                            symbol=args.get("symbol"),
                            limit=int(args.get("limit", 25)),
                        )
                    }
                )
            return json.dumps({"error": f"Unknown sim tool: {tool_name}"})

        for schema in SIM_TRADING_TOOLS:
            t_name = schema["function"]["name"]
            mcp_manager.register_virtual_tool(
                schema,
                lambda raw_args, name=t_name: _dispatch(name, raw_args),
            )
