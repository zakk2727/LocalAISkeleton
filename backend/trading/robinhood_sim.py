import json
import uuid
import httpx
import asyncio
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from core.database import db
from mcp_manager import MCPToolManager

from trading.rh_data_gateway import RobinhoodDataGateway

_active_trading_session: ContextVar[Optional[Any]] = ContextVar("_active_trading_session", default=None)
_active_subagent_meta: ContextVar[Optional[Dict[str, str]]] = ContextVar("_active_subagent_meta", default=None)
_active_process_meta: ContextVar[Optional[Dict[str, str]]] = ContextVar("_active_process_meta", default=None)

CRYPTO_TICKERS = {"BTC", "ETH", "SOL", "DOGE", "XRP", "ADA", "AVAX", "LTC", "LINK", "SHIB", "ETC", "ZEC"}

SIM_TRADING_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "sim_get_account",
            "description": "Retrieve the simulated Robinhood MCP paper-trading account summary: separate equity (RHS) and crypto (RHC) buying power, total equity, unrealized P&L, and open positions.",
            "parameters": {
                "type": "object",
                "properties": {
                    "account_id": {
                        "type": "string",
                        "description": "Simulated account ID (default 'sim_mcp_default').",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sim_place_order",
            "description": "Execute a simulated paper-trading BUY or SELL order priced using live Robinhood MCP quotes (automatically routing equities to RHS cash and crypto to RHC cash), persist to Postgres, and broadcast to Sector 04 HUD.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Ticker symbol (e.g., NVDA, AAPL, TSLA, SPY, BTC-USD)."},
                    "side": {"type": "string", "enum": ["BUY", "SELL"], "description": "Order direction."},
                    "qty": {"type": "number", "description": "Quantity of shares or coins to buy/sell."},
                    "order_type": {"type": "string", "enum": ["MARKET", "LIMIT"], "description": "Order type (default MARKET)."},
                    "limit_price": {"type": "number", "description": "Optional limit price for LIMIT orders."},
                    "rationale": {"type": "string", "description": "Concise thesis/strategy reasoning for this trade (stored in Postgres for post-trade analysis)."},
                    "account_id": {"type": "string", "description": "Simulated account ID (default 'sim_mcp_default')."},
                },
                "required": ["symbol", "side", "qty"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sim_get_order_history",
            "description": "Query past simulated paper-trading orders, fills, realized P&L, sub-agent attributions, and rationales from Postgres.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Optional ticker filter."},
                    "sub_account": {"type": "string", "enum": ["equity", "crypto"], "description": "Optional sub-account filter."},
                    "limit": {"type": "integer", "description": "Max orders to return (default 25)."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sim_get_stored_historicals",
            "description": "Retrieve stored historical OHLCV bars with pct_change and sma_20 from Postgres.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "interval": {"type": "string", "default": "day"},
                    "limit": {"type": "integer", "default": 30},
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "rh_query_slice",
            "description": (
                "Query paginated rows from cached Robinhood datasets (source='ephemeral' with cache_key), "
                "stored SCD-2 fundamentals (source='fundamentals' with symbol & tool_name), "
                "or field-level financial change diffs (source='changes' with optional symbol)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "source": {"type": "string", "enum": ["ephemeral", "fundamentals", "changes"]},
                    "cache_key": {"type": "string"},
                    "symbol": {"type": "string"},
                    "tool_name": {"type": "string"},
                    "offset": {"type": "integer", "default": 0},
                    "limit": {"type": "integer", "default": 20},
                },
                "required": ["source"],
            }
        },
    },
    
]

def _is_crypto_symbol(symbol: str) -> bool:
    sym = symbol.strip().upper()
    return "-USD" in sym or sym in CRYPTO_TICKERS

def _to_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None

def _to_ts(val: Any) -> Optional[datetime]:
    if not val or not isinstance(val, str):
        return None
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00"))
    except ValueError:
        return None

def _to_date(val: Any) -> Optional[date]:
    if not val or not isinstance(val, str):
        return None
    try:
        return date.fromisoformat(val[:10])
    except ValueError:
        return None

