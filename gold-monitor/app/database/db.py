"""Database module for Gold SMC Monitor."""
import os
import json
import sqlite3
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional
from app.config import DB_PATH, INITIAL_CAPITAL, BASE_DIR

def connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn

def init_db():
    with connect() as conn:
        # Candle store
        conn.execute("""
            CREATE TABLE IF NOT EXISTS gold_candles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                interval TEXT NOT NULL,
                candle_time TEXT NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume REAL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(symbol, interval, candle_time)
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_candles_lookup ON gold_candles(symbol, interval, candle_time)")

        # Paper Account
        conn.execute("""
            CREATE TABLE IF NOT EXISTS gold_paper_account (
                id INTEGER PRIMARY KEY CHECK(id=1),
                initial_capital REAL NOT NULL,
                cash_balance REAL NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            INSERT OR IGNORE INTO gold_paper_account (id, initial_capital, cash_balance, created_at)
            VALUES (1, ?, ?, datetime('now'))
        """, (INITIAL_CAPITAL, INITIAL_CAPITAL))

        # Paper Trades with comprehensive setup reason
        conn.execute("""
            CREATE TABLE IF NOT EXISTS gold_paper_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                status TEXT NOT NULL,
                entry_time TEXT NOT NULL,
                entry_price REAL NOT NULL,
                units REAL NOT NULL,
                stop_loss REAL NOT NULL,
                take_profit REAL NOT NULL,
                risk_usd REAL NOT NULL,
                exit_time TEXT,
                exit_price REAL,
                exit_reason TEXT,
                pnl_usd REAL,
                r_multiple REAL,
                setup_details TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_paper_trades_status ON gold_paper_trades(status, symbol)")

        # Pending Limit Orders queue for live SMC entries
        conn.execute("""
            CREATE TABLE IF NOT EXISTS gold_pending_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                status TEXT NOT NULL,
                created_time TEXT NOT NULL,
                entry_ce REAL NOT NULL,
                fvg_boundary REAL NOT NULL,
                stop_loss REAL NOT NULL,
                take_profit REAL NOT NULL,
                units REAL NOT NULL,
                risk_usd REAL NOT NULL,
                bars_remaining INTEGER NOT NULL,
                setup_details TEXT NOT NULL,
                fill_time TEXT,
                fill_price REAL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pending_orders_status ON gold_pending_orders(status, symbol)")
        conn.execute("CREATE TABLE IF NOT EXISTS gold_engine_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")

        # Safe schema migration for trailing ratchet
        try:
            conn.execute("ALTER TABLE gold_paper_trades ADD COLUMN initial_stop_loss REAL")
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE gold_paper_trades ADD COLUMN highest_r_reached REAL DEFAULT 0.0")
        except Exception:
            pass

        # Collector activity log
        conn.execute("""
            CREATE TABLE IF NOT EXISTS gold_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at TEXT DEFAULT CURRENT_TIMESTAMP,
                symbol TEXT NOT NULL,
                interval TEXT NOT NULL,
                rows_received INTEGER NOT NULL,
                status TEXT NOT NULL,
                message TEXT
            )
        """)

        # Backtest results cache
        conn.execute("""
            CREATE TABLE IF NOT EXISTS gold_backtest_cache (
                id INTEGER PRIMARY KEY CHECK(id=1),
                generated_at TEXT NOT NULL,
                metrics_json TEXT NOT NULL,
                trades_json TEXT NOT NULL
            )
        """)
        # Clean up any legacy un-bucketed tick rows with non-zero seconds
        conn.execute("DELETE FROM gold_candles WHERE candle_time NOT LIKE '%:00Z'")

def save_candles(symbol: str, interval: str, candles: List[Dict[str, Any]]) -> int:
    init_db()
    rows = []
    for c in candles:
        rows.append((
            symbol,
            interval,
            c["datetime"],
            float(c["open"]),
            float(c["high"]),
            float(c["low"]),
            float(c["close"]),
            float(c.get("volume", 0.0) or 0.0)
        ))
    if not rows:
        return 0
    with connect() as conn:
        conn.executemany("""
            INSERT INTO gold_candles(symbol, interval, candle_time, open, high, low, close, volume)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, interval, candle_time) DO UPDATE SET
                open=excluded.open,
                high=excluded.high,
                low=excluded.low,
                close=excluded.close,
                volume=excluded.volume
        """, rows)
    return len(rows)

def read_candles(symbol: str, interval: str, limit: int = 500) -> List[Dict[str, Any]]:
    init_db()
    with connect() as conn:
        rows = conn.execute("""
            SELECT symbol, interval, candle_time AS datetime, open, high, low, close, volume
            FROM gold_candles
            WHERE symbol=? AND interval=?
            ORDER BY candle_time DESC
            LIMIT ?
        """, (symbol, interval, limit)).fetchall()
    return [dict(r) for r in reversed(rows)]

def get_engine_state(key: str) -> Optional[str]:
    init_db()
    with connect() as conn:
        row = conn.execute("SELECT value FROM gold_engine_state WHERE key=?", (key,)).fetchone()
    return row[0] if row else None

def set_engine_state(key: str, value: str) -> None:
    init_db()
    with connect() as conn:
        conn.execute("""
            INSERT INTO gold_engine_state (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """, (key, value))

def log_run(symbol: str, interval: str, count: int, status: str, message: str = ""):
    with connect() as conn:
        conn.execute("""
            INSERT INTO gold_runs (symbol, interval, rows_received, status, message)
            VALUES (?, ?, ?, ?, ?)
        """, (symbol, interval, count, status, str(message)[:400]))

def get_latest_runs(status: Optional[str] = None, interval: Optional[str] = None, search: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
    init_db()
    query = "SELECT * FROM gold_runs WHERE 1=1"
    args = []
    if status and status.upper() != "ALL":
        query += " AND status = ?"
        args.append(status.upper())
    if interval and interval.upper() != "ALL":
        query += " AND interval = ?"
        args.append(interval)
    if search:
        query += " AND (message LIKE ? OR symbol LIKE ?)"
        args.extend([f"%{search}%", f"%{search}%"])
    query += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with connect() as conn:
        rows = conn.execute(query, args).fetchall()
    return [dict(r) for r in rows]

def get_account() -> Dict[str, Any]:
    init_db()
    with connect() as conn:
        row = conn.execute("SELECT * FROM gold_paper_account WHERE id=1").fetchone()
        return dict(row) if row else {"initial_capital": INITIAL_CAPITAL, "cash_balance": INITIAL_CAPITAL}

def update_account_balance(pnl: float):
    with connect() as conn:
        conn.execute("UPDATE gold_paper_account SET cash_balance = cash_balance + ? WHERE id=1", (pnl,))

def get_paper_trades(status: Optional[str] = None, side: Optional[str] = None, outcome: Optional[str] = None, date_from: Optional[str] = None, date_to: Optional[str] = None, search: Optional[str] = None, limit: int = 200) -> List[Dict[str, Any]]:
    init_db()
    query = "SELECT * FROM gold_paper_trades WHERE 1=1"
    args = []
    if status and status.upper() != "ALL":
        query += " AND status = ?"
        args.append(status.upper())
    if side and side.upper() != "ALL":
        query += " AND side = ?"
        args.append(side.upper())
    if outcome and outcome.upper() != "ALL":
        if outcome.upper() == "WIN":
            query += " AND pnl_usd > 0"
        elif outcome.upper() == "LOSS":
            query += " AND pnl_usd <= 0"
    if date_from:
        query += " AND entry_time >= ?"
        args.append(date_from)
    if date_to:
        query += " AND entry_time <= ?"
        args.append(date_to + " 23:59:59")
    if search:
        query += " AND (setup_details LIKE ? OR exit_reason LIKE ? OR symbol LIKE ?)"
        args.extend([f"%{search}%", f"%{search}%", f"%{search}%"])
    query += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with connect() as conn:
        rows = conn.execute(query, args).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if d.get("setup_details"):
            try:
                d["setup_details"] = json.loads(d["setup_details"])
            except Exception:
                pass
        out.append(d)
    return out

def _ensure_equity_curve_column(conn) -> None:
    cols = [r[1] for r in conn.execute("PRAGMA table_info(gold_backtest_cache_v2)").fetchall()]
    if "equity_curve_json" not in cols:
        conn.execute("ALTER TABLE gold_backtest_cache_v2 ADD COLUMN equity_curve_json TEXT")

def save_backtest_cache(metrics: Dict[str, Any], trades: List[Dict[str, Any]], version_key: str = "v2_upgraded",
                        equity_curve: Optional[List[Dict[str, Any]]] = None):
    init_db()
    with connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS gold_backtest_cache_v2 (
                version_key TEXT PRIMARY KEY,
                generated_at TEXT NOT NULL,
                metrics_json TEXT NOT NULL,
                trades_json TEXT NOT NULL
            )
        """)
        _ensure_equity_curve_column(conn)
        conn.execute("""
            INSERT INTO gold_backtest_cache_v2 (version_key, generated_at, metrics_json, trades_json, equity_curve_json)
            VALUES (?, datetime('now'), ?, ?, ?)
            ON CONFLICT(version_key) DO UPDATE SET
                generated_at=excluded.generated_at,
                metrics_json=excluded.metrics_json,
                trades_json=excluded.trades_json,
                equity_curve_json=excluded.equity_curve_json
        """, (version_key, json.dumps(metrics, default=str), json.dumps(trades, default=str),
              json.dumps(equity_curve or [], default=str)))

def get_backtest_cache(version_key: str = "v2_upgraded") -> Optional[Dict[str, Any]]:
    init_db()
    with connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS gold_backtest_cache_v2 (
                version_key TEXT PRIMARY KEY,
                generated_at TEXT NOT NULL,
                metrics_json TEXT NOT NULL,
                trades_json TEXT NOT NULL
            )
        """)
        # If looking for v1_baseline and not in v2 table, check old table
        row = conn.execute("SELECT * FROM gold_backtest_cache_v2 WHERE version_key=?", (version_key,)).fetchone()
        if not row and version_key == "v1_baseline":
            old_row = conn.execute("SELECT * FROM gold_backtest_cache WHERE id=1").fetchone()
            if old_row:
                # Migrate to v2 table
                conn.execute("""
                    INSERT OR REPLACE INTO gold_backtest_cache_v2 (version_key, generated_at, metrics_json, trades_json)
                    VALUES ('v1_baseline', ?, ?, ?)
                """, (old_row["generated_at"], old_row["metrics_json"], old_row["trades_json"]))
                row = conn.execute("SELECT * FROM gold_backtest_cache_v2 WHERE version_key='v1_baseline'").fetchone()

        if not row:
            # Check if precomputed JSON exists in data directory
            cache_file = str(BASE_DIR / "data" / "default_backtest_cache.json")
            if os.path.exists(cache_file):
                try:
                    with open(cache_file, "r") as f:
                        file_cache = json.load(f)
                    target_key = "v1_baseline" if version_key in ("v1", "v1_baseline") else "v2_upgraded"
                    if target_key in file_cache:
                        item = file_cache[target_key]
                        save_backtest_cache(item["metrics"], item["trades"], version_key=target_key,
                                            equity_curve=item.get("equity_curve"))
                        return {
                            "version_key": target_key,
                            "generated_at": item.get("generated_at", datetime.now(timezone.utc).isoformat()),
                            "metrics": item["metrics"],
                            "trades": item["trades"],
                            "equity_curve": item.get("equity_curve", [])
                        }
                except Exception:
                    pass

            # Fallback for old callers
            if version_key == "v1":
                return get_backtest_cache("v1_baseline")
            elif version_key == "v2":
                return get_backtest_cache("v2_upgraded")
            return None

        keys = row.keys()
        curve_json = row["equity_curve_json"] if "equity_curve_json" in keys else None
        return {
            "version_key": row["version_key"],
            "generated_at": row["generated_at"],
            "metrics": json.loads(row["metrics_json"]),
            "trades": json.loads(row["trades_json"]),
            "equity_curve": json.loads(curve_json) if curve_json else []
        }

def create_pending_order(
    symbol: str, side: str, created_time: str, entry_ce: float,
    fvg_boundary: float, stop_loss: float, take_profit: float,
    units: float, risk_usd: float, bars_remaining: int,
    setup_details: Dict[str, Any]
) -> int:
    init_db()
    with connect() as conn:
        cur = conn.execute("""
            INSERT INTO gold_pending_orders (
                symbol, side, status, created_time, entry_ce, fvg_boundary,
                stop_loss, take_profit, units, risk_usd, bars_remaining,
                setup_details, created_at
            )
            VALUES (?, ?, 'PENDING', ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
        """, (
            symbol, side, created_time, entry_ce, fvg_boundary,
            stop_loss, take_profit, units, risk_usd, bars_remaining,
            json.dumps(setup_details, default=str)
        ))
        return cur.lastrowid

def get_pending_orders(status: Optional[str] = "PENDING", limit: int = 50) -> List[Dict[str, Any]]:
    init_db()
    query = "SELECT * FROM gold_pending_orders WHERE 1=1"
    args = []
    if status and status.upper() != "ALL":
        query += " AND status = ?"
        args.append(status.upper())
    query += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with connect() as conn:
        rows = conn.execute(query, args).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if d.get("setup_details"):
            try:
                d["setup_details"] = json.loads(d["setup_details"])
            except Exception:
                pass
        out.append(d)
    return out

def update_pending_order(
    order_id: int, status: str,
    fill_time: Optional[str] = None,
    fill_price: Optional[float] = None,
    bars_remaining: Optional[int] = None
):
    init_db()
    with connect() as conn:
        if bars_remaining is not None and fill_price is None:
            conn.execute("""
                UPDATE gold_pending_orders
                SET status=?, bars_remaining=?
                WHERE id=?
            """, (status, bars_remaining, order_id))
        else:
            conn.execute("""
                UPDATE gold_pending_orders
                SET status=?, fill_time=?, fill_price=?, bars_remaining=COALESCE(?, bars_remaining)
                WHERE id=?
            """, (status, fill_time, fill_price, bars_remaining, order_id))

def get_daily_desk_stats(target_date_utc: Optional[str] = None) -> Dict[str, Any]:
    """Calculates desk risk metrics for a given day (default: today UTC) to enforce desk circuit breakers."""
    init_db()
    if not target_date_utc:
        target_date_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    with connect() as conn:
        rows = conn.execute("""
            SELECT id, pnl_usd, r_multiple, exit_time
            FROM gold_paper_trades
            WHERE status='CLOSED' AND exit_time LIKE ?
            ORDER BY exit_time ASC
        """, (f"{target_date_utc}%",)).fetchall()

    closed_trades = [dict(r) for r in rows]
    total_closed = len(closed_trades)
    realized_pnl = sum((t["pnl_usd"] or 0.0) for t in closed_trades)
    losses = [t for t in closed_trades if (t["pnl_usd"] or 0.0) <= 0.0]
    wins = [t for t in closed_trades if (t["pnl_usd"] or 0.0) > 0.0]

    from app.config import INITIAL_CAPITAL, MAX_DAILY_LOSS_PCT, MAX_DAILY_LOSSES
    max_loss_usd = INITIAL_CAPITAL * MAX_DAILY_LOSS_PCT

    circuit_breaker_active = False
    breaker_reason = "NORMAL_DESK_OPERATIONS"

    if len(losses) >= MAX_DAILY_LOSSES:
        circuit_breaker_active = True
        breaker_reason = f"MAX_DAILY_LOSSES_REACHED ({len(losses)}/{MAX_DAILY_LOSSES} losses today)"
    elif realized_pnl <= -max_loss_usd:
        circuit_breaker_active = True
        breaker_reason = f"MAX_DAILY_DRAWDOWN_EXCEEDED (${abs(realized_pnl):.2f} / ${max_loss_usd:.2f})"

    return {
        "date": target_date_utc,
        "total_trades": total_closed,
        "wins": len(wins),
        "losses": len(losses),
        "realized_pnl_usd": round(realized_pnl, 2),
        "circuit_breaker_active": circuit_breaker_active,
        "breaker_reason": breaker_reason,
        "max_daily_losses_limit": MAX_DAILY_LOSSES,
        "max_daily_loss_usd": max_loss_usd
    }
