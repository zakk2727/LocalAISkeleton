import asyncio
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

# Ensure /ai-platform and /ai-platform/backend are importable
for p in ("/ai-platform", "/ai-platform/backend"):
    if p not in sys.path:
        sys.path.insert(0, p)

from rh_data_gateway import RobinhoodDataGateway, _get_pool

CRYPTO_TICKERS = {"BTC", "ETH", "SOL", "DOGE", "XRP", "ADA", "AVAX", "LTC", "LINK", "SHIB", "ETC", "ZEC"}

def _is_crypto_symbol(symbol: str) -> bool:
    sym = symbol.strip().upper()
    return "-USD" in sym or sym in CRYPTO_TICKERS

async def sim_get_account(account_id: str = "sim_mcp_default") -> Dict[str, Any]:
    """Retrieve the simulated Robinhood MCP paper-trading account summary:
    separate equity (RHS) and crypto (RHC) buying power, total equity,
    unrealized P&L, and open positions.
    """
    pool = await _get_pool()
    if not pool:
        return {"error": "Database pool unavailable"}

    async with pool.acquire() as conn:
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

        # Pull latest cached quote snapshots from Postgres
        eq_quotes = await conn.fetch(
            """
            SELECT DISTINCT ON (symbol) symbol, effective_price
            FROM public.rh_equity_quote_snapshots
            ORDER BY symbol, captured_at DESC
            """
        )
        cr_quotes = await conn.fetch(
            """
            SELECT DISTINCT ON (symbol) symbol, effective_price
            FROM public.rh_crypto_quote_snapshots
            ORDER BY symbol, captured_at DESC
            """
        )

    latest_px = {r["symbol"]: float(r["effective_price"]) for r in [*eq_quotes, *cr_quotes]}
    eq_cash = float(acct["equity_cash_balance"])
    cr_cash = float(acct["crypto_cash_balance"])
    start_total = float(acct["starting_equity_cash"]) + float(acct["starting_crypto_cash"])

    positions: List[Dict[str, Any]] = []
    eq_mkt_val = 0.0
    cr_mkt_val = 0.0
    total_unrealized = 0.0

    for r in pos_rows:
        sym = r["symbol"]
        sub = r["sub_account"]
        shares = float(r["shares"])
        avg_cost = float(r["avg_cost"])
        px = latest_px.get(sym, avg_cost)
        mkt_val = shares * px
        unrealized = (px - avg_cost) * shares
        total_unrealized += unrealized
        if sub == "crypto":
            cr_mkt_val += mkt_val
        else:
            eq_mkt_val += mkt_val

        positions.append({
            "sub_account": sub,
            "symbol": sym,
            "shares": round(shares, 8),
            "avg_cost": round(avg_cost, 4),
            "last_price": round(px, 4),
            "market_value": round(mkt_val, 2),
            "unrealized_pnl": round(unrealized, 2),
        })

    total_cash = eq_cash + cr_cash
    total_mkt_val = eq_mkt_val + cr_mkt_val
    total_equity = total_cash + total_mkt_val

    return {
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

async def sim_place_order(
    symbol: str,
    side: str,
    qty: float,
    order_type: str = "MARKET",
    limit_price: Optional[float] = None,
    rationale: str = "",
    agent_id: str = "quant",
    account_id: str = "sim_mcp_default",
) -> Dict[str, Any]:
    """Execute a simulated paper-trading BUY or SELL order priced using the latest
    quote snapshot in Postgres (or limit_price for LIMIT orders), persist to Postgres,
    and update positions.
    """
    pool = await _get_pool()
    if not pool:
        return {"status": "rejected", "reason": "Database pool unavailable"}

    sym = symbol.strip().upper()
    side_up = side.strip().upper()
    qty_f = float(qty)
    if side_up not in ("BUY", "SELL") or qty_f <= 0:
        return {"status": "rejected", "reason": "Invalid side or quantity"}

    sub_acct = "crypto" if _is_crypto_symbol(sym) else "equity"
    cash_col = "crypto_cash_balance" if sub_acct == "crypto" else "equity_cash_balance"

    async with pool.acquire() as conn:
        # Resolve fill price from limit_price or most recent snapshot
        if order_type.upper() == "LIMIT" and limit_price and float(limit_price) > 0:
            fill_price = float(limit_price)
        elif sub_acct == "crypto":
            q_row = await conn.fetchrow(
                """
                SELECT effective_price, bid_price, ask_price
                FROM public.rh_crypto_quote_snapshots
                WHERE symbol = $1 ORDER BY captured_at DESC LIMIT 1
                """,
                sym,
            )
            if not q_row:
                return {"status": "rejected", "reason": f"No quote snapshot found for {sym}; fetch quote first."}
            if side_up == "BUY" and (q_row["ask_price"] or 0) > 0:
                fill_price = float(q_row["ask_price"])
            elif side_up == "SELL" and (q_row["bid_price"] or 0) > 0:
                fill_price = float(q_row["bid_price"])
            else:
                fill_price = float(q_row["effective_price"])
        else:
            q_row = await conn.fetchrow(
                """
                SELECT effective_price, bid_price, ask_price
                FROM public.rh_equity_quote_snapshots
                WHERE symbol = $1 ORDER BY captured_at DESC LIMIT 1
                """,
                sym,
            )
            if not q_row:
                return {"status": "rejected", "reason": f"No quote snapshot found for {sym}; fetch quote first."}
            if side_up == "BUY" and (q_row["ask_price"] or 0) > 0:
                fill_price = float(q_row["ask_price"])
            elif side_up == "SELL" and (q_row["bid_price"] or 0) > 0:
                fill_price = float(q_row["bid_price"])
            else:
                fill_price = float(q_row["effective_price"])

        notional = round(fill_price * qty_f, 4)
        order_id = uuid.uuid4()
        realized_pnl = 0.0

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
                return {"status": "rejected", "reason": f"Account '{account_id}' has agentic_allowed=false"}
            if acct["mode"] != "sim":
                return {"status": "rejected", "reason": f"Account '{account_id}' is in LIVE mode; execution locked"}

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
                        "reason": f"Insufficient {sub_acct} buying power (${cash:,.2f} vs ${notional:,.2f} needed)",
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
                    DO UPDATE SET shares = $4, avg_cost = $5, updated_at = now()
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
                    order_id, account_id, sub_account, mode,
                    executor_type, process_name, subagent_role, source,
                    symbol, side, order_type, qty, fill_price, notional_value,
                    realized_pnl, rationale
                )
                VALUES ($1, $2, $3, 'sim', 'SUBAGENT', $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14)
                """,
                order_id,
                account_id,
                sub_acct,
                f"worker:{agent_id}",
                agent_id,
                f"SUBAGENT:{agent_id.upper()}",
                sym,
                side_up,
                order_type.upper(),
                qty_f,
                fill_price,
                notional,
                realized_pnl,
                rationale or "",
            )

    return {
        "status": "SIM_FILLED",
        "order_id": str(order_id),
        "account_id": account_id,
        "sub_account": sub_acct,
        "agent_id": agent_id,
        "symbol": sym,
        "side": side_up,
        "qty": qty_f,
        "fill_price": round(fill_price, 4),
        "notional_value": round(notional, 2),
        "realized_pnl": round(realized_pnl, 2),
        f"{sub_acct}_buying_power_remaining": round(new_cash, 2),
    }

async def sim_get_order_history(
    symbol: Optional[str] = None,
    sub_account: Optional[str] = None,
    limit: int = 25,
    account_id: str = "sim_mcp_default",
) -> Dict[str, Any]:
    """Query past simulated paper-trading orders, fills, realized P&L,
    sub-agent attributions, and rationales from Postgres.
    """
    pool = await _get_pool()
    if not pool:
        return {"orders": []}

    capped = max(1, min(int(limit), 200))
    clauses = ["account_id = $1"]
    params: List[Any] = [account_id]
    if symbol:
        params.append(symbol.strip().upper())
        clauses.append(f"symbol = ${len(params)}")
    if sub_account in ("equity", "crypto"):
        params.append(sub_account)
        clauses.append(f"sub_account = ${len(params)}")
    params.append(capped)
    where_sql = " AND ".join(clauses)

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT order_id::text, sub_account, executor_type, process_name,
                   subagent_role, source, symbol, side, order_type,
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
    return {"orders": out}

async def sim_manage_watchlist(
    action: str,
    symbol: str,
    user_id: str = "zakk",
) -> Dict[str, Any]:
    """Add or remove a ticker symbol on the user's Postgres trading watchlist
    displayed in Sector 04 HUD.
    """
    pool = await _get_pool()
    if not pool:
        return {"status": "error", "reason": "Database pool unavailable"}

    sym = symbol.strip().upper()
    act = action.strip().lower()
    sub_acct = "crypto" if _is_crypto_symbol(sym) else "equity"

    async with pool.acquire() as conn:
        if act == "add":
            await conn.execute(
                """
                INSERT INTO public.trading_watchlist (user_id, symbol, sub_account, source)
                VALUES ($1, $2, $3, 'QUANT_AGENT')
                ON CONFLICT (user_id, symbol) DO UPDATE SET source = EXCLUDED.source
                """,
                user_id,
                sym,
                sub_acct,
            )
        elif act == "remove":
            await conn.execute(
                "DELETE FROM public.trading_watchlist WHERE user_id = $1 AND symbol = $2",
                user_id,
                sym,
            )
        else:
            return {"status": "error", "reason": "Action must be 'add' or 'remove'"}

        rows = await conn.fetch(
            "SELECT symbol FROM public.trading_watchlist WHERE user_id = $1 ORDER BY sub_account ASC, added_at ASC",
            user_id,
        )

    return {
        "status": "ok",
        "action": act,
        "symbol": sym,
        "watchlist": [r["symbol"] for r in rows],
    }

async def sim_get_stored_historicals(
    symbol: str,
    interval: str = "day",
    limit: int = 30,
) -> Dict[str, Any]:
    """Retrieve stored historical OHLCV bars with pct_change and sma_20 from Postgres."""
    pool = await _get_pool()
    if not pool:
        return {"error": "Database pool unavailable"}

    sym = symbol.strip().upper()
    capped = max(1, min(int(limit), 500))
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT begins_at, open, high, low, close, volume, pct_change, sma_20
            FROM public.v_equity_bars_clean
            WHERE symbol = $1 AND interval = $2
            ORDER BY begins_at DESC
            LIMIT $3
            """,
            sym,
            interval,
            capped,
        )
    bars = []
    for r in reversed(rows):
        bars.append({
            "begins_at": r["begins_at"].isoformat(),
            "open": float(r["open"]) if r["open"] is not None else None,
            "high": float(r["high"]) if r["high"] is not None else None,
            "low": float(r["low"]) if r["low"] is not None else None,
            "close": float(r["close"]) if r["close"] is not None else None,
            "volume": int(r["volume"]) if r["volume"] is not None else None,
            "pct_change": float(r["pct_change"]) if r["pct_change"] is not None else None,
            "sma_20": float(r["sma_20"]) if r["sma_20"] is not None else None,
        })
    return {"symbol": sym, "interval": interval, "count": len(bars), "bars": bars}