class RobinhoodSimService:
    _mcp: Optional[MCPToolManager] = None
    _last_snapshot_ts: Dict[str, float] = {}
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

    @staticmethod
    def bind_subagent(task_id: str, role: str):
        return _active_subagent_meta.set({"task_id": task_id, "role": role})

    @staticmethod
    def reset_subagent(token) -> None:
        if token is not None:
            _active_subagent_meta.reset(token)

    @staticmethod
    def bind_process(executor_type: str, process_name: str, task_description: str = ""):
        return _active_process_meta.set(
            {
                "executor_type": executor_type,
                "process_name": process_name,
                "task_description": task_description,
            }
        )

    @staticmethod
    def reset_process(token) -> None:
        if token is not None:
            _active_process_meta.reset(token)

    @classmethod
    async def ensure_schema(cls) -> None:
        if not db.pool:
            return
        async with db.pool.acquire() as conn:
            await conn.execute(
                """
                -- 1. Top-level Trading Accounts linked to user_id ('sim' and future 'live' MCP account)
                CREATE TABLE IF NOT EXISTS public.trading_accounts (
                    account_id text PRIMARY KEY,
                    user_id text NOT NULL DEFAULT 'zakk',
                    nickname text NOT NULL DEFAULT 'SIM-MCP',
                    mode text NOT NULL CHECK (mode IN ('sim', 'live')),
                    brokerage_account_type text NOT NULL DEFAULT 'individual',
                    account_type text NOT NULL DEFAULT 'limited_margin',
                    rh_account_number text DEFAULT '',
                    rhs_account_number text DEFAULT '',
                    rhc_account_number text DEFAULT '',
                    agentic_allowed boolean NOT NULL DEFAULT true,
                    is_active boolean NOT NULL DEFAULT true,
                    starting_equity_cash numeric(16, 4) NOT NULL DEFAULT 0.0000,
                    starting_crypto_cash numeric(16, 4) NOT NULL DEFAULT 0.0000,
                    equity_cash_balance numeric(16, 4) NOT NULL DEFAULT 0.0000,
                    crypto_cash_balance numeric(16, 4) NOT NULL DEFAULT 0.0000,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now()
                );
                CREATE INDEX IF NOT EXISTS idx_trading_accounts_user
                    ON public.trading_accounts (user_id, mode);

                -- 2. Open Positions separated by sub_account ('equity' RHS vs 'crypto' RHC)
                CREATE TABLE IF NOT EXISTS public.trading_positions (
                    account_id text NOT NULL REFERENCES public.trading_accounts(account_id) ON DELETE CASCADE,
                    sub_account text NOT NULL CHECK (sub_account IN ('equity', 'crypto')),
                    symbol text NOT NULL,
                    shares numeric(20, 8) NOT NULL DEFAULT 0,
                    avg_cost numeric(18, 6) NOT NULL DEFAULT 0,
                    updated_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (account_id, sub_account, symbol)
                );

                -- 3. Order Ledger with Sub-Agent Attribution & Strategy Rationale
                CREATE TABLE IF NOT EXISTS public.trading_orders (
                    order_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
                    account_id text NOT NULL REFERENCES public.trading_accounts(account_id) ON DELETE CASCADE,
                    sub_account text NOT NULL CHECK (sub_account IN ('equity', 'crypto')),
                    mode text NOT NULL DEFAULT 'sim' CHECK (mode IN ('sim', 'live')),
                    session_id text,
                    executor_type text NOT NULL DEFAULT 'MAIN_AGENT',
                    process_name text NOT NULL DEFAULT 'dialogue_turn',
                    task_description text DEFAULT '',
                    subagent_task_id text,
                    subagent_role text,
                    source text NOT NULL DEFAULT 'ARIA-MCP',
                    symbol text NOT NULL,
                    side text NOT NULL CHECK (side IN ('BUY', 'SELL')),
                    order_type text NOT NULL DEFAULT 'MARKET',
                    qty numeric(20, 8) NOT NULL,
                    fill_price numeric(18, 6) NOT NULL,
                    notional_value numeric(16, 4) NOT NULL,
                    realized_pnl numeric(16, 4) NOT NULL DEFAULT 0,
                    rationale text DEFAULT '',
                    quote_snapshot jsonb DEFAULT '{}'::jsonb,
                    created_at timestamptz NOT NULL DEFAULT now()
                );
                
                ALTER TABLE public.trading_orders
                    ADD COLUMN IF NOT EXISTS executor_type text NOT NULL DEFAULT 'MAIN_AGENT',
                    ADD COLUMN IF NOT EXISTS process_name text NOT NULL DEFAULT 'dialogue_turn',
                    ADD COLUMN IF NOT EXISTS task_description text DEFAULT '';

                CREATE INDEX IF NOT EXISTS idx_trading_orders_acct_time
                    ON public.trading_orders (account_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_trading_orders_symbol_time
                    ON public.trading_orders (symbol, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_trading_orders_executor
                    ON public.trading_orders (executor_type, subagent_role, created_at DESC);
                
                -- 4. Dedicated Equity Quote Snapshots (get_equity_quotes)
                CREATE TABLE IF NOT EXISTS public.rh_equity_quote_snapshots (
                    id bigserial PRIMARY KEY,
                    symbol text NOT NULL,
                    effective_price numeric(16, 6) NOT NULL,
                    last_trade_price numeric(16, 6),
                    venue_last_trade_time timestamptz,
                    last_non_reg_trade_price numeric(16, 6),
                    venue_last_non_reg_trade_time timestamptz,
                    bid_price numeric(16, 6),
                    venue_bid_time timestamptz,
                    ask_price numeric(16, 6),
                    venue_ask_time timestamptz,
                    spread numeric(16, 6) GENERATED ALWAYS AS (
                        CASE WHEN ask_price > 0 AND bid_price > 0 THEN ask_price - bid_price ELSE NULL END
                    ) STORED,
                    previous_close numeric(16, 6),
                    adjusted_previous_close numeric(16, 6),
                    previous_close_date date,
                    settled_close_price numeric(16, 6),
                    settled_close_date date,
                    settled_close_source text,
                    settled_close_interpolated boolean,
                    has_traded boolean,
                    state text,
                    raw_payload jsonb DEFAULT '{}'::jsonb,
                    captured_at timestamptz NOT NULL DEFAULT now()
                );
                CREATE INDEX IF NOT EXISTS idx_rh_eq_quotes_symbol_time
                    ON public.rh_equity_quote_snapshots (symbol, captured_at DESC);

                -- 5. Dedicated Crypto Quote Snapshots (get_crypto_quotes)
                CREATE TABLE IF NOT EXISTS public.rh_crypto_quote_snapshots (
                    id bigserial PRIMARY KEY,
                    symbol text NOT NULL,
                    rh_symbol text NOT NULL,
                    instrument_id text,
                    effective_price numeric(20, 8) NOT NULL,
                    mark_price numeric(20, 8),
                    bid_price numeric(20, 8),
                    bid_time timestamptz,
                    ask_price numeric(20, 8),
                    ask_time timestamptz,
                    spread numeric(20, 8) GENERATED ALWAYS AS (
                        CASE WHEN ask_price > 0 AND bid_price > 0 THEN ask_price - bid_price ELSE NULL END
                    ) STORED,
                    open_price numeric(20, 8),
                    routing text,
                    updated_at timestamptz,
                    raw_payload jsonb DEFAULT '{}'::jsonb,
                    captured_at timestamptz NOT NULL DEFAULT now()
                );
                CREATE INDEX IF NOT EXISTS idx_rh_crypto_quotes_symbol_time
                    ON public.rh_crypto_quote_snapshots (symbol, captured_at DESC);

                -- 6. Dynamic Watchlist tied to user_id (populated via RH watchlists or quant sub-agent)
                CREATE TABLE IF NOT EXISTS public.trading_watchlist (
                    user_id text NOT NULL DEFAULT 'zakk',
                    symbol text NOT NULL,
                    sub_account text NOT NULL CHECK (sub_account IN ('equity', 'crypto')),
                    source text NOT NULL DEFAULT 'SEED',
                    added_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (user_id, symbol)
                );
                
                -- Bulk & Delta OHLCV Historicals for Equity Watchlist Tickers
                CREATE TABLE IF NOT EXISTS public.rh_equity_historical_bars (
                    symbol text NOT NULL,
                    interval text NOT NULL,
                    bounds text NOT NULL DEFAULT 'regular',
                    begins_at timestamptz NOT NULL,
                    open_price numeric(16, 6),
                    high_price numeric(16, 6),
                    low_price numeric(16, 6),
                    close_price numeric(16, 6) NOT NULL,
                    volume bigint,
                    interpolated boolean DEFAULT false,
                    ingested_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (symbol, interval, begins_at)
                );
                CREATE INDEX IF NOT EXISTS idx_rh_eq_bars_sym_int_time
                    ON public.rh_equity_historical_bars (symbol, interval, begins_at DESC);
                """
            )

            # Seed default simulated agentic account tied to user 'zakk'
            await conn.execute(
                """
                INSERT INTO public.trading_accounts (
                    account_id, user_id, nickname, mode, account_type,
                    agentic_allowed, is_active,
                    starting_equity_cash, starting_crypto_cash,
                    equity_cash_balance, crypto_cash_balance
                )
                VALUES (
                    'sim_mcp_default', 'zakk', 'SIM // MCP AGENT SANDBOX', 'sim', 'limited_margin',
                    true, true,
                    0.00, 0.00,
                    0.00, 0.00
                )
                ON CONFLICT (account_id) DO NOTHING;
                """
            )

            # Seed initial watchlist only if table is empty
            count = await conn.fetchval("SELECT COUNT(*) FROM public.trading_watchlist WHERE user_id = 'zakk'")
            if count == 0:
                seed_tickers = [
                    ("zakk", "NVDA", "equity", "SEED"),
                    ("zakk", "AAPL", "equity", "SEED"),
                    ("zakk", "TSLA", "equity", "SEED"),
                    ("zakk", "MSFT", "equity", "SEED"),
                    ("zakk", "SPY", "equity", "SEED"),
                    ("zakk", "BTC-USD", "crypto", "SEED"),
                ]
                await conn.executemany(
                    """
                    INSERT INTO public.trading_watchlist (user_id, symbol, sub_account, source)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (user_id, symbol) DO NOTHING
                    """,
                    seed_tickers,
                )
            await RobinhoodDataGateway.ensure_schema(db.pool)
            
    @classmethod
    async def sync_rh_watchlists(cls, user_id: str = "zakk") -> Dict[str, Any]:
        """Pull all tickers across the user's Robinhood watchlists via get_watchlists + get_watchlist_items."""
        if not cls._mcp or not db.pool:
            return {"status": "skipped", "reason": "MCP or DB unavailable"}
        added: List[str] = []
        try:
            raw_str = await cls._mcp.execute_tool("get_watchlists", "{}")
            parsed = json.loads(raw_str)
            lists = (
                parsed.get("data", {}).get("watchlists")
                or parsed.get("data", {}).get("results")
                or []
            )
            for wl in lists:
                lid = str(wl.get("id") or "")
                if not lid:
                    continue
                syms = await cls.get_watchlist_symbols(lid, user_id=user_id)
                for sym in syms:
                    await cls.manage_watchlist(
                        "add",
                        sym,
                        source="RH_WATCHLIST",
                        user_id=user_id,
                        trigger_sync=False,
                    )
                    if sym not in added:
                        added.append(sym)
        except Exception as e:
            return {"status": "error", "reason": str(e)}
        return {
            "status": "ok",
            "imported": added,
            "watchlist": await cls.get_watchlist(user_id),
        }

    @classmethod
    async def sync_historicals_for_symbols(
        cls,
        symbols: List[str],
        intervals: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        One-time bulk dump (2Y day, 60D hour, 14D 5minute) for newly added equity tickers,
        and incremental delta append from MAX(begins_at) -> now() for existing tickers.
        """
        if not cls._mcp or not db.pool:
            return {"status": "skipped", "reason": "MCP or DB unavailable"}

        equities = sorted(
            {s.strip().upper() for s in symbols if s.strip() and not _is_crypto_symbol(s)}
        )
        if not equities:
            return {"status": "ok", "symbols": 0, "bars_upserted": 0}

        intervals = intervals or ["day", "hour", "5minute"]
        default_lookback = {
            "day": timedelta(days=365),
            "hour": timedelta(days=30),
            "5minute": timedelta(days=7),
        }
        now_utc = datetime.now(timezone.utc)
        total_upserted = 0

        async def _fetch_and_parse(syms_list: List[str], interval_name: str, start_dt: datetime) -> List[tuple]:
            payload = {
                "symbols": syms_list,
                "start_time": start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "end_time": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "interval": interval_name,
                "bounds": "regular",
            }
            raw_str = await cls._mcp.execute_tool("get_equity_historicals", json.dumps(payload),bypass_gateway=True,)
            if not raw_str or not raw_str.strip():
                raise ValueError(f"Empty response from get_equity_historicals for {syms_list}")
            text = raw_str.strip()
            if not text.startswith("{"):
                raise ValueError(f"Non-JSON response: {text[:200]}")

            parsed = json.loads(text)
            if parsed.get("error"):
                raise ValueError(f"MCP error: {parsed.get('error')}")

            results = parsed.get("data", {}).get("results") or parsed.get("results") or []
            recs = []
            for res in results:
                if not isinstance(res, dict):
                    continue
                sym = str(res.get("symbol") or "").upper()
                bars = res.get("historicals") or res.get("data_points") or res.get("bars") or []
                for b in bars:
                    ts = _to_ts(b.get("begins_at") or b.get("start_time") or b.get("timestamp"))
                    close_px = _to_float(b.get("close_price") or b.get("close"))
                    if not sym or not ts or close_px is None or close_px <= 0:
                        continue
                    recs.append(
                        (
                            sym,
                            interval_name,
                            "regular",
                            ts,
                            _to_float(b.get("open_price") or b.get("open")),
                            _to_float(b.get("high_price") or b.get("high")),
                            _to_float(b.get("low_price") or b.get("low")),
                            close_px,
                            int(float(b["volume"])) if b.get("volume") is not None else None,
                            bool(b.get("interpolated", False)),
                        )
                    )
            return recs

        async with db.pool.acquire() as conn:
            for interval in intervals:
                rows = await conn.fetch(
                    """
                    SELECT symbol, MAX(begins_at) AS last_ts
                    FROM public.rh_equity_historical_bars
                    WHERE symbol = ANY($1::text[]) AND interval = $2
                    GROUP BY symbol
                    """,
                    equities,
                    interval,
                )
                last_ts_map = {
                    r["symbol"]: r["last_ts"] for r in rows if r["last_ts"] is not None
                }

                new_syms = [s for s in equities if s not in last_ts_map]
                existing_syms = [s for s in equities if s in last_ts_map]

                batches: List[tuple[List[str], datetime]] = []
                for i in range(0, len(new_syms), 75):
                    batches.append(
                        (
                            new_syms[i : i + 75],
                            now_utc - default_lookback.get(interval, timedelta(days=30)),
                        )
                    )

                if existing_syms:
                    # Step back 1 hour overlap so partial bars at shutdown get updated cleanly
                    min_last = min(last_ts_map[s] for s in existing_syms) - timedelta(hours=1)
                    for i in range(0, len(existing_syms), 75):
                        batches.append((existing_syms[i : i + 75], min_last))

                for batch_syms, start_dt in batches:
                    records = []
                    try:
                        records = await _fetch_and_parse(batch_syms, interval, start_dt)
                    except Exception as exc:
                        print(f"[RobinhoodSim] Batch historical sync error ({interval}, {len(batch_syms)} syms): {exc}")
                        if len(batch_syms) > 1:
                            for single_sym in batch_syms:
                                try:
                                    records.extend(await _fetch_and_parse([single_sym], interval, start_dt))
                                except Exception as single_exc:
                                    print(f"[RobinhoodSim] Skipping {single_sym} ({interval}): {single_exc}")

                    if records:
                        await conn.executemany(
                            """
                            INSERT INTO public.rh_equity_historical_bars (
                                symbol, interval, bounds, begins_at,
                                open_price, high_price, low_price, close_price, volume, interpolated
                            )
                            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                            ON CONFLICT (symbol, interval, begins_at) DO UPDATE SET
                                open_price = COALESCE(EXCLUDED.open_price, rh_equity_historical_bars.open_price),
                                high_price = GREATEST(rh_equity_historical_bars.high_price, EXCLUDED.high_price),
                                low_price = LEAST(rh_equity_historical_bars.low_price, EXCLUDED.low_price),
                                close_price = EXCLUDED.close_price,
                                volume = COALESCE(EXCLUDED.volume, rh_equity_historical_bars.volume),
                                interpolated = EXCLUDED.interpolated,
                                ingested_at = now()
                            """,
                            records,
                        )
                        total_upserted += len(records)

        print(f"[RobinhoodSim] Historical sync complete: {len(equities)} equities, {total_upserted} bars upserted.")
        return {"status": "ok", "symbols": len(equities), "bars_upserted": total_upserted}

    @classmethod
    async def startup_historical_sync(cls, user_id: str = "zakk") -> None:
        """Runs on MCP/backend startup: syncs RH watchlists and bulk/delta-appends all non-crypto tickers."""
        await asyncio.sleep(3.0)
        try:
            await cls.sync_rh_watchlists(user_id=user_id)
            watchlist_syms = await cls.get_watchlist(user_id=user_id)
            await cls.sync_historicals_for_symbols(watchlist_syms)
        except Exception as exc:
            print(f"[RobinhoodSim] Startup historical sync warning: {exc}")
    
    @classmethod
    async def get_all_watchlists(cls, user_id: str = "zakk") -> List[Dict[str, Any]]:
        """Fast metadata load of local Postgres watchlist + all Robinhood watchlists."""
        local_syms = await cls.get_watchlist(user_id)
        lists_out: List[Dict[str, Any]] = [
            {
                "list_id": "local_postgres",
                "display_name": "SANDBOX // POSTGRES",
                "owner_type": "custom",
                "item_count": len(local_syms),
                "symbols": local_syms,
            }
        ]

        if not cls._mcp:
            return lists_out

        try:
            raw_str = await cls._mcp.execute_tool("get_watchlists", "{}")
            parsed = json.loads(raw_str)
            raw_lists = parsed.get("data", {}).get("watchlists") or []

            for wl in raw_lists:
                lid = str(wl.get("id") or "")
                name = str(wl.get("display_name") or lid)
                owner_type = str(wl.get("owner_type") or "custom")
                item_count = int(wl.get("item_count") or 0)
                if not lid:
                    continue

                lists_out.append(
                    {
                        "list_id": lid,
                        "display_name": f"{name} ({item_count})",
                        "owner_type": owner_type,
                        "item_count": item_count,
                        "symbols": [],  # Lazy-loaded on selection via get_watchlist_symbols
                    }
                )
        except Exception as e:
            print(f"[RobinhoodSim] get_all_watchlists note: {e}")

        return lists_out

    @classmethod
    async def get_watchlist_symbols(cls, list_id: str, user_id: str = "zakk") -> List[str]:
        """Lazy-load ticker symbols for a chosen Robinhood watchlist UUID (or local Postgres)."""
        if not list_id or list_id == "local_postgres":
            return await cls.get_watchlist(user_id)
        if not cls._mcp:
            return []

        syms: List[str] = []
        try:
            items_raw = await cls._mcp.execute_tool(
                "get_watchlist_items", json.dumps({"list_id": list_id})
            )
            items_parsed = json.loads(items_raw)
            data = items_parsed.get("data", {})
            entries = data.get("items") or data.get("results") or []
            for entry in entries:
                s = (
                    entry.get("symbol")
                    or (entry.get("instrument") or {}).get("symbol")
                    or (entry.get("currency_pair") or {}).get("symbol")
                    or ""
                )
                s = str(s).strip().upper()
                if s and s not in syms:
                    syms.append(s)
        except Exception as e:
            print(f"[RobinhoodSim] get_watchlist_symbols({list_id}) note: {e}")
        return syms

    @classmethod
    async def modify_watchlist_by_id(
        cls, list_id: str, action: str, symbol: str, user_id: str = "zakk"
    ) -> Dict[str, Any]:
        sym = symbol.strip().upper()
        act = action.strip().lower()

        if not list_id or list_id == "local_postgres":
            return await cls.manage_watchlist(act, sym, source="MANUAL-HUD", user_id=user_id)

        if not cls._mcp:
            return {"status": "error", "reason": "MCP manager unavailable"}

        tool_name = "add_to_watchlist" if act == "add" else "remove_from_watchlist"
        try:
            raw = await cls._mcp.execute_tool(tool_name, json.dumps({"list_id": list_id, "symbols": [sym]}))
            if act == "add":
                await cls.manage_watchlist("add", sym, source="RH_WATCHLIST", user_id=user_id, trigger_sync=True)
            return {"status": "ok", "list_id": list_id, "action": act, "symbol": sym, "mcp_response": raw}
        except Exception as e:
            return {"status": "error", "reason": str(e)}

    @classmethod
    async def manage_watchlist(
        cls,
        action: str,
        symbol: str,
        source: str = "QUANT_AGENT",
        user_id: str = "zakk",
        trigger_sync: bool = True,
    ) -> Dict[str, Any]:
        if not db.pool:
            return {"status": "error", "reason": "Database pool unavailable"}
        sym = symbol.strip().upper()
        act = action.strip().lower()
        sub_acct = "crypto" if _is_crypto_symbol(sym) else "equity"

        async with db.pool.acquire() as conn:
            if act == "add":
                await conn.execute(
                    """
                    INSERT INTO public.trading_watchlist (user_id, symbol, sub_account, source)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (user_id, symbol) DO UPDATE SET source = EXCLUDED.source
                    """,
                    user_id,
                    sym,
                    sub_acct,
                    source,
                )
                if trigger_sync and sub_acct == "equity":
                    asyncio.create_task(cls.sync_historicals_for_symbols([sym]))
            elif act == "remove":
                await conn.execute(
                    "DELETE FROM public.trading_watchlist WHERE user_id = $1 AND symbol = $2",
                    user_id,
                    sym,
                )
            else:
                return {"status": "error", "reason": "Action must be 'add' or 'remove'"}

        return {
            "status": "ok",
            "action": act,
            "symbol": sym,
            "watchlist": await cls.get_watchlist(user_id),
        }

    @classmethod
    async def get_symbol_historicals(cls, symbol: str, range_key: str = "1D") -> Dict[str, Any]:
        """Fetch historical points + baseline (previous close / period open) for Baseline Chart rendering."""
        sym = symbol.strip().upper()
        rk = range_key.strip().upper()
        is_crypto = _is_crypto_symbol(sym)

        now_utc = datetime.now(timezone.utc)
        range_cfg = {
            "1D": (now_utc - timedelta(days=2), "5minute", 78),
            "1W": (now_utc - timedelta(days=7), "hour", 60),
            "1M": (now_utc - timedelta(days=30), "day", 30),
            "3M": (now_utc - timedelta(days=90), "day", 90),
            "1Y": (now_utc - timedelta(days=365), "day", 252),
        }
        start_dt, interval, limit_bars = range_cfg.get(
            rk, (now_utc - timedelta(days=2), "5minute", 78)
        )
        points: List[Dict[str, Any]] = []
        baseline: Optional[float] = None

        # 1. Check Postgres stored historical bars first for equities
        if not is_crypto and db.pool:
            async with db.pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT begins_at, open_price, close_price
                    FROM public.rh_equity_historical_bars
                    WHERE symbol = $1 AND interval = $2 AND begins_at >= $3
                    ORDER BY begins_at ASC
                    LIMIT $4
                    """,
                    sym,
                    interval,
                    start_dt,
                    limit_bars,
                )
                if rows:
                    for r in rows:
                        points.append(
                            {
                                "t": r["begins_at"].isoformat(),
                                "p": round(float(r["close_price"]), 6),
                            }
                        )
                    if rk == "1D":
                        prev_row = await conn.fetchrow(
                            """
                            SELECT close_price FROM public.rh_equity_historical_bars
                            WHERE symbol = $1 AND interval = 'day'
                            ORDER BY begins_at DESC LIMIT 1
                            """,
                            sym,
                        )
                        if prev_row:
                            baseline = float(prev_row["close_price"])
                    if baseline is None:
                        baseline = float(rows[0]["open_price"] or rows[0]["close_price"])

        # 2. Live MCP / Crypto fallback if Postgres didn't have enough bars yet
        if len(points) < 2:
            points.clear()
            if is_crypto:
                granularity_map = {
                    "1D": 300,
                    "1W": 3600,
                    "1M": 21600,
                    "3M": 86400,
                    "1Y": 86400,
                }
                granularity = granularity_map.get(rk, 300)
                pair = sym if "-" in sym else f"{sym}-USD"
                try:
                    async with httpx.AsyncClient(timeout=4.0) as client:
                        resp = await client.get(
                            f"https://coinbase.com{pair}/candles",
                            params={"granularity": granularity},
                            headers={"User-Agent": "ARIA-HUD/1.0"},
                        )
                        if resp.status_code == 200:
                            candles = resp.json()
                            for c in reversed(candles[:80]):
                                if isinstance(c, list) and len(c) >= 5:
                                    ts_iso = datetime.fromtimestamp(
                                        int(c[0]), tz=timezone.utc
                                    ).isoformat()
                                    points.append({"t": ts_iso, "p": round(float(c[4]), 6)})
                except Exception as e:
                    print(f"[RobinhoodSim] crypto candles fallback for {sym} ({rk}): {e}")
            elif cls._mcp is not None:
                payload = {
                    "symbols": [sym],
                    "start_time": start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "interval": interval,
                    "bounds": "regular",
                }
                try:
                    raw_str = await cls._mcp.execute_tool(
                        "get_equity_historicals", json.dumps(payload)
                    )
                    parsed = json.loads(raw_str)
                    results = parsed.get("data", {}).get("results") or []
                    if results:
                        hist_list = (
                            results[0].get("historicals")
                            or results[0].get("data_points")
                            or results[0].get("bars")
                            or []
                        )
                        for pt in hist_list[-80:]:
                            px = _to_float(
                                pt.get("close_price")
                                or pt.get("close")
                                or pt.get("mark_price")
                            )
                            ts = str(
                                pt.get("begins_at")
                                or pt.get("start_time")
                                or pt.get("timestamp")
                                or ""
                            )
                            if px and px > 0:
                                points.append({"t": ts, "p": round(px, 6)})
                except Exception as e:
                    print(f"[RobinhoodSim] equity historicals note for {sym} ({rk}): {e}")

        if baseline is None and points:
            baseline = float(points[0]["p"])

        return {"symbol": sym, "range": rk, "baseline": baseline, "points": points}
                
    @classmethod
    async def sync_live_accounts_metadata(cls) -> None:
        """Discover live Robinhood accounts via get_accounts and register them in trading_accounts (inactive for live execution)."""
        if not cls._mcp or not db.pool:
            return
        try:
            raw_str = await cls._mcp.execute_tool("get_accounts", "{}")
            parsed = json.loads(raw_str)
            accounts = parsed.get("data", {}).get("accounts", [])
            async with db.pool.acquire() as conn:
                for idx, acct in enumerate(accounts):
                    agentic = bool(acct.get("agentic_allowed", False))
                    nick = acct.get("nickname") or ("Individual Default" if acct.get("is_default") else f"Account_{idx+1}")
                    acct_key = "live_rh_mcp" if agentic else f"live_rh_personal_{idx+1}"
                    await conn.execute(
                        """
                        INSERT INTO public.trading_accounts (
                            account_id, user_id, nickname, mode, brokerage_account_type, account_type,
                            rh_account_number, rhs_account_number, rhc_account_number,
                            agentic_allowed, is_active,
                            starting_equity_cash, starting_crypto_cash, equity_cash_balance, crypto_cash_balance
                        )
                        VALUES ($1, 'zakk', $2, 'live', $3, $4, $5, $6, $7, $8, false, 0, 0, 0, 0)
                        ON CONFLICT (account_id) DO UPDATE SET
                            nickname = EXCLUDED.nickname,
                            account_type = EXCLUDED.account_type,
                            rh_account_number = COALESCE(NULLIF(EXCLUDED.rh_account_number, ''), trading_accounts.rh_account_number),
                            rhs_account_number = COALESCE(NULLIF(EXCLUDED.rhs_account_number, ''), trading_accounts.rhs_account_number),
                            rhc_account_number = COALESCE(NULLIF(EXCLUDED.rhc_account_number, ''), trading_accounts.rhc_account_number),
                            agentic_allowed = EXCLUDED.agentic_allowed,
                            updated_at = now();
                        """,
                        acct_key,
                        nick,
                        acct.get("brokerage_account_type", "individual"),
                        acct.get("type", "margin"),
                        acct.get("account_number", ""),
                        acct.get("rhs_account_number", ""),
                        acct.get("rhc_account_number", ""),
                        agentic,
                    )
        except Exception as e:
            print(f"[RobinhoodSim] Live account metadata sync note: {e}")

    @classmethod
    async def get_watchlist(cls, user_id: str = "zakk") -> List[str]:
        if not db.pool:
            return ["NVDA", "AAPL", "TSLA", "MSFT", "SPY", "BTC-USD"]
        async with db.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT symbol FROM public.trading_watchlist WHERE user_id = $1 ORDER BY sub_account ASC, added_at ASC",
                user_id,
            )
        return [r["symbol"] for r in rows] if rows else ["NVDA", "AAPL", "TSLA", "MSFT", "SPY", "BTC-USD"]

    @classmethod
    def _parse_rh_quote_item(cls, sym_input: str, item: Dict[str, Any], is_crypto: bool) -> Optional[Dict[str, Any]]:
        if is_crypto:
            mark = _to_float(item.get("mark_price"))
            bid = _to_float(item.get("bid_price"))
            ask = _to_float(item.get("ask_price"))
            open_px = _to_float(item.get("open_price"))
            bid_t = _to_ts(item.get("bid_time"))
            ask_t = _to_ts(item.get("ask_time"))
            upd_t = _to_ts(item.get("updated_at"))

            px = mark if (mark and mark > 0) else None
            if px is None:
                if bid_t and ask_t and ask_t > bid_t and ask and ask > 0:
                    px = ask
                elif bid and bid > 0:
                    px = bid
                elif ask and ask > 0:
                    px = ask
            if not px or px <= 0:
                return None

            return {
                "sub_account": "crypto",
                "symbol": sym_input,
                "rh_symbol": str(item.get("symbol") or sym_input.replace("-", "")).upper(),
                "instrument_id": item.get("id"),
                "price": round(px, 8),
                "mark_price": mark,
                "bid_price": bid,
                "bid_time": bid_t,
                "ask_price": ask,
                "ask_time": ask_t,
                "open_price": open_px or px,
                "routing": item.get("routing"),
                "updated_at": upd_t,
                "raw": item,
            }
        else:
            q = item.get("quote") or item
            close_obj = item.get("close") or {}

            last_reg = _to_float(q.get("last_trade_price"))
            reg_t = _to_ts(q.get("venue_last_trade_time"))
            last_ext = _to_float(q.get("last_non_reg_trade_price"))
            ext_t = _to_ts(q.get("venue_last_non_reg_trade_time"))

            bid = _to_float(q.get("bid_price"))
            bid_t = _to_ts(q.get("venue_bid_time"))
            ask = _to_float(q.get("ask_price"))
            ask_t = _to_ts(q.get("venue_ask_time"))

            prev_close = _to_float(q.get("previous_close"))
            adj_prev_close = _to_float(q.get("adjusted_previous_close"))
            prev_close_dt = _to_date(q.get("previous_close_date"))

            settled_px = _to_float(close_obj.get("price"))
            settled_dt = _to_date(close_obj.get("date"))
            settled_src = close_obj.get("source")
            settled_interp = close_obj.get("interpolated")

            px: Optional[float] = None
            if last_reg and last_ext and reg_t and ext_t:
                px = last_ext if ext_t > reg_t else last_reg
            elif last_ext and last_ext > 0 and (not last_reg or (ext_t and (not reg_t or ext_t > reg_t))):
                px = last_ext
            elif last_reg and last_reg > 0:
                px = last_reg
            elif bid and bid > 0:
                px = bid
            elif ask and ask > 0:
                px = ask

            if not px or px <= 0:
                return None

            return {
                "sub_account": "equity",
                "symbol": sym_input,
                "price": round(px, 6),
                "last_trade_price": last_reg,
                "venue_last_trade_time": reg_t,
                "last_non_reg_trade_price": last_ext,
                "venue_last_non_reg_trade_time": ext_t,
                "bid_price": bid,
                "venue_bid_time": bid_t,
                "ask_price": ask,
                "venue_ask_time": ask_t,
                "open_price": adj_prev_close or prev_close or px,
                "previous_close": prev_close,
                "adjusted_previous_close": adj_prev_close,
                "previous_close_date": prev_close_dt,
                "settled_close_price": settled_px,
                "settled_close_date": settled_dt,
                "settled_close_source": settled_src,
                "settled_close_interpolated": settled_interp,
                "has_traded": q.get("has_traded"),
                "state": q.get("state"),
                "raw": item,
            }

    @classmethod
    async def fetch_batch_rh_quotes(cls, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        clean_syms = [s.strip().upper() for s in symbols if s.strip()]
        cryptos = [s for s in clean_syms if _is_crypto_symbol(s)]
        equities = [s for s in clean_syms if s not in cryptos]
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

        for sym in clean_syms:
            if sym not in results_map:
                fb = cls._last_known_prices.get(sym, 100.0)
                results_map[sym] = {
                    "sub_account": "crypto" if _is_crypto_symbol(sym) else "equity",
                    "symbol": sym,
                    "price": fb,
                    "open_price": fb,
                    "raw": {},
                }

        if db.pool and results_map:
            try:
                async with db.pool.acquire() as conn:
                    for sym, q in results_map.items():
                        if not q.get("raw"):
                            continue
                        if q["sub_account"] == "crypto":
                            await conn.execute(
                                """
                                INSERT INTO public.rh_crypto_quote_snapshots (
                                    symbol, rh_symbol, instrument_id, effective_price, mark_price,
                                    bid_price, bid_time, ask_price, ask_time,
                                    open_price, routing, updated_at, raw_payload
                                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13::jsonb)
                                """,
                                sym,
                                q.get("rh_symbol", sym.replace("-", "")),
                                q.get("instrument_id"),
                                q["price"],
                                q.get("mark_price"),
                                q.get("bid_price"),
                                q.get("bid_time"),
                                q.get("ask_price"),
                                q.get("ask_time"),
                                q.get("open_price"),
                                q.get("routing"),
                                q.get("updated_at"),
                                json.dumps(q["raw"]),
                            )
                        else:
                            await conn.execute(
                                """
                                INSERT INTO public.rh_equity_quote_snapshots (
                                    symbol, effective_price, last_trade_price, venue_last_trade_time,
                                    last_non_reg_trade_price, venue_last_non_reg_trade_time,
                                    bid_price, venue_bid_time, ask_price, venue_ask_time,
                                    previous_close, adjusted_previous_close, previous_close_date,
                                    settled_close_price, settled_close_date, settled_close_source,
                                    settled_close_interpolated, has_traded, state, raw_payload
                                ) VALUES (
                                    $1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                                    $11, $12, $13, $14, $15, $16, $17, $18, $19, $20::jsonb
                                )
                                """,
                                sym,
                                q["price"],
                                q.get("last_trade_price"),
                                q.get("venue_last_trade_time"),
                                q.get("last_non_reg_trade_price"),
                                q.get("venue_last_non_reg_trade_time"),
                                q.get("bid_price"),
                                q.get("venue_bid_time"),
                                q.get("ask_price"),
                                q.get("venue_ask_time"),
                                q.get("previous_close"),
                                q.get("adjusted_previous_close"),
                                q.get("previous_close_date"),
                                q.get("settled_close_price"),
                                q.get("settled_close_date"),
                                q.get("settled_close_source"),
                                q.get("settled_close_interpolated"),
                                q.get("has_traded"),
                                q.get("state"),
                                json.dumps(q["raw"]),
                            )
            except Exception as e:
                print(f"[RobinhoodSim] Snapshot insert warning: {e}")

        return results_map

    @classmethod
    async def fetch_live_rh_quote(cls, symbol: str) -> Dict[str, Any]:
        sym = symbol.strip().upper()
        batch = await cls.fetch_batch_rh_quotes([sym])
        return batch[sym]

    @classmethod
    async def get_account_state(
        cls, account_id: str = "sim_mcp_default", include_watchlist_quotes: bool = False
    ) -> Dict[str, Any]:
        if not db.pool:
            return {"error": "Database pool unavailable"}

        async with db.pool.acquire() as conn:
            acct = await conn.fetchrow(
                """
                SELECT account_id, user_id, nickname, mode, account_type, agentic_allowed,
                       starting_equity_cash, starting_crypto_cash,
                       equity_cash_balance, crypto_cash_balance
                FROM public.trading_accounts
                WHERE account_id = $1
                """,
                account_id,
            )
            if not acct:
                await cls.ensure_schema()
                acct = await conn.fetchrow(
                    "SELECT * FROM public.trading_accounts WHERE account_id = $1",
                    account_id,
                )
                if not acct:
                    return {"error": f"Account '{account_id}' not found"}

            pos_rows = await conn.fetch(
                """
                SELECT sub_account, symbol, shares, avg_cost
                FROM public.trading_positions
                WHERE account_id = $1 AND shares > 0
                ORDER BY sub_account ASC, symbol ASC
                """,
                account_id,
            )

        eq_cash = float(acct["equity_cash_balance"])
        cr_cash = float(acct["crypto_cash_balance"])
        start_total = float(acct["starting_equity_cash"]) + float(acct["starting_crypto_cash"])

        held_syms = [r["symbol"] for r in pos_rows]
        watch_syms = await cls.get_watchlist(acct["user_id"]) if include_watchlist_quotes else []
        all_syms = list(dict.fromkeys(held_syms + watch_syms))
        quotes = await cls.fetch_batch_rh_quotes(all_syms) if all_syms else {}

        positions: List[Dict[str, Any]] = []
        eq_mkt_val = 0.0
        cr_mkt_val = 0.0
        total_unrealized = 0.0

        for r in pos_rows:
            sym = r["symbol"]
            sub = r["sub_account"]
            shares = float(r["shares"])
            avg_cost = float(r["avg_cost"])
            px = float(quotes.get(sym, {}).get("price") or avg_cost)
            mkt_val = shares * px
            unrealized = (px - avg_cost) * shares
            total_unrealized += unrealized
            if sub == "crypto":
                cr_mkt_val += mkt_val
            else:
                eq_mkt_val += mkt_val

            positions.append(
                {
                    "sub_account": sub,
                    "symbol": sym,
                    "shares": round(shares, 8),
                    "avg_cost": round(avg_cost, 4),
                    "last_price": round(px, 4),
                    "market_value": round(mkt_val, 2),
                    "unrealized_pnl": round(unrealized, 2),
                }
            )

        total_cash = eq_cash + cr_cash
        total_mkt_val = eq_mkt_val + cr_mkt_val
        total_equity = total_cash + total_mkt_val

        res: Dict[str, Any] = {
            "account_id": acct["account_id"],
            "user_id": acct["user_id"],
            "nickname": acct["nickname"],
            "mode": acct["mode"],
            "account_type": acct["account_type"],
            "agentic_allowed": acct["agentic_allowed"],
            "cash_balance": round(total_cash, 2),
            "equity_buying_power": round(eq_cash, 2),
            "crypto_buying_power": round(cr_cash, 2),
            "equity_market_value": round(eq_mkt_val, 2),
            "crypto_market_value": round(cr_mkt_val, 2),
            "market_value": round(total_mkt_val, 2),
            "total_equity": round(total_equity, 2),
            "total_return_pct": round(((total_equity - start_total) / max(1.0, start_total)) * 100.0, 2),
            "unrealized_pnl": round(total_unrealized, 2),
            "positions": positions,
            }
        
        if include_watchlist_quotes:
            res["quotes"] = {s: {"symbol": s, "sub_account": quotes[s]["sub_account"], "price": quotes[s]["price"]} for s in watch_syms if s in quotes}
            return res

    @classmethod
    async def place_order(
        cls,
        symbol: str,
        side: str,
        qty: float,
        order_type: str = "MARKET",
        limit_price: Optional[float] = None,
        rationale: str = "",
        task_description: str = "",
        source: str = "ARIA-MCP",
        session_id: Optional[str] = None,
        account_id: str = "sim_mcp_default",
    ) -> Dict[str, Any]:
        if not db.pool:
            return {"status": "rejected", "reason": "Database pool unavailable"}

        sym = symbol.strip().upper()
        side_up = side.strip().upper()
        qty_f = float(qty)
        if side_up not in ("BUY", "SELL") or qty_f <= 0:
            return {"status": "rejected", "reason": "Invalid side or quantity"}

        sub_acct = "crypto" if _is_crypto_symbol(sym) else "equity"
        cash_col = "crypto_cash_balance" if sub_acct == "crypto" else "equity_cash_balance"
        
        # Use realistic bid/ask spread fills for MARKET orders when available
        if order_type == "LIMIT" and limit_price:
            fill_price = float(limit_price)
        elif side_up == "BUY" and (quote.get("ask_price") or 0) > 0:
            fill_price = float(quote["ask_price"])
        elif side_up == "SELL" and (quote.get("bid_price") or 0) > 0:
            fill_price = float(quote["bid_price"])
        else:
            fill_price = float(quote["price"])

        quote = await cls.fetch_live_rh_quote(sym)
        if not quote or float(quote.get("last_trade_price") or 0) <= 0:
            return {"error": f"Unable to fetch a valid live quote for {sym}."}

        if order_type == "MARKET":
            fill_price = float(quote.get("ask_price") or quote.get("last_trade_price")) if side == "BUY" else float(quote.get("bid_price") or quote.get("last_trade_price"))
        else:
            if limit_price is None or float(limit_price) <= 0:
                return {"error": "limit_price is required for LIMIT orders."}
            fill_price = float(limit_price)
       
        notional = round(fill_price * qty_f, 4)
        order_id = uuid.uuid4()
        realized_pnl = 0.0

        sub_meta = _active_subagent_meta.get() or {}
        proc_meta = _active_process_meta.get() or {}
        subagent_task_id = sub_meta.get("task_id")
        subagent_role = sub_meta.get("role")

        if source == "MANUAL-HUD":
            executor_type = "MANUAL_HUD"
            process_name = "hud_ticket"
        elif subagent_role:
            executor_type = "SUBAGENT"
            process_name = proc_meta.get("process_name") or f"worker:{subagent_role}"
        else:
            executor_type = proc_meta.get("executor_type") or "MAIN_AGENT"
            process_name = proc_meta.get("process_name") or "dialogue_turn"

        eff_task_desc = (task_description or proc_meta.get("task_description") or "").strip()
        eff_source = f"SUBAGENT:{subagent_role.upper()}" if subagent_role else source

        async with db.pool.acquire() as conn:
            async with conn.transaction():
                acct = await conn.fetchrow(
                    """
                    SELECT mode, agentic_allowed, equity_cash_balance, crypto_cash_balance
                    FROM public.trading_accounts
                    WHERE account_id = $1 FOR UPDATE
                    """,
                    account_id,
                )
                if not acct:
                    return {"status": "rejected", "reason": f"Account '{account_id}' not found"}
                if not acct["agentic_allowed"]:
                    return {
                        "status": "rejected",
                        "reason": f"Account '{account_id}' has agentic_allowed=false",
                    }
                if acct["mode"] != "sim":
                    return {
                        "status": "rejected",
                        "reason": f"Account '{account_id}' is in LIVE mode; live execution is locked",
                    }

                cash = float(acct[cash_col])
                pos = await conn.fetchrow(
                    """
                    SELECT shares, avg_cost FROM public.trading_positions
                    WHERE account_id = $1 AND sub_account = $2 AND symbol = $3 FOR UPDATE
                    """,
                    account_id,
                    sub_acct,
                    sym,
                )
                cur_shares = float(pos["shares"]) if pos else 0.0
                cur_avg = float(pos["avg_cost"]) if pos else 0.0

                if side_up == "BUY":
                    if cash < notional:
                        return {
                            "status": "rejected",
                            "reason": f"Insufficient {sub_acct} buying power (${cash:,.2f} available vs ${notional:,.2f} needed)",
                        }
                    new_shares = cur_shares + qty_f
                    new_avg = ((cur_shares * cur_avg) + notional) / new_shares
                    new_cash = cash - notional
                    await conn.execute(
                        f"UPDATE public.trading_accounts SET {cash_col} = $2, updated_at = now() WHERE account_id = $1",
                        account_id,
                        new_cash,
                    )
                    await conn.execute(
                        """
                        INSERT INTO public.trading_positions (account_id, sub_account, symbol, shares, avg_cost, updated_at)
                        VALUES ($1, $2, $3, $4, $5, now())
                        ON CONFLICT (account_id, sub_account, symbol)
                        DO UPDATE SET shares = $4, avg_cost = $5, updated_at = now();
                        """,
                        account_id,
                        sub_acct,
                        sym,
                        new_shares,
                        new_avg,
                    )
                else:
                    if cur_shares + 1e-8 < qty_f:
                        return {
                            "status": "rejected",
                            "reason": f"Insufficient {sub_acct} shares ({cur_shares} held vs {qty_f} requested)",
                        }
                    new_shares = max(0.0, cur_shares - qty_f)
                    realized_pnl = round((fill_price - cur_avg) * qty_f, 4)
                    new_cash = cash + notional
                    await conn.execute(
                        f"UPDATE public.trading_accounts SET {cash_col} = $2, updated_at = now() WHERE account_id = $1",
                        account_id,
                        new_cash,
                    )
                    if new_shares <= 1e-8:
                        await conn.execute(
                            "DELETE FROM public.trading_positions WHERE account_id = $1 AND sub_account = $2 AND symbol = $3",
                            account_id,
                            sub_acct,
                            sym,
                        )
                    else:
                        await conn.execute(
                            "UPDATE public.trading_positions SET shares = $4, updated_at = now() WHERE account_id = $1 AND sub_account = $2 AND symbol = $3",
                            account_id,
                            sub_acct,
                            sym,
                            new_shares,
                        )

                await conn.execute(
                    """
                    INSERT INTO public.trading_orders (
                        order_id, account_id, sub_account, mode, session_id,
                        executor_type, process_name, task_description,
                        subagent_task_id, subagent_role, source,
                        symbol, side, order_type, qty, fill_price, notional_value,
                        realized_pnl, rationale, quote_snapshot
                    )
                    VALUES ($1, $2, $3, 'sim', $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19::jsonb);
                    """,
                    order_id,
                    account_id,
                    sub_acct,
                    session_id,
                    executor_type,
                    process_name,
                    eff_task_desc,
                    subagent_task_id,
                    subagent_role,
                    eff_source,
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
                    account_id=account_id,
                    sub_account=sub_acct,
                    symbol=sym,
                    side=side_up,
                    qty=qty_f,
                    fill_price=round(fill_price, 4),
                    realized_pnl=round(realized_pnl, 2),
                    executor_type=executor_type,
                    process_name=process_name,
                    task_description=eff_task_desc,
                    subagent_role=subagent_role or "",
                    source=eff_source,
                    rationale=rationale or "",
                )
            except Exception:
                pass

        return {
            "status": "SIM_FILLED",
            "order_id": str(order_id),
            "account_id": account_id,
            "sub_account": sub_acct,
            "executor_type": executor_type,
            "process_name": process_name,
            "subagent_role": subagent_role,
            "task_description": eff_task_desc,
            "symbol": sym,
            "side": side_up,
            "qty": qty_f,
            "fill_price": round(fill_price, 4),
            "notional_value": round(notional, 2),
            "realized_pnl": round(realized_pnl, 2),
            f"{sub_acct}_buying_power_remaining": round(new_cash, 2),
        }

    @classmethod
    async def get_order_history(
        cls,
        symbol: Optional[str] = None,
        sub_account: Optional[str] = None,
        executor_type: Optional[str] = None,
        limit: int = 50,
        account_id: str = "sim_mcp_default",
    ) -> List[Dict[str, Any]]:
        if not db.pool:
            return []
        capped = max(1, min(int(limit), 200))
        clauses = ["account_id = $1"]
        params: List[Any] = [account_id]
        if symbol:
            params.append(symbol.strip().upper())
            clauses.append(f"symbol = ${len(params)}")
        if sub_account in ("equity", "crypto"):
            params.append(sub_account)
            clauses.append(f"sub_account = ${len(params)}")
        if executor_type:
            params.append(executor_type.strip().upper())
            clauses.append(f"executor_type = ${len(params)}")
        params.append(capped)
        where_sql = " AND ".join(clauses)

        async with db.pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT order_id::text, sub_account, session_id,
                       executor_type, process_name, task_description,
                       subagent_task_id, subagent_role, source,
                       symbol, side, order_type,
                       qty, fill_price, notional_value, realized_pnl, rationale, created_at
                FROM public.trading_orders
                WHERE {where_sql}
                ORDER BY created_at DESC LIMIT ${len(params)}
                """,
                *params,
            )

        out: List[Dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            for k in ("qty", "fill_price", "notional_value", "realized_pnl"):
                item[k] = float(item[k])
            if item.get("created_at"):
                item["created_at"] = item["created_at"].isoformat()
            out.append(item)
        return out

    @classmethod
    async def get_analytics_summary(cls, account_id: str = "sim_mcp_default") -> Dict[str, Any]:
        """Aggregates realized/unrealized P&L, win rate, profit factor, and per-symbol attribution."""
        if not db.pool:
            return {"error": "Database pool unavailable"}

        acct_state = await cls.get_account_state(account_id=account_id, include_watchlist_quotes=False)
        if not acct_state:
            return {"error": f"Account '{account_id}' not found or DB pool uninitialized"}
        if "error" in acct_state:
            return acct_state

        async with db.pool.acquire() as conn:
            sell_rows = await conn.fetch(
                """
                SELECT symbol, sub_account, executor_type, subagent_role,
                       realized_pnl, notional_value, created_at
                FROM public.trading_orders
                WHERE account_id = $1 AND side = 'SELL'
                ORDER BY created_at ASC
                """,
                account_id,
            )
            total_orders = await conn.fetchval(
                "SELECT COUNT(*) FROM public.trading_orders WHERE account_id = $1",
                account_id,
            )

        wins = [float(r["realized_pnl"]) for r in sell_rows if float(r["realized_pnl"]) > 0]
        losses = [float(r["realized_pnl"]) for r in sell_rows if float(r["realized_pnl"]) < 0]
        realized_total = sum(float(r["realized_pnl"]) for r in sell_rows)
        gross_profit = sum(wins)
        gross_loss = abs(sum(losses))
        profit_factor = (
            round(gross_profit / gross_loss, 2)
            if gross_loss > 0
            else (99.0 if gross_profit > 0 else 0.0)
        )
        closed_count = len(sell_rows)
        win_rate = round((len(wins) / closed_count) * 100.0, 1) if closed_count > 0 else 0.0

        by_symbol: Dict[str, Dict[str, Any]] = {}
        for r in sell_rows:
            s = r["symbol"]
            entry = by_symbol.setdefault(
                s, {"symbol": s, "trades": 0, "realized_pnl": 0.0, "wins": 0}
            )
            pnl = float(r["realized_pnl"])
            entry["trades"] += 1
            entry["realized_pnl"] = round(entry["realized_pnl"] + pnl, 2)
            if pnl > 0:
                entry["wins"] += 1

        by_agent: Dict[str, Dict[str, Any]] = {}
        for r in sell_rows:
            ag = r["subagent_role"] or r["executor_type"] or "MAIN_AGENT"
            entry = by_agent.setdefault(ag, {"agent": ag, "closed_trades": 0, "realized_pnl": 0.0})
            entry["closed_trades"] += 1
            entry["realized_pnl"] = round(entry["realized_pnl"] + float(r["realized_pnl"]), 2)

        total_eq = float(acct_state.get("total_equity") or 0.0)
        unreal_pnl = float(acct_state.get("unrealized_pnl") or 0.0)
        ret_pct = float(acct_state.get("total_return_pct") or 0.0)

        return {
            "account_id": account_id,
            "total_equity": total_eq,
            "total_return_pct": ret_pct,
            "unrealized_pnl": unreal_pnl,
            "realized_pnl": round(realized_total, 2),
            "net_pnl": round(realized_total + unreal_pnl, 2),
            "total_orders": int(total_orders or 0),
            "closed_trades": closed_count,
            "win_rate_pct": win_rate,
            "profit_factor": profit_factor,
            "avg_win": round(gross_profit / len(wins), 2) if wins else 0.0,
            "avg_loss": round(-gross_loss / len(losses), 2) if losses else 0.0,
            "by_symbol": sorted(by_symbol.values(), key=lambda x: x["realized_pnl"], reverse=True),
            "by_agent": sorted(by_agent.values(), key=lambda x: x["realized_pnl"], reverse=True),
        }

    @classmethod
    async def get_scanner_snapshot(cls, user_id: str = "zakk") -> Dict[str, Any]:
        """Computes RSI-14, SMA-20/50, 20D range %, and RelVol from stored Postgres daily bars."""
        if not db.pool:
            return {"rows": []}

        syms = await cls.get_watchlist(user_id=user_id)
        equities = [s for s in syms if not _is_crypto_symbol(s)]
        scanner_rows: List[Dict[str, Any]] = []

        async with db.pool.acquire() as conn:
            for sym in equities:
                bars = await conn.fetch(
                    """
                    SELECT begins_at, high_price, low_price, close_price, volume
                    FROM public.rh_equity_historical_bars
                    WHERE symbol = $1 AND interval = 'day'
                    ORDER BY begins_at DESC
                    LIMIT 60
                    """,
                    sym,
                )
                if len(bars) < 15:
                    continue
                closes = [float(b["close_price"]) for b in reversed(bars)]
                vols = [float(b["volume"] or 0) for b in reversed(bars)]
                last_px = closes[-1]
                prev_px = closes[-2]
                chg_pct = ((last_px - prev_px) / prev_px) * 100.0 if prev_px > 0 else 0.0

                deltas = [closes[i] - closes[i - 1] for i in range(-14, 0)]
                gains = sum(d for d in deltas if d > 0) / 14.0
                losses = abs(sum(d for d in deltas if d < 0)) / 14.0
                rsi_14 = (
                    100.0
                    if losses == 0
                    else round(100.0 - (100.0 / (1.0 + (gains / losses))), 1)
                )

                sma_20 = round(sum(closes[-20:]) / min(20, len(closes)), 2)
                sma_50 = round(sum(closes[-50:]) / min(50, len(closes)), 2)
                avg_vol_20 = sum(vols[-21:-1]) / max(1, len(vols[-21:-1]))
                rel_vol = round(vols[-1] / avg_vol_20, 2) if avg_vol_20 > 0 else 1.0

                signal = "NEUTRAL"
                if rsi_14 >= 70:
                    signal = "OVERBOUGHT"
                elif rsi_14 <= 30:
                    signal = "OVERSOLD"
                elif last_px > sma_20 > sma_50 and rel_vol >= 1.2:
                    signal = "BULL_TREND"
                elif last_px < sma_20 < sma_50:
                    signal = "BEAR_TREND"

                scanner_rows.append(
                    {
                        "symbol": sym,
                        "last_price": round(last_px, 2),
                        "chg_pct": round(chg_pct, 2),
                        "rsi_14": rsi_14,
                        "sma_20": sma_20,
                        "sma_50": sma_50,
                        "rel_vol": rel_vol,
                        "signal": signal,
                    }
                )

        return {"rows": scanner_rows}
    
    @classmethod
    async def check_risk_guardrails(
        cls,
        conn,
        account_id: str,
        sub_account: str,
        symbol: str,
        side: str,
        notional: float,
        cur_shares: float,
        fill_price: float,
        total_equity: float,
        starting_total: float,
        max_position_pct: float = 0.25,
        cooldown_seconds: int = 300,
        max_daily_loss_pct: float = 0.03,
    ) -> Optional[str]:
        """Return a rejection reason string if any risk rule is violated, else None."""
        # 1. Anti-churn cooldown check (prevent flipping BUY->SELL or SELL->BUY within 5 mins)
        last_order = await conn.fetchrow(
            """
            SELECT side, created_at FROM public.trading_orders
            WHERE account_id = $1 AND symbol = $2
            ORDER BY created_at DESC LIMIT 1
            """,
            account_id,
            symbol,
        )
        if last_order and last_order["side"] != side:
            age_sec = (datetime.now(timezone.utc) - last_order["created_at"]).total_seconds()
            if age_sec < cooldown_seconds:
                wait_s = int(cooldown_seconds - age_sec)
                return f"Anti-churn cooldown active on {symbol} ({wait_s}s remaining before reversing side)"

        # 2. Max single-symbol concentration limit on BUY orders
        if side == "BUY" and total_equity > 0:
            projected_val = (cur_shares * fill_price) + notional
            conc_pct = projected_val / total_equity
            if conc_pct > max_position_pct:
                return (
                    f"Concentration limit exceeded for {symbol}: "
                    f"{conc_pct*100:.1f}% > {max_position_pct*100:.0f}% max portfolio weight"
                )

        # 3. Daily realized loss circuit breaker
        today_realized = await conn.fetchval(
            """
            SELECT COALESCE(SUM(realized_pnl), 0)
            FROM public.trading_orders
            WHERE account_id = $1 AND created_at >= date_trunc('day', now())
            """,
            account_id,
        )
        if starting_total > 0 and float(today_realized) <= -(starting_total * max_daily_loss_pct):
            await conn.execute(
                "UPDATE public.trading_accounts SET trading_enabled = false WHERE account_id = $1",
                account_id,
            )
            return f"Daily drawdown circuit breaker tripped (${float(today_realized):,.2f} realized loss today). Trading halted."

        return None
    
    @classmethod
    async def query_slice(cls, args: Dict[str, Any]) -> Dict[str, Any]:
        from tools.memory_store import _get_pg_pool
        pool = await _get_pg_pool()
        if not pool:
            return {"error": "Database unavailable"}

        source = str(args.get("source") or "ephemeral").lower()
        symbol = str(args.get("symbol") or "").upper()
        offset = max(0, int(args.get("offset") or 0))
        limit = min(50, max(1, int(args.get("limit") or 20)))

        async with pool.acquire() as conn:
            if source == "ephemeral":
                cache_key = str(args.get("cache_key") or "")
                row = await conn.fetchrow(
                    "SELECT tool_name, symbol, row_count, records, updated_at FROM public.rh_ephemeral_datasets WHERE cache_key = $1",
                    cache_key,
                )
                if not row:
                    return {"error": f"No cached dataset found for cache_key='{cache_key}'"}
                records = json.loads(row["records"]) if isinstance(row["records"], str) else row["records"]
                return {
                    "tool_name": row["tool_name"],
                    "symbol": row["symbol"],
                    "total_rows": row["row_count"],
                    "offset": offset,
                    "limit": limit,
                    "slice": records[offset : offset + limit],
                }

            if source == "changes":
                rows = await conn.fetch("""
                    SELECT change_id, tool_name, symbol, period_key, changed_at, diff
                    FROM public.rh_data_changes
                    WHERE ($1 = '' OR symbol = $1)
                    ORDER BY changed_at DESC
                    OFFSET $2 LIMIT $3
                """, symbol, offset, limit)
                return {
                    "changes": [
                        {
                            "change_id": r["change_id"],
                            "tool_name": r["tool_name"],
                            "symbol": r["symbol"],
                            "period_key": r["period_key"],
                            "changed_at": r["changed_at"].isoformat(),
                            "diff": json.loads(r["diff"]) if isinstance(r["diff"], str) else r["diff"],
                        }
                        for r in rows
                    ]
                }

            if source == "fundamentals":
                tool_name = str(args.get("tool_name") or "get_financials")
                row = await conn.fetchrow("""
                    SELECT symbol, period_key, valid_from, last_verified_at, payload
                    FROM public.rh_financial_records
                    WHERE tool_name = $1 AND symbol = $2 AND is_current = true
                    ORDER BY valid_from DESC LIMIT 1
                """, tool_name, symbol)
                if not row:
                    return {"error": f"No stored fundamental record for {tool_name} ({symbol})"}
                return {
                    "tool_name": tool_name,
                    "symbol": row["symbol"],
                    "period_key": row["period_key"],
                    "valid_from": row["valid_from"].isoformat(),
                    "last_verified_at": row["last_verified_at"].isoformat(),
                    "payload": json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"],
                }

            return {"error": f"Unknown source '{source}'. Use 'ephemeral', 'changes', or 'fundamentals'."}
    
    @classmethod
    def register_with_mcp(cls, mcp_manager: MCPToolManager) -> None:
        cls._mcp = mcp_manager

        watchlist_tool_schema = {
            "type": "function",
            "function": {
                "name": "sim_manage_watchlist",
                "description": "Add or remove a ticker symbol on the user's Postgres trading watchlist displayed in Sector 04 HUD.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["add", "remove"]},
                        "symbol": {"type": "string", "description": "Ticker symbol (e.g., NVDA, AMD, ETH-USD)."},
                    },
                    "required": ["action", "symbol"],
                },
            },
        }

        async def _dispatch(tool_name: str, raw_args: str) -> str:
            args = json.loads(raw_args or "{}")
            session = _active_trading_session.get()
            sid = getattr(session, "session_id", None)
            acct_id = args.get("account_id") or "sim_mcp_default"

            if tool_name == "sim_get_account":
                return json.dumps(await cls.get_account_state(account_id=acct_id, include_watchlist_quotes=True))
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
                        account_id=acct_id,
                    )
                )
            if tool_name == "sim_get_order_history":
                return json.dumps(
                    {
                        "orders": await cls.get_order_history(
                            symbol=args.get("symbol"),
                            sub_account=args.get("sub_account"),
                            limit=int(args.get("limit", 25)),
                            account_id=acct_id,
                        )
                    }
                )
            if tool_name == "sim_manage_watchlist":
                return json.dumps(
                    await cls.manage_watchlist(
                        action=args.get("action", "add"),
                        symbol=args.get("symbol", ""),
                    )
                )
            if tool_name == "sim_get_stored_historicals":
                return json.dumps(
                    await cls.get_symbol_historicals(
                        symbol=args.get("symbol", ""),
                    )
                )
            if tool_name == "rh_query_slice":
                return await cls.query_slice(source=args.get("source",""))
                
            return json.dumps({"error": f"Unknown sim tool: {tool_name}"})

        for schema in [*SIM_TRADING_TOOLS, watchlist_tool_schema]:
            t_name = schema["function"]["name"]
            mcp_manager.register_virtual_tool(
                schema,
                lambda raw_args, name=t_name: _dispatch(name, raw_args),
                eager=False,
            )
    