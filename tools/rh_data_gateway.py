import asyncio
import hashlib
import json
import time
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

WORKSPACE_TMP = "/ai-platform/workspace/tmp"
_FALLBACK_POOL = None

for p in ("/ai-platform", "/ai-platform/tools", "/ai-platform/tools/utils", "/ai-platform/backend"):
    if p not in sys.path:
        sys.path.insert(0, p)

async def _get_pool():
    """Return the active backend db.pool, or create a lazy asyncpg pool from pg_conn env vars."""
    try:
        from backend.core.database import db
        if getattr(db, "pool", None) is not None:
            return db.pool
    except ImportError:
        pass

    global _FALLBACK_POOL
    if _FALLBACK_POOL is None:
        import asyncpg
        try:
            from utils.pg_conn import PG_HOST, PG_PORT, PG_DB, PG_USER, PG_PASS, PG_CONNECT_TIMEOUT
            _FALLBACK_POOL = await asyncpg.create_pool(
                host=PG_HOST,
                port=PG_PORT,
                database=PG_DB,
                user=PG_USER,
                password=PG_PASS,
                timeout=PG_CONNECT_TIMEOUT,
                min_size=1,
                max_size=4,
            )
        except ImportError:
            dsn = os.getenv(
                "DATABASE_URL",
                f"postgresql://{PG_USER}:{PG_PASS}@{PG_HOST}:{PG_PORT}/{PG_DB}",
            )
            _FALLBACK_POOL = await asyncpg.create_pool(dsn=dsn, min_size=1, max_size=4)
    return _FALLBACK_POOL