async def rh_query_slice(
    source: str,
    cache_key: str = "",
    symbol: str = "",
    tool_name: str = "get_financials",
    offset: int = 0,
    limit: int = 20,
) -> Dict[str, Any]:
    """Query paginated rows from cached Robinhood datasets (source='ephemeral' with cache_key),
    stored SCD-2 fundamentals (source='fundamentals' with symbol & tool_name),
    or field-level financial change diffs (source='changes' with optional symbol).
    """
    pool = await _get_pool()
    if not pool:
        return {"error": "Database unavailable"}

    src = source.strip().lower()
    sym = symbol.strip().upper()
    off = max(0, int(offset))
    lim = min(50, max(1, int(limit)))

    async with pool.acquire() as conn:
        if src == "ephemeral":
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
                "offset": off,
                "limit": lim,
                "slice": records[off : off + lim],
            }

        if src == "changes":
            rows = await conn.fetch(
                """
                SELECT change_id, tool_name, symbol, period_key, changed_at, diff
                FROM public.rh_data_changes
                WHERE ($1 = '' OR symbol = $1)
                ORDER BY changed_at DESC
                OFFSET $2 LIMIT $3
                """,
                sym,
                off,
                lim,
            )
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

        if src == "fundamentals":
            row = await conn.fetchrow(
                """
                SELECT symbol, period_key, valid_from, last_verified_at, payload
                FROM public.rh_financial_records
                WHERE tool_name = $1 AND symbol = $2 AND is_current = true
                ORDER BY valid_from DESC LIMIT 1
                """,
                tool_name,
                sym,
            )
            if not row:
                return {"error": f"No stored fundamental record for {tool_name} ({sym})"}
            return {
                "tool_name": tool_name,
                "symbol": row["symbol"],
                "period_key": row["period_key"],
                "valid_from": row["valid_from"].isoformat(),
                "last_verified_at": row["last_verified_at"].isoformat(),
                "payload": json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"],
            }

    return {"error": f"Unknown source '{source}'. Use 'ephemeral', 'changes', or 'fundamentals'."}
