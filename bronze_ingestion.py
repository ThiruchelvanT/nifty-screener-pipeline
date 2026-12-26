import datetime
import io
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import pandas as pd
import psycopg2
import pytz
import requests
import yfinance as yf
from curl_cffi import requests as cffi_requests
from fyers_apiv3 import fyersModel
from sqlalchemy import create_engine, text
from sqlalchemy.dialects.postgresql import insert

# ==========================================
# 0. MODE & ENVIRONMENT SETUP
# ==========================================
is_intraday_mode = "--intraday" in sys.argv
target_timeframe = "15m" if is_intraday_mode else "1d"

print(
    "⚡ INTRADAY MODE ACTIVATED: 15m batch fetch."
    if is_intraday_mode
    else "🏗️ MACRO MODE ACTIVATED: 1D historical & split-heal fetch."
)

db_password = os.getenv("NEON_PASSWORD")
client_id = os.getenv("FYERS_CLIENT_ID")
NEON_HOST = os.getenv(
    "NEON_HOST",
    "ep-holy-star-amh8eg8r-pooler.c-5.us-east-1.aws.neon.tech",
)

if not db_password:
    raise ValueError("⚠️ CRITICAL: Missing NEON_PASSWORD in environment!")

db_url = f"postgresql+psycopg2://neondb_owner:{db_password}@{NEON_HOST}:5432/neondb?sslmode=require"
engine = create_engine(db_url, pool_pre_ping=True)

IST = pytz.timezone("Asia/Kolkata")
now_ist = datetime.datetime.now(IST)
today_ist = now_ist.date()

# ==========================================
# 1. INTELLIGENT ROUTER (FYERS VS YAHOO)
# ==========================================
USE_FYERS = False
access_token = None

try:
    with engine.connect() as conn:
        source_res = conn.execute(
            text("SELECT key_value FROM system_config WHERE key_name = 'ACTIVE_DATA_SOURCE'")
        ).fetchone()
        active_source = source_res[0] if source_res else "YAHOO"

        token_res = conn.execute(
            text("SELECT key_value, last_updated FROM system_config WHERE key_name = 'FYERS_ACCESS_TOKEN'")
        ).fetchone()

    if (
        active_source == "FYERS"
        and client_id
        and token_res
        and token_res[0] not in ("INITIAL_BLANK_TOKEN", "blank", None, "")
    ):
        last_updated = token_res[1]
        if last_updated is not None:
            if last_updated.tzinfo is None:
                last_updated = last_updated.replace(tzinfo=pytz.utc)
            if last_updated.astimezone(IST).date() == today_ist:
                access_token = token_res[0]
                USE_FYERS = True
                print("🟢 ROUTER: FYERS active with fresh token.")
            else:
                print("⚠️ ROUTER: FYERS token stale. Falling back to YAHOO.")
    else:
        print(f"🟡 ROUTER: Active source is {active_source}. Using YAHOO.")
except Exception as e:
    print(f"⚠️ DB Config Warning: {e}. Defaulting to YAHOO.")


# ==========================================
# 2. POSTGRES UPSERT (SELF-HEALING ON CONFLICT)
# ==========================================
def postgres_upsert_update(table, conn, keys, data_iter):
    """Upsert OHLCV rows so late candle revisions and split backfills overwrite cleanly."""
    data = [dict(zip(keys, row)) for row in data_iter]
    if not data:
        return
    insert_stmt = insert(table.table).values(data)
    upsert_stmt = insert_stmt.on_conflict_do_update(
        index_elements=["ticker", "timeframe", "datetime"],
        set_={
            "open": insert_stmt.excluded.open,
            "high": insert_stmt.excluded.high,
            "low": insert_stmt.excluded.low,
            "close": insert_stmt.excluded.close,
            "volume": insert_stmt.excluded.volume,
        },
    )
    conn.execute(upsert_stmt)


# ==========================================
# 3. DYNAMIC NIFTY 500 + ETF ASSET MAPPER
# ==========================================
print("🌐 Fetching live Nifty 500 list from NSE servers...")
NSE_URL = "https://archives.nseindia.com/content/indices/ind_nifty500list.csv"
ETF_LIST = ["SILVERBEES", "GOLDBEES", "NIFTYBEES", "BANKBEES", "ITBEES", "LIQUIDBEES"]

try:
    response = requests.get(NSE_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
    response.raise_for_status()
    nifty_df = pd.read_csv(io.StringIO(response.text))
    raw_tickers = list(dict.fromkeys(nifty_df["Symbol"].dropna().str.strip().tolist() + ETF_LIST))
    print(f"✅ Loaded {len(raw_tickers)} unique NSE assets.")
except Exception as e:
    print(f"⚠️ NSE Fetch failed ({e}). Falling back to core asset list.")
    raw_tickers = ["RELIANCE", "TCS", "HDFCBANK"] + ETF_LIST


# ==========================================
# 4. NORMALIZATION & PARTIAL-CANDLE GUARD
# ==========================================
def normalize_candle_timestamps(df: pd.DataFrame, timeframe: str, from_utc_epoch: bool = False) -> pd.DataFrame:
    """
    Standardizes both Fyers (UTC epoch seconds) and Yahoo (tz-aware) to naive IST.
    Daily (1d) bars are normalized to 00:00:00 IST so both sources match the exact same PK.
    """
    if df.empty:
        return df

    if from_utc_epoch:
        ts = pd.to_datetime(df["datetime"], unit="s", utc=True)
    else:
        ts = pd.to_datetime(df["datetime"])
        if ts.dt.tz is None:
            ts = ts.dt.tz_localize("Asia/Kolkata")

    ts_ist_naive = ts.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
    if timeframe == "1d":
        ts_ist_naive = ts_ist_naive.dt.normalize()

    df["datetime"] = ts_ist_naive
    return df


def drop_incomplete_intraday_candle(df: pd.DataFrame) -> pd.DataFrame:
    """Drops any currently-forming 15m candle during NSE live hours (09:15–15:30 IST)."""
    if df.empty:
        return df

    naive_now = now_ist.replace(tzinfo=None)
    market_open = naive_now.replace(hour=9, minute=15, second=0, microsecond=0)
    market_close = naive_now.replace(hour=15, minute=30, second=0, microsecond=0)

    if naive_now.weekday() < 5 and market_open <= naive_now < market_close:
        current_bar_start = naive_now.replace(
            minute=(naive_now.minute // 15) * 15, second=0, microsecond=0
        )
        before_count = len(df)
        df = df[df["datetime"] < current_bar_start]
        dropped = before_count - len(df)
        if dropped > 0:
            print(f"🛡️ Dropped {dropped} incomplete live 15m candles (>= {current_bar_start}).")
    return df


# ==========================================
# 5A. FYERS INGESTION PROTOCOL (RATE-LIMITED)
# ==========================================
def fetch_via_fyers(symbols: list[str], timeframe: str, lookback_days: int) -> pd.DataFrame:
    fyers = fyersModel.FyersModel(
        client_id=client_id, is_async=False, token=access_token, log_path=""
    )
    resolution = "15" if timeframe == "15m" else "D"
    end_str = today_ist.strftime("%Y-%m-%d")
    start_str = (today_ist - datetime.timedelta(days=lookback_days)).strftime("%Y-%m-%d")

    def _fetch_one(sym: str) -> pd.DataFrame | None:
        payload = {
            "symbol": f"NSE:{sym}-EQ",
            "resolution": resolution,
            "date_format": "1",
            "range_from": start_str,
            "range_to": end_str,
            "cont_flag": "1",
        }
        try:
            resp = fyers.history(data=payload)
            if resp.get("s") == "ok" and resp.get("candles"):
                sub = pd.DataFrame(
                    resp["candles"],
                    columns=["datetime", "open", "high", "low", "close", "volume"],
                )
                sub = normalize_candle_timestamps(sub, timeframe, from_utc_epoch=True)
                sub["ticker"] = f"{sym}.NS"
                sub["timeframe"] = timeframe
                return sub[["ticker", "timeframe", "datetime", "open", "high", "low", "close", "volume"]]
        except Exception as exc:
            print(f"⚠️ Fyers fetch failed for {sym}: {exc}")
        finally:
            time.sleep(0.12)  # Stay safely under Fyers 10 req/sec limit across workers
        return None

    frames: list[pd.DataFrame] = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(_fetch_one, s) for s in symbols]
        for fut in as_completed(futures):
            res = fut.result()
            if res is not None and not res.empty:
                frames.append(res)

    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


# ==========================================
# 5B. YAHOO BATCHED DOWNLOADER (10X FASTER)
# ==========================================
def fetch_via_yahoo(symbols: list[str], timeframe: str, period: str, chunk_size: int = 50) -> pd.DataFrame:
    ghost_session = cffi_requests.Session(impersonate="chrome")
    yahoo_tickers = [f"{sym}.NS" for sym in symbols]
    frames: list[pd.DataFrame] = []

    print(f"📥 Batched Yahoo download: {len(yahoo_tickers)} assets ({timeframe}, period={period})...")

    for idx in range(0, len(yahoo_tickers), chunk_size):
        chunk = yahoo_tickers[idx : idx + chunk_size]
        try:
            raw = yf.download(
                tickers=chunk,
                period=period,
                interval=timeframe,
                group_by="ticker",
                auto_adjust=True,
                threads=True,
                progress=False,
                session=ghost_session,
            )
        except TypeError:
            # Fallback if installed yfinance version rejects curl_cffi session in download()
            raw = yf.download(
                tickers=chunk,
                period=period,
                interval=timeframe,
                group_by="ticker",
                auto_adjust=True,
                threads=True,
                progress=False,
            )
        except Exception as exc:
            print(f"⚠️ Yahoo chunk {idx}-{idx + len(chunk)} failed: {exc}")
            continue

        if raw is None or raw.empty:
            continue

        if isinstance(raw.columns, pd.MultiIndex):
            lvl0 = set(raw.columns.get_level_values(0))
            for sym in chunk:
                if sym not in lvl0:
                    continue
                sub = raw[sym].dropna(subset=["Close"]).reset_index()
                if sub.empty:
                    continue
                date_col = "Datetime" if "Datetime" in sub.columns else "Date"
                sub = sub.rename(
                    columns={
                        date_col: "datetime",
                        "Open": "open",
                        "High": "high",
                        "Low": "low",
                        "Close": "close",
                        "Volume": "volume",
                    }
                )
                sub = normalize_candle_timestamps(sub, timeframe, from_utc_epoch=False)
                sub["ticker"] = sym
                sub["timeframe"] = timeframe
                frames.append(sub[["ticker", "timeframe", "datetime", "open", "high", "low", "close", "volume"]])
        else:
            sub = raw.dropna(subset=["Close"]).reset_index()
            if not sub.empty:
                date_col = "Datetime" if "Datetime" in sub.columns else "Date"
                sub = sub.rename(
                    columns={
                        date_col: "datetime",
                        "Open": "open",
                        "High": "high",
                        "Low": "low",
                        "Close": "close",
                        "Volume": "volume",
                    }
                )
                sub = normalize_candle_timestamps(sub, timeframe, from_utc_epoch=False)
                sub["ticker"] = chunk[0]
                sub["timeframe"] = timeframe
                frames.append(sub[["ticker", "timeframe", "datetime", "open", "high", "low", "close", "volume"]])

        time.sleep(0.5)  # Gentle pause between chunks of 50 (only ~10 sleeps total)

    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


# ==========================================
# 6. EXECUTE FETCH
# ==========================================
start_ts = time.time()
if USE_FYERS:
    lookback = 5 if is_intraday_mode else 60
    master_df = fetch_via_fyers(raw_tickers, target_timeframe, lookback_days=lookback)
else:
    period = "5d" if is_intraday_mode else "60d"
    master_df = fetch_via_yahoo(raw_tickers, target_timeframe, period=period)

if master_df.empty:
    print("⚠️ FATAL: No data was fetched across any tickers.")
    sys.exit(1)

# Clean numeric types & drop invalid rows
for col in ("open", "high", "low", "close", "volume"):
    master_df[col] = pd.to_numeric(master_df[col], errors="coerce")
master_df = master_df.dropna(subset=["datetime", "open", "high", "low", "close"])
master_df["volume"] = master_df["volume"].fillna(0.0)

if is_intraday_mode:
    master_df = drop_incomplete_intraday_candle(master_df)

master_df = master_df.drop_duplicates(subset=["ticker", "timeframe", "datetime"], keep="last")
print(f"📊 Cleaned {len(master_df)} candidate rows in {time.time() - start_ts:.1f}s.")


# ==========================================
# 7. SELF-HEALING DELTA & SPLIT DETECTION
# ==========================================
delta_df = master_df
split_backfill_df = pd.DataFrame()

try:
    memory_query = text("""
        SELECT DISTINCT ON (ticker)
            ticker, datetime AS db_max_date, close AS db_close
        FROM bronze_raw_ohlcv
        WHERE timeframe = :tf
        ORDER BY ticker, datetime DESC
    """)
    db_memory = pd.read_sql(memory_query, engine, params={"tf": target_timeframe})

    if not db_memory.empty:
        db_memory["db_max_date"] = pd.to_datetime(db_memory["db_max_date"])
        db_memory["db_close"] = pd.to_numeric(db_memory["db_close"], errors="coerce")

        # Corporate-action detector (1D only): if Yahoo retroactively adjusted history > 2%, backfill 3y
        if not is_intraday_mode and not USE_FYERS:
            overlap = master_df.merge(
                db_memory,
                left_on=["ticker", "datetime"],
                right_on=["ticker", "db_max_date"],
                how="inner",
            )
            overlap = overlap[overlap["db_close"] > 0]
            drift = (overlap["close"] - overlap["db_close"]).abs() / overlap["db_close"]
            split_tickers = overlap.loc[drift > 0.02, "ticker"].unique().tolist()
            if split_tickers:
                print(f"🧬 Corporate action detected on {len(split_tickers)} tickers: {split_tickers[:10]}")
                raw_split_syms = [t.replace(".NS", "") for t in split_tickers]
                split_backfill_df = fetch_via_yahoo(raw_split_syms, "1d", period="3y", chunk_size=25)
                if not split_backfill_df.empty:
                    split_backfill_df = split_backfill_df.dropna(subset=["datetime", "close"])
                    split_backfill_df["volume"] = split_backfill_df["volume"].fillna(0.0)

        # Keep new rows + last 2 candles of overlap so any revised bar heals via ON CONFLICT DO UPDATE
        recheck_buffer = datetime.timedelta(minutes=30) if is_intraday_mode else datetime.timedelta(days=2)
        merged = master_df.merge(db_memory[["ticker", "db_max_date"]], on="ticker", how="left")
        delta_df = merged[
            merged["db_max_date"].isnull()
            | (merged["datetime"] >= (merged["db_max_date"] - recheck_buffer))
        ].drop(columns=["db_max_date"])
except Exception as e:
    print(f"⚠️ Memory check bypassed ({e}); falling back to full upsert.")

if not split_backfill_df.empty:
    delta_df = pd.concat([delta_df, split_backfill_df], ignore_index=True)

delta_df = delta_df.drop_duplicates(subset=["ticker", "timeframe", "datetime"], keep="last")

# ==========================================
# 8. ATOMIC BATCH UPSERT TO NEONDB
# ==========================================
if not delta_df.empty:
    print(f"💾 Upserting {len(delta_df)} rows into bronze_raw_ohlcv...")
    with engine.begin() as conn:
        delta_df.to_sql(
            "bronze_raw_ohlcv",
            con=conn,
            if_exists="append",
            index=False,
            method=postgres_upsert_update,
            chunksize=2000,
        )
    print(f"✅ Bronze Ingestion Complete ({len(delta_df)} rows) in {time.time() - start_ts:.1f}s.")
else:
    print("✅ Bronze Vault already up to date. No rows written.")