def _canonical_hash(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _compute_dict_diff(old_obj: Any, new_obj: Any, prefix: str = "") -> Dict[str, Dict[str, Any]]:
    """Recursively compute field-level {path: {'old': ..., 'new': ...}} diffs."""
    diffs: Dict[str, Dict[str, Any]] = {}
    if isinstance(old_obj, dict) and isinstance(new_obj, dict):
        all_keys = set(old_obj.keys()) | set(new_obj.keys())
        for k in sorted(all_keys):
            path = f"{prefix}.{k}" if prefix else str(k)
            if k not in old_obj:
                diffs[path] = {"old": None, "new": new_obj[k]}
            elif k not in new_obj:
                diffs[path] = {"old": old_obj[k], "new": None}
            else:
                diffs.update(_compute_dict_diff(old_obj[k], new_obj[k], path))
    elif old_obj != new_obj:
        diffs[prefix or "value"] = {"old": old_obj, "new": new_obj}
    return diffs


def _parse_json_safe(raw_output: str) -> Optional[Any]:
    if not raw_output or not isinstance(raw_output, str):
        return None
    s = raw_output.strip()
    if not (s.startswith("{") or s.startswith("[")):
        return None
    try:
        return json.loads(s)
    except Exception:
        return None


def _parse_ts(val: Any) -> Optional[datetime]:
    if not val:
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    try:
        return datetime.fromisoformat(str(val).replace("Z", "+00:00"))
    except Exception:
        return None


class RobinhoodDataGateway:
    """
    Intercepts heavy Robinhood GET tool outputs, persists them into Postgres
    (with SCD-2 change tracking for fundamentals & upserts for time-series)
    and Qdrant (for SEC filings / long text), returning compact receipts to LLMs.
    """

    TIME_SERIES_TOOLS = {
        "get_equity_historicals",
        "get_index_historicals",
        "get_option_historicals",
        "get_equity_technical_indicators",
    }

    LONG_TEXT_TOOLS = {
        "get_sec_filing",
        "get_sec_filing_index",
        "get_sec_filing_facts",
        "get_sec_filing_facts_catalog",
    }

    SCD2_FUNDAMENTAL_TOOLS = {
        "get_financials",
        "get_earnings_results",
        "get_equity_analyst_ratings",
        "get_equity_price_book",
    }

    EPHEMERAL_TABULAR_TOOLS = {
        "get_option_chains",
        "get_option_instruments",
        "get_equity_orders",
        "get_option_orders",
        "get_crypto_orders",
        "get_pnl_trade_history",
        "get_realized_pnl",
        "get_politician_trades",
        "get_scanner_datapoints",
        "get_scanner_filter_specs",
        "run_scan",
    }

    @classmethod
    async def ensure_schema(cls, pool) -> None:
        if not pool:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS public.rh_technical_indicators (
                    symbol text NOT NULL,
                    indicator_type text NOT NULL,
                    interval text NOT NULL,
                    period int NOT NULL DEFAULT 0,
                    begins_at timestamptz NOT NULL,
                    value numeric(18, 6),
                    components jsonb DEFAULT '{}'::jsonb,
                    ingested_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (symbol, indicator_type, interval, period, begins_at)
                );

                CREATE TABLE IF NOT EXISTS public.rh_financial_records (
                    record_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
                    tool_name text NOT NULL,
                    symbol text NOT NULL,
                    period_key text NOT NULL,
                    payload_hash text NOT NULL,
                    payload jsonb NOT NULL,
                    valid_from timestamptz NOT NULL DEFAULT now(),
                    valid_to timestamptz,
                    is_current boolean NOT NULL DEFAULT true,
                    last_verified_at timestamptz NOT NULL DEFAULT now()
                );
                CREATE UNIQUE INDEX IF NOT EXISTS uq_rh_fin_current
                    ON public.rh_financial_records (tool_name, symbol, period_key)
                    WHERE is_current = true;

                CREATE TABLE IF NOT EXISTS public.rh_data_changes (
                    change_id bigserial PRIMARY KEY,
                    tool_name text NOT NULL,
                    symbol text NOT NULL,
                    period_key text NOT NULL,
                    changed_at timestamptz NOT NULL DEFAULT now(),
                    diff jsonb NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_rh_data_changes_sym
                    ON public.rh_data_changes (symbol, changed_at DESC);

                CREATE TABLE IF NOT EXISTS public.rh_ephemeral_datasets (
                    tool_name text NOT NULL,
                    cache_key text NOT NULL,
                    symbol text,
                    row_count integer NOT NULL DEFAULT 0,
                    summary jsonb NOT NULL DEFAULT '{}'::jsonb,
                    records jsonb NOT NULL DEFAULT '[]'::jsonb,
                    updated_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (tool_name, cache_key)
                );

                CREATE TABLE IF NOT EXISTS public.rh_sec_filings (
                    filing_id text NOT NULL,
                    section text NOT NULL DEFAULT 'TOC',
                    symbol text NOT NULL,
                    form_type text,
                    filing_date date,
                    char_count integer NOT NULL DEFAULT 0,
                    qdrant_ingested boolean NOT NULL DEFAULT false,
                    raw_text text NOT NULL,
                    ingested_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (filing_id, section)
                );

                CREATE OR REPLACE VIEW public.v_equity_bars_clean AS
                SELECT
                    symbol,
                    interval,
                    begins_at,
                    ROUND(open_price, 4) AS open,
                    ROUND(high_price, 4) AS high,
                    ROUND(low_price, 4) AS low,
                    ROUND(close_price, 4) AS close,
                    volume,
                    ROUND(
                        ((close_price - LAG(close_price) OVER (PARTITION BY symbol, interval ORDER BY begins_at))
                        / NULLIF(LAG(close_price) OVER (PARTITION BY symbol, interval ORDER BY begins_at), 0)) * 100.0,
                        3
                    ) AS pct_change,
                    ROUND(
                        AVG(close_price) OVER (PARTITION BY symbol, interval ORDER BY begins_at ROWS BETWEEN 19 PRECEDING AND CURRENT ROW),
                        4
                    ) AS sma_20
                FROM public.rh_equity_historical_bars;
            """)

    @classmethod
    async def intercept(cls, tool_name: str, args: Dict[str, Any], raw_output: str) -> str:
        pool = await _get_pool()
        if not pool:
            return raw_output

        try:
            if tool_name in cls.TIME_SERIES_TOOLS:
                return await cls._handle_time_series(pool, tool_name, args, raw_output)
            if tool_name in cls.LONG_TEXT_TOOLS:
                return await cls._handle_long_text(pool, tool_name, args, raw_output)
            if tool_name in cls.SCD2_FUNDAMENTAL_TOOLS:
                return await cls._handle_scd2_fundamental(pool, tool_name, args, raw_output)
            if tool_name in cls.EPHEMERAL_TABULAR_TOOLS:
                return await cls._handle_ephemeral_tabular(pool, tool_name, args, raw_output)
        except Exception as e:
            # Fail-safe: never drop data; return truncated raw output with warning if storage fails
            if len(raw_output) > 6000:
                return json.dumps({
                    "warning": f"Gateway storage error ({e}); truncated raw output",
                    "preview": raw_output[:4000]
                })
        return raw_output

    @classmethod
    async def _handle_time_series(cls, pool, tool_name: str, args: Dict[str, Any], raw_output: str) -> str:
        parsed = _parse_json_safe(raw_output)
        if not parsed:
            return raw_output

        symbol = str(args.get("symbol") or (args.get("symbols") or ["UNKNOWN"])[0]).upper()
        interval = str(args.get("interval") or "day")

        if tool_name == "get_equity_historicals":
            if isinstance(parsed, list):
                bars = parsed
            elif parsed.get("data", {}).get("results"):
                bars = parsed["data"]["results"][0].get("historicals") or []
            elif parsed.get("results") and isinstance(parsed["results"][0], dict) and "historicals" in parsed["results"][0]:
                bars = parsed["results"][0]["historicals"]
            else:
                bars = parsed.get("historicals") or parsed.get("results") or []
            
            #bars = parsed if isinstance(parsed, list) else (parsed.get("historicals") or parsed.get("results") or [])
            upserted = 0
            async with pool.acquire() as conn:
                for b in bars:
                    ts = _parse_ts(b.get("begins_at") or b.get("timestamp") or b.get("time"))
                    if not ts:
                        continue
                    await conn.execute("""
                        INSERT INTO public.rh_equity_historical_bars
                            (symbol, interval, bounds, begins_at, open_price, high_price, low_price, close_price, volume, interpolated)
                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                        ON CONFLICT (symbol, interval, begins_at) DO UPDATE SET
                            open_price = COALESCE(EXCLUDED.open_price, public.rh_equity_historical_bars.open_price),
                            high_price = GREATEST(public.rh_equity_historical_bars.high_price, EXCLUDED.high_price),
                            low_price = LEAST(public.rh_equity_historical_bars.low_price, EXCLUDED.low_price),
                            close_price = EXCLUDED.close_price,
                            volume = COALESCE(EXCLUDED.volume, public.rh_equity_historical_bars.volume),
                            interpolated = EXCLUDED.interpolated,
                            ingested_at = now()
                    """,
                        symbol,
                        interval,
                        str(args.get("bounds") or "regular"),
                        ts,
                        float(b.get("open_price") or b.get("open") or 0),
                        float(b.get("high_price") or b.get("high") or 0),
                        float(b.get("low_price") or b.get("low") or 0),
                        float(b.get("close_price") or b.get("close") or 0),
                        int(float(b.get("volume") or 0)),
                        bool(b.get("interpolated", False)),
                    )

                    upserted += 1

            closes = [
                float(b.get("close_price") or b.get("close") or 0)
                for b in bars
                if (b.get("close_price") or b.get("close"))
            ]
            return json.dumps({
                "status": "STORED_IN_POSTGRES",
                "table": "public.v_equity_bars_clean",
                "symbol": symbol,
                "interval": interval,
                "bars_upserted": upserted,
                "first_bar": bars[0].get("begins_at") if bars else None,
                "last_bar": bars[-1].get("begins_at") if bars else None,
                "latest_close": closes[-1] if closes else None,
                "period_high": max(closes) if closes else None,
                "period_low": min(closes) if closes else None,
                "query_hint": (
                    f"SELECT begins_at, open, high, low, close, volume, pct_change, sma_20 "
                    f"FROM public.v_equity_bars_clean WHERE symbol='{symbol}' AND interval='{interval}' "
                    f"ORDER BY begins_at DESC LIMIT 30"
                ),
            }, indent=2)

        if tool_name == "get_equity_technical_indicators":
            ind_type = str(args.get("indicator_type") or args.get("indicator") or "unknown").lower()
            period = int(args.get("period") or 0)
            series = (
                parsed
                if isinstance(parsed, list)
                else (parsed.get("values") or parsed.get("results") or parsed.get("data") or [])
            )
            upserted = 0
            async with pool.acquire() as conn:
                for pt in series:
                    ts = _parse_ts(pt.get("begins_at") or pt.get("timestamp") or pt.get("time"))
                    if not ts:
                        continue
                    val = pt.get("value")
                    if val is None and isinstance(pt.get(ind_type), (int, float)):
                        val = pt.get(ind_type)
                    await conn.execute("""
                        INSERT INTO public.rh_technical_indicators
                            (symbol, indicator_type, interval, period, begins_at, value, components)
                        VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb)
                        ON CONFLICT (symbol, indicator_type, interval, period, begins_at) DO UPDATE SET
                            value = EXCLUDED.value,
                            components = EXCLUDED.components,
                            ingested_at = now()
                    """,
                        symbol,
                        ind_type,
                        interval,
                        period,
                        ts,
                        float(val) if val is not None else None,
                        json.dumps(pt, default=str),
                    )
                    upserted += 1

            return json.dumps({
                "status": "STORED_IN_POSTGRES",
                "table": "public.rh_technical_indicators",
                "symbol": symbol,
                "indicator": ind_type,
                "interval": interval,
                "period": period,
                "points_upserted": upserted,
                "latest_point": series[-1] if series else None,
                "query_hint": (
                    f"SELECT begins_at, value, components FROM public.rh_technical_indicators "
                    f"WHERE symbol='{symbol}' AND indicator_type='{ind_type}' AND interval='{interval}' "
                    f"ORDER BY begins_at DESC LIMIT 20"
                ),
            }, indent=2)

        # Fallback for index/option historicals into ephemeral dataset cache
        return await cls._handle_ephemeral_tabular(pool, tool_name, args, raw_output)

    @classmethod
    async def _handle_scd2_fundamental(cls, pool, tool_name: str, args: Dict[str, Any], raw_output: str) -> str:
        parsed = _parse_json_safe(raw_output)
        if parsed is None:
            return raw_output

        symbol = str(args.get("symbol") or (args.get("symbols") or ["MULTI"])[0]).upper()
        period_key = str(args.get("period") or args.get("bounds") or "LATEST")
        new_hash = _canonical_hash(parsed)

        change_status = "UNCHANGED"
        recent_diff: Dict[str, Any] = {}

        async with pool.acquire() as conn:
            existing = await conn.fetchrow("""
                SELECT record_id, payload_hash, payload, valid_from
                FROM public.rh_financial_records
                WHERE tool_name = $1 AND symbol = $2 AND period_key = $3 AND is_current = true
            """, tool_name, symbol, period_key)

            if existing and existing["payload_hash"] == new_hash:
                await conn.execute(
                    "UPDATE public.rh_financial_records SET last_verified_at = now() WHERE record_id = $1",
                    existing["record_id"],
                )
            else:
                old_payload = (
                    json.loads(existing["payload"])
                    if (existing and isinstance(existing["payload"], str))
                    else (existing["payload"] if existing else None)
                )
                if old_payload is not None:
                    recent_diff = _compute_dict_diff(old_payload, parsed)
                    change_status = "UPDATED_WITH_DIFF"
                    await conn.execute("""
                        UPDATE public.rh_financial_records
                        SET valid_to = now(), is_current = false
                        WHERE record_id = $1
                    """, existing["record_id"])
                    if recent_diff:
                        await conn.execute("""
                            INSERT INTO public.rh_data_changes (tool_name, symbol, period_key, diff)
                            VALUES ($1, $2, $3, $4::jsonb)
                        """, tool_name, symbol, period_key, json.dumps(recent_diff, default=str))
                else:
                    change_status = "INITIAL_INSERT"

                await conn.execute("""
                    INSERT INTO public.rh_financial_records
                        (tool_name, symbol, period_key, payload_hash, payload)
                    VALUES ($1, $2, $3, $4, $5::jsonb)
                """, tool_name, symbol, period_key, new_hash, json.dumps(parsed, default=str))

            past_changes = await conn.fetch("""
                SELECT changed_at, period_key, diff
                FROM public.rh_data_changes
                WHERE tool_name = $1 AND symbol = $2
                ORDER BY changed_at DESC LIMIT 3
            """, tool_name, symbol)

        diff_keys = list(recent_diff.keys())[:10]
        return json.dumps({
            "status": "STORED_SCD2_POSTGRES",
            "tool": tool_name,
            "symbol": symbol,
            "period_key": period_key,
            "change_status": change_status,
            "changed_fields_count": len(recent_diff),
            "changed_fields_sample": {k: recent_diff[k] for k in diff_keys},
            "recent_change_events": [
                {"changed_at": r["changed_at"].isoformat(), "period_key": r["period_key"]}
                for r in past_changes
            ],
            "query_hint": (
                f"SELECT payload, valid_from FROM public.rh_financial_records "
                f"WHERE tool_name='{tool_name}' AND symbol='{symbol}' AND is_current=true"
            ),
        }, indent=2)

    @classmethod
    async def _handle_long_text(cls, pool, tool_name: str, args: Dict[str, Any], raw_output: str) -> str:
        # Small index/catalog responses (< 2500 chars) can pass straight through
        if len(raw_output) < 2500:
            return raw_output

        symbol = str(args.get("symbol") or "UNKNOWN").upper()
        filing_id = str(args.get("filing_id") or args.get("accession_number") or _canonical_hash(args)[:16])
        section = str(args.get("section") or tool_name)
        form_type = str(args.get("form_type") or args.get("form") or "")

        async with pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO public.rh_sec_filings
                    (filing_id, section, symbol, form_type, char_count, raw_text)
                VALUES ($1, $2, $3, $4, $5, $6)
                ON CONFLICT (filing_id, section) DO UPDATE SET
                    raw_text = EXCLUDED.raw_text,
                    char_count = EXCLUDED.char_count,
                    ingested_at = now()
            """, filing_id, section, symbol, form_type, len(raw_output), raw_output)

        # Persist cleaned markdown file and ingest into Qdrant knowledge_base
        qdrant_status = "PENDING_OR_SKIPPED"
        try:
            os.makedirs(WORKSPACE_TMP, exist_ok=True)
            safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"sec_{symbol}_{filing_id}_{section}.md")
            file_path = os.path.join(WORKSPACE_TMP, safe_name)
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(f"# {symbol} SEC Filing ({form_type}) - {filing_id} [{section}]\n\n{raw_output}")

            from knowledge_memory import kb_ingest_path
            await kb_ingest_path(
                target_path=file_path,
                domain="sec_filings",
                sub_domain=symbol,
            )
            qdrant_status = "INGESTED"
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE public.rh_sec_filings SET qdrant_ingested = true WHERE filing_id = $1 AND section = $2",
                    filing_id,
                    section,
                )
        except Exception as qe:
            qdrant_status = f"PG_FALLBACK_ONLY ({qe})"

        return json.dumps({
            "status": "STORED_IN_QDRANT_AND_PG",
            "qdrant_status": qdrant_status,
            "symbol": symbol,
            "filing_id": filing_id,
            "section": section,
            "char_count": len(raw_output),
            "retrieval": {
                "primary_qdrant": f"kb_search(query='<your question>', domain='sec_filings', sub_domain='{symbol}')",
                "fallback_postgres": (
                    f"SELECT SUBSTRING(raw_text FROM 1 FOR 4000) FROM public.rh_sec_filings "
                    f"WHERE filing_id='{filing_id}' AND section='{section}'"
                ),
            },
        }, indent=2)

    @classmethod
    async def _handle_ephemeral_tabular(cls, pool, tool_name: str, args: Dict[str, Any], raw_output: str) -> str:
        parsed = _parse_json_safe(raw_output)
        if parsed is None:
            return raw_output if len(raw_output) < 3500 else raw_output[:3500] + "\n...[truncated]"

        rows = (
            parsed
            if isinstance(parsed, list)
            else (parsed.get("results") or parsed.get("contracts") or parsed.get("orders") or parsed.get("items") or [parsed])
        )
        if len(raw_output) < 2500 and len(rows) <= 8:
            return raw_output

        symbol = str(args.get("symbol") or (args.get("symbols") or ["MULTI"])[0]).upper()
        cache_key = _canonical_hash({"tool": tool_name, "args": args})[:20]
        summary = {"sample_rows": rows[:3], "total_rows": len(rows)}

        async with pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO public.rh_ephemeral_datasets
                    (tool_name, cache_key, symbol, row_count, summary, records, updated_at)
                VALUES ($1, $2, $3, $4, $5::jsonb, $6::jsonb, now())
                ON CONFLICT (tool_name, cache_key) DO UPDATE SET
                    row_count = EXCLUDED.row_count,
                    summary = EXCLUDED.summary,
                    records = EXCLUDED.records,
                    updated_at = now()
            """, tool_name, cache_key, symbol, len(rows), json.dumps(summary, default=str), json.dumps(rows, default=str))

        return json.dumps({
            "status": "STORED_IN_EPHEMERAL_CACHE",
            "tool": tool_name,
            "cache_key": cache_key,
            "symbol": symbol,
            "total_rows": len(rows),
            "sample_rows": rows[:3],
            "query_hint": f"rh_query_slice(source='ephemeral', cache_key='{cache_key}', offset=0, limit=20)",
        }, indent=2)

    @classmethod
    async def cleanup_stale_data(cls, pool=None, ephemeral_ttl_hours: int = 24, tmp_file_ttl_hours: int = 24,) -> Dict[str, Any]:
        """
        Prune expired ephemeral cache rows and scratch SEC markdown files while
        preserving SCD-2 fundamentals, field-level change logs, and historical bars.
        """
        if pool is None:
            pool = await _get_pool()

        deleted_ephemeral = 0
        if pool:
            try:
                async with pool.acquire() as conn:
                    status = await conn.execute(
                        """
                        DELETE FROM public.rh_ephemeral_datasets
                        WHERE updated_at < now() - ($1::int * interval '1 hour')
                        """,
                        int(ephemeral_ttl_hours),
                    )
                    # asyncpg returns e.g. "DELETE 14"
                    parts = str(status).split()
                    if len(parts) == 2 and parts[1].isdigit():
                        deleted_ephemeral = int(parts[1])
            except Exception as e:
                print(f"[RobinhoodDataGateway] Ephemeral cleanup error: {e}")

        deleted_files = 0
        cutoff_ts = time.time() - (tmp_file_ttl_hours * 3600)
        if os.path.isdir(WORKSPACE_TMP):
            try:
                for fname in os.listdir(WORKSPACE_TMP):
                    if not (fname.startswith("sec_") and fname.endswith(".md")):
                        continue
                    fpath = os.path.join(WORKSPACE_TMP, fname)
                    try:
                        if os.path.isfile(fpath) and os.path.getmtime(fpath) < cutoff_ts:
                            os.remove(fpath)
                            deleted_files += 1
                    except OSError:
                        pass
            except Exception as e:
                print(f"[RobinhoodDataGateway] Workspace tmp cleanup error: {e}")

        return {
            "deleted_ephemeral_rows": deleted_ephemeral,
            "deleted_tmp_files": deleted_files,
        }

    @classmethod
    async def run_periodic_cleanup(cls, interval_seconds: int = 21600) -> None:
        """Background loop (default every 6 hours) to prune stale cache artifacts."""
        while True:
            try:
                await asyncio.sleep(interval_seconds)
                res = await cls.cleanup_stale_data()
                if res["deleted_ephemeral_rows"] or res["deleted_tmp_files"]:
                    print(f"[RobinhoodDataGateway] Cleanup completed: {res}")
            except asyncio.CancelledError:
                break
            except Exception as e:
                print(f"[RobinhoodDataGateway] Periodic cleanup loop warning: {e}")
