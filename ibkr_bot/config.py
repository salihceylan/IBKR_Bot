"""IBKR Bot configuration and validation module.

Reads environment variables safely, enforces Paper-by-default and Read-Only-by-default
guards, isolates runtime paths per (mode, account), and mirrors Alpaca strategy/risk
parameters for full parity.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional

from . import cash_parking

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional when running stdlib-only tools
    def load_dotenv(*_args, **_kwargs):
        return False


PROJECT_ROOT = Path(__file__).resolve().parent.parent

VALID_TIMEFRAMES = frozenset({"1Min", "5Min", "15Min", "1Hour", "1Day"})
STRATEGY_PORTFOLIO = "portfolio"
VALID_STRATEGIES = frozenset({"trend", "mean_reversion", "combined", "sma", STRATEGY_PORTFOLIO})

EXIT_MODE_SIGNAL = "signal"
EXIT_MODE_BRACKET = "bracket"
VALID_EXIT_MODES = frozenset({EXIT_MODE_SIGNAL, EXIT_MODE_BRACKET})

VALID_MARKET_DATA_TYPES = frozenset({1, 2, 3, 4})  # 1=Live, 2=Frozen, 3=Delayed, 4=Delayed-Frozen

MAX_TOTAL_EXPOSURE_PERCENT = 100.0
PORTFOLIO_TOP_K_MIN = 1
PORTFOLIO_TOP_K_MAX = 20
DEFAULT_PORTFOLIO_TOP_K = 10

DEFAULT_PORTFOLIO_MAX_PER_SECTOR = 3
DEFAULT_PORTFOLIO_ENTRY_TREND_SMA = 50
DEFAULT_PORTFOLIO_STOP_COOLDOWN_DAYS = 20
PORTFOLIO_MAX_PER_SECTOR_MAX = 20
PORTFOLIO_ENTRY_TREND_SMA_MAX = 250
PORTFOLIO_STOP_COOLDOWN_DAYS_MAX = 252

DEFAULT_PAPER_PORT = 4002
DEFAULT_LIVE_PORT = 4001
PROBE_CLIENT_ID = 71

# v3 universe: 3 ETFs (Sleeve A) + top 50 S&P 100 stocks (Sleeve B)
DEFAULT_SYMBOLS = (
    "SPY,QQQ,SMH,NVDA,AAPL,MSFT,GOOGL,AMZN,META,AVGO,TSLA,BRK.B,LLY,MU,WMT,JPM,AMD,V,XOM,JNJ,MA,ABBV,INTC,PLTR,CVX,"
    "COST,CSCO,KO,ORCL,PG,UNH,BAC,MRK,PANW,CAT,HD,PM,AMAT,DELL,LRCX,GE,MS,TXN,RTX,NFLX,GS,TMO,WFC,IBM,AMGN,LIN,GEV,ANET"
)

DEFAULT_CASH_PARKING_SYMBOL = cash_parking.DEFAULT_SYMBOL
DEFAULT_CASH_PARKING_MIN_PCT = cash_parking.DEFAULT_MIN_PCT
DEFAULT_CASH_PARKING_AFTER_ET = cash_parking.DEFAULT_AFTER_ET

_PAPER_ACCOUNT_RE = re.compile(r"DU[A-Z]?[0-9]+")
_LIVE_ACCOUNT_RE = re.compile(r"[A-Z][0-9]+")
_CHAT_ID_RE = re.compile(r"[1-9][0-9]*")
_FLAG_ON_VALUES = frozenset({"true", "on", "1", "yes"})


def portfolio_slots(symbols, top_k: int = DEFAULT_PORTFOLIO_TOP_K) -> int:
    """Total sleeve slots in portfolio mode: ETF count + min(top_k, stock count)."""
    from .strategy import build_portfolio

    return int(sum(sleeve.slots for sleeve in build_portfolio(symbols, top_k=top_k)))


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_top_k(value: object) -> bool:
    return _is_int(value) and PORTFOLIO_TOP_K_MIN <= value <= PORTFOLIO_TOP_K_MAX


def parse_paper(value: object) -> bool:
    """Fail-safe Paper parser: ONLY literal 'false' disables Paper mode."""
    return str(value).strip().lower() != "false"


def parse_read_only(value: object) -> bool:
    """Fail-safe Read-Only parser: ONLY literal 'false' enables order submission."""
    return str(value).strip().lower() != "false"


def parse_flag(value: object) -> bool:
    """Fail-closed opt-in parser: ONLY true/on/1/yes enables the feature."""
    return str(value).strip().lower() in _FLAG_ON_VALUES


def mask_account(account: str) -> str:
    """Return a non-sensitive masked form of an IBKR account identifier."""
    clean = (account or "").strip()
    if len(clean) <= 4:
        return "***" if clean else "UNSET"
    return f"{clean[:2]}***{clean[-3:]}"


def _parse_int(raw: str, default: int) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _parse_float(raw: str, default: float) -> float:
    try:
        val = float(str(raw).strip())
        return val if math.isfinite(val) else default
    except (TypeError, ValueError):
        return default


@dataclass
class Config:
    # IBKR connection & safety mode (Paper + Read-Only by default)
    paper: bool = True
    read_only: bool = True
    allow_live_orders: bool = False
    host: str = "127.0.0.1"
    port: int = DEFAULT_PAPER_PORT
    client_id: int = 10
    account: str = ""
    base_currency: str = "USD"
    market_data_type: int = 3  # 3=Delayed by default until live data subscription verified
    estimated_fee_usd: float = 1.0
    data_stale_seconds: int = 300

    # Strategy, timeframe & execution cadence
    timeframe: str = "1Day"
    check_interval: int = 60
    symbols: list[str] = field(default_factory=lambda: [s.strip().upper() for s in DEFAULT_SYMBOLS.split(",")])
    strategy_name: str = STRATEGY_PORTFOLIO
    exit_mode: str = EXIT_MODE_SIGNAL

    # Portfolio & risk parameters (mirrored from alpaca-py)
    cash_per_trade_percent: float = 7.6
    portfolio_top_k: int = DEFAULT_PORTFOLIO_TOP_K
    portfolio_max_per_sector: int = DEFAULT_PORTFOLIO_MAX_PER_SECTOR
    portfolio_entry_trend_sma: int = DEFAULT_PORTFOLIO_ENTRY_TREND_SMA
    portfolio_stop_cooldown_days: int = DEFAULT_PORTFOLIO_STOP_COOLDOWN_DAYS
    max_open_positions: int = 8
    stop_loss_percent: float = 2.0
    take_profit_percent: float = 5.0
    disaster_stop_percent: float = 15.0
    max_daily_loss_percent: float = 3.0
    risk_per_trade_percent: float = 1.5
    atr_period: int = 14

    # Cash parking & fractional controls
    cash_parking_symbol: str = DEFAULT_CASH_PARKING_SYMBOL
    cash_parking_min_pct: float = DEFAULT_CASH_PARKING_MIN_PCT
    cash_parking_after_et: str = DEFAULT_CASH_PARKING_AFTER_ET
    fractional_shares: bool = False

    # Telegram & notifications (secrets excluded from repr)
    telegram_bot_token: str = field(default="", repr=False)
    telegram_chat_id: str = ""
    disconnect_alert_seconds: int = 180
    watchdog_stale_seconds: int = 300

    # News feed & AI shield (optional; secrets excluded from repr)
    news_enabled: bool = True
    news_poll_seconds: int = 900
    news_ai_veto_enabled: bool = True
    news_ai_tighten_stop_enabled: bool = False
    gemini_api_key: str = field(default="", repr=False)
    gemini_model: str = "gemini-4-hydrogen"

    # Runtime storage root (isolated per mode + account)
    runtime_root: Path = field(default_factory=lambda: PROJECT_ROOT)

    @classmethod
    def from_env(
        cls,
        env: Optional[Mapping[str, str]] = None,
        *,
        load_dotenv_file: bool = True,
        runtime_root: Optional[Path] = None,
    ) -> "Config":
        if env is None:
            if load_dotenv_file:
                load_dotenv(PROJECT_ROOT / ".env")
            source = os.environ
        else:
            source = env

        def get(key: str, default: str = "") -> str:
            return str(source.get(key, default))

        paper = parse_paper(get("IBKR_PAPER", "true"))
        read_only = parse_read_only(get("IBKR_READ_ONLY", "true"))
        allow_live_orders = parse_flag(get("IBKR_ALLOW_LIVE_ORDERS", "false"))
        default_port = DEFAULT_PAPER_PORT if paper else DEFAULT_LIVE_PORT
        port = _parse_int(get("IBKR_PORT", str(default_port)), default_port)
        account = get("IBKR_ACCOUNT", "").strip()
        if not account and paper:
            account = get("IBKR_PAPER_ACCOUNT", "").strip()

        raw_symbols = get("TRADING_SYMBOLS", DEFAULT_SYMBOLS)
        symbols = [s.strip().upper() for s in raw_symbols.split(",") if s.strip()]

        return cls(
            paper=paper,
            read_only=read_only,
            allow_live_orders=allow_live_orders,
            host=get("IBKR_HOST", "127.0.0.1").strip() or "127.0.0.1",
            port=port,
            client_id=_parse_int(get("IBKR_CLIENT_ID", "10"), 10),
            account=account,
            base_currency=get("IBKR_BASE_CURRENCY", "USD").strip().upper() or "USD",
            market_data_type=_parse_int(get("IBKR_MARKET_DATA_TYPE", "3"), 3),
            estimated_fee_usd=_parse_float(get("IBKR_ESTIMATED_FEE_USD", "1.0"), 1.0),
            data_stale_seconds=_parse_int(get("IBKR_DATA_STALE_SECONDS", "300"), 300),
            timeframe=get("TIMEFRAME", "1Day").strip(),
            check_interval=_parse_int(get("CHECK_INTERVAL_SECONDS", "60"), 60),
            symbols=symbols,
            strategy_name=get("STRATEGY", STRATEGY_PORTFOLIO).strip().lower(),
            exit_mode=get("EXIT_MODE", EXIT_MODE_SIGNAL).strip().lower(),
            cash_per_trade_percent=_parse_float(get("CASH_PER_TRADE_PERCENT", "7.6"), 7.6),
            portfolio_top_k=_parse_int(get("PORTFOLIO_TOP_K", str(DEFAULT_PORTFOLIO_TOP_K)), DEFAULT_PORTFOLIO_TOP_K),
            portfolio_max_per_sector=_parse_int(
                get("PORTFOLIO_MAX_PER_SECTOR", str(DEFAULT_PORTFOLIO_MAX_PER_SECTOR)),
                DEFAULT_PORTFOLIO_MAX_PER_SECTOR,
            ),
            portfolio_entry_trend_sma=_parse_int(
                get("PORTFOLIO_ENTRY_TREND_SMA", str(DEFAULT_PORTFOLIO_ENTRY_TREND_SMA)),
                DEFAULT_PORTFOLIO_ENTRY_TREND_SMA,
            ),
            portfolio_stop_cooldown_days=_parse_int(
                get("PORTFOLIO_STOP_COOLDOWN_DAYS", str(DEFAULT_PORTFOLIO_STOP_COOLDOWN_DAYS)),
                DEFAULT_PORTFOLIO_STOP_COOLDOWN_DAYS,
            ),
            max_open_positions=_parse_int(get("MAX_OPEN_POSITIONS", "8"), 8),
            stop_loss_percent=_parse_float(get("STOP_LOSS_PERCENT", "2.0"), 2.0),
            take_profit_percent=_parse_float(get("TAKE_PROFIT_PERCENT", "5.0"), 5.0),
            disaster_stop_percent=_parse_float(get("DISASTER_STOP_PERCENT", "15.0"), 15.0),
            max_daily_loss_percent=_parse_float(get("MAX_DAILY_LOSS_PERCENT", "3.0"), 3.0),
            risk_per_trade_percent=_parse_float(get("RISK_PER_TRADE_PERCENT", "1.5"), 1.5),
            atr_period=_parse_int(get("ATR_PERIOD", "14"), 14),
            cash_parking_symbol=get("CASH_PARKING_SYMBOL", DEFAULT_CASH_PARKING_SYMBOL).strip().upper(),
            cash_parking_min_pct=_parse_float(
                get("CASH_PARKING_MIN_PCT", str(DEFAULT_CASH_PARKING_MIN_PCT)),
                DEFAULT_CASH_PARKING_MIN_PCT,
            ),
            cash_parking_after_et=get("CASH_PARKING_AFTER_ET", DEFAULT_CASH_PARKING_AFTER_ET).strip(),
            fractional_shares=parse_flag(get("FRACTIONAL_SHARES", "false")),
            telegram_bot_token=get("IBKR_TELEGRAM_TOKEN", "").strip(),
            telegram_chat_id=get("IBKR_TELEGRAM_CHAT_ID", "").strip(),
            disconnect_alert_seconds=_parse_int(get("IBKR_DISCONNECT_ALERT_SECONDS", "180"), 180),
            watchdog_stale_seconds=_parse_int(get("IBKR_WATCHDOG_STALE_SECONDS", "300"), 300),
            news_enabled=(get("IBKR_NEWS_ENABLED", "true").strip().lower() != "false"),
            news_poll_seconds=_parse_int(get("IBKR_NEWS_POLL_SECONDS", "900"), 900),
            news_ai_veto_enabled=(get("IBKR_NEWS_AI_VETO", "true").strip().lower() != "false"),
            news_ai_tighten_stop_enabled=parse_flag(get("IBKR_NEWS_AI_TIGHTEN_STOP", "false")),
            gemini_api_key=get("GEMINI_API_KEY", "").strip(),
            gemini_model=get("GEMINI_MODEL", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen",
            runtime_root=runtime_root if runtime_root is not None else PROJECT_ROOT,
        )

    @property
    def mode_label(self) -> str:
        return "paper" if self.paper else "live"

    @property
    def instance_slug(self) -> str:
        acct = self.account or "unset"
        safe_acct = re.sub(r"[^A-Za-z0-9_-]", "_", acct)
        return f"ibkr_{self.mode_label}_{safe_acct}"

    @property
    def data_dir(self) -> Path:
        return Path(self.runtime_root) / "data" / self.instance_slug

    @property
    def log_dir(self) -> Path:
        return Path(self.runtime_root) / "logs" / self.instance_slug

    @property
    def ledger_path(self) -> Path:
        return self.data_dir / "order_ledger.sqlite3"

    @property
    def lock_path(self) -> Path:
        return self.data_dir / "writer.lock"

    @property
    def state_path(self) -> Path:
        return self.data_dir / "bot_state.json"

    @property
    def snapshot_path(self) -> Path:
        return self.data_dir / "snapshot.json"

    @property
    def command_queue_path(self) -> Path:
        return self.data_dir / "commands.jsonl"

    @property
    def equity_history_path(self) -> Path:
        return self.data_dir / "equity_history.jsonl"

    @property
    def order_ref_prefix(self) -> str:
        return f"IBKRBOT:{self.mode_label.upper()}:"

    def orders_allowed(self) -> bool:
        """True only if read_only is explicitly False (and in live mode allow_live_orders is True)."""
        if self.read_only:
            return False
        if not self.paper and not self.allow_live_orders:
            return False
        return True

    def validate(self) -> list[str]:
        errors: list[str] = []

        # IBKR connection & mode/account safety invariants
        if self.host not in ("127.0.0.1", "localhost"):
            errors.append(f"host must be loopback (127.0.0.1 or localhost); got {self.host!r}")
        if not (_is_int(self.port) and 1 <= self.port <= 65535):
            errors.append(f"port must be 1..65535; got {self.port!r}")
        elif self.paper and self.port == DEFAULT_LIVE_PORT:
            errors.append(f"paper mode cannot use Live Gateway port {DEFAULT_LIVE_PORT}")
        elif not self.paper and self.port == DEFAULT_PAPER_PORT:
            errors.append(f"live mode cannot use Paper Gateway port {DEFAULT_PAPER_PORT}")

        if not (_is_int(self.client_id) and 0 <= self.client_id <= 999999):
            errors.append(f"client_id must be a non-negative integer; got {self.client_id!r}")
        elif self.client_id == PROBE_CLIENT_ID:
            errors.append(f"client_id {PROBE_CLIENT_ID} is reserved for check-paper probe")

        if not self.account:
            errors.append("account is required (IBKR_ACCOUNT or IBKR_PAPER_ACCOUNT)")
        elif self.paper and not _PAPER_ACCOUNT_RE.fullmatch(self.account):
            errors.append("paper mode requires a DU paper account identifier (DU[0-9]+)")
        elif not self.paper:
            if _PAPER_ACCOUNT_RE.fullmatch(self.account):
                errors.append("live mode cannot target a DU paper account")
            elif not _LIVE_ACCOUNT_RE.fullmatch(self.account):
                errors.append("live mode requires a valid IBKR live account identifier (e.g. U1234567)")

        if not self.paper and not self.read_only and not self.allow_live_orders:
            errors.append("live order submission requires IBKR_ALLOW_LIVE_ORDERS=true in addition to IBKR_READ_ONLY=false")

        if self.market_data_type not in VALID_MARKET_DATA_TYPES:
            errors.append(f"market_data_type must be in {sorted(VALID_MARKET_DATA_TYPES)}; got {self.market_data_type!r}")
        if not (isinstance(self.estimated_fee_usd, (int, float)) and not isinstance(self.estimated_fee_usd, bool) and math.isfinite(self.estimated_fee_usd) and self.estimated_fee_usd >= 0):
            errors.append(f"estimated_fee_usd must be finite and >= 0; got {self.estimated_fee_usd!r}")
        if not (_is_int(self.data_stale_seconds) and self.data_stale_seconds >= 30):
            errors.append(f"data_stale_seconds must be >= 30; got {self.data_stale_seconds!r}")

        # Strategy & risk invariants (identical to alpaca-py)
        if not (0 < self.cash_per_trade_percent <= 25):
            errors.append(f"cash_per_trade_percent must be in (0, 25]; got {self.cash_per_trade_percent}")
        if not (_is_int(self.max_open_positions) and self.max_open_positions >= 1):
            errors.append(f"max_open_positions must be >= 1; got {self.max_open_positions}")

        portfolio = self.strategy_name == STRATEGY_PORTFOLIO
        if (
            not portfolio
            and 0 < self.cash_per_trade_percent <= 25
            and _is_int(self.max_open_positions)
            and self.max_open_positions >= 1
            and self.cash_per_trade_percent * self.max_open_positions > MAX_TOTAL_EXPOSURE_PERCENT + 1e-9
        ):
            errors.append(
                f"total exposure cash_per_trade_percent * max_open_positions exceeds {MAX_TOTAL_EXPOSURE_PERCENT:g}%"
            )

        if not (0 < self.stop_loss_percent < 100):
            errors.append(f"stop_loss_percent must be in (0, 100); got {self.stop_loss_percent}")
        if not (self.stop_loss_percent < self.take_profit_percent):
            errors.append("stop_loss_percent must be strictly less than take_profit_percent")
        if not (isinstance(self.exit_mode, str) and self.exit_mode in VALID_EXIT_MODES):
            errors.append(f"exit_mode invalid: {self.exit_mode!r}")
        elif self.exit_mode == EXIT_MODE_SIGNAL and not (0 < self.disaster_stop_percent < 100):
            errors.append(f"disaster_stop_percent must be in (0, 100); got {self.disaster_stop_percent}")

        if portfolio and self.exit_mode == EXIT_MODE_BRACKET:
            errors.append("strategy_name 'portfolio' requires exit_mode 'signal'")

        if not _valid_top_k(self.portfolio_top_k):
            errors.append(f"portfolio_top_k must be {PORTFOLIO_TOP_K_MIN}..{PORTFOLIO_TOP_K_MAX}")
        elif portfolio and 0 < self.cash_per_trade_percent <= 25 and self.symbols:
            slots = portfolio_slots(self.symbols, self.portfolio_top_k)
            if self.cash_per_trade_percent * slots > MAX_TOTAL_EXPOSURE_PERCENT + 1e-9:
                errors.append(
                    f"portfolio exposure cash_per_trade_percent * slots ({slots}) exceeds {MAX_TOTAL_EXPOSURE_PERCENT:g}%"
                )

        if not (0 < self.max_daily_loss_percent <= 20):
            errors.append(f"max_daily_loss_percent must be in (0, 20]; got {self.max_daily_loss_percent}")
        if not (0 < self.risk_per_trade_percent <= 5):
            errors.append(f"risk_per_trade_percent must be in (0, 5]; got {self.risk_per_trade_percent}")
        if not (_is_int(self.atr_period) and self.atr_period >= 1):
            errors.append(f"atr_period must be >= 1; got {self.atr_period}")
        if self.timeframe not in VALID_TIMEFRAMES:
            errors.append(f"timeframe invalid: {self.timeframe!r}")
        if self.strategy_name not in VALID_STRATEGIES:
            errors.append(f"strategy_name invalid: {self.strategy_name!r}")
        if not self.symbols:
            errors.append("symbols cannot be empty")
        if not (_is_int(self.check_interval) and self.check_interval >= 5):
            errors.append(f"check_interval must be >= 5; got {self.check_interval}")

        if self.telegram_chat_id and not _CHAT_ID_RE.fullmatch(self.telegram_chat_id):
            errors.append("telegram_chat_id must be a positive private chat ID")
        if not (_is_int(self.disconnect_alert_seconds) and self.disconnect_alert_seconds >= 30):
            errors.append(f"disconnect_alert_seconds must be >= 30; got {self.disconnect_alert_seconds!r}")
        if not (_is_int(self.watchdog_stale_seconds) and self.watchdog_stale_seconds >= 60):
            errors.append(f"watchdog_stale_seconds must be >= 60; got {self.watchdog_stale_seconds!r}")
        if not (_is_int(self.news_poll_seconds) and self.news_poll_seconds >= 60):
            errors.append(f"news_poll_seconds must be >= 60; got {self.news_poll_seconds!r}")

        if self.cash_parking_symbol:
            if not cash_parking.valid_symbol(self.cash_parking_symbol):
                errors.append(f"cash_parking_symbol invalid: {self.cash_parking_symbol!r}")
            elif cash_parking.canonical_symbol(self.cash_parking_symbol) in {
                cash_parking.canonical_symbol(sym) for sym in self.symbols or []
            }:
                errors.append("cash_parking_symbol cannot appear in TRADING_SYMBOLS")

        if not cash_parking.valid_min_pct(self.cash_parking_min_pct):
            errors.append("cash_parking_min_pct out of range [0, 20]")
        if cash_parking.parse_after_et(self.cash_parking_after_et) is None:
            errors.append("cash_parking_after_et must be 'HH:MM'")

        if not isinstance(self.fractional_shares, bool):
            errors.append("fractional_shares must be boolean")
        elif self.fractional_shares and self.exit_mode != EXIT_MODE_SIGNAL:
            errors.append("fractional_shares requires exit_mode 'signal'")

        if not (_is_int(self.portfolio_max_per_sector) and 0 <= self.portfolio_max_per_sector <= PORTFOLIO_MAX_PER_SECTOR_MAX):
            errors.append("portfolio_max_per_sector out of range")
        if not (
            _is_int(self.portfolio_entry_trend_sma)
            and (self.portfolio_entry_trend_sma == 0 or 2 <= self.portfolio_entry_trend_sma <= PORTFOLIO_ENTRY_TREND_SMA_MAX)
        ):
            errors.append("portfolio_entry_trend_sma must be 0 or 2..250")
        if not (_is_int(self.portfolio_stop_cooldown_days) and 0 <= self.portfolio_stop_cooldown_days <= PORTFOLIO_STOP_COOLDOWN_DAYS_MAX):
            errors.append("portfolio_stop_cooldown_days out of range")

        return errors

    def is_valid(self) -> bool:
        return len(self.validate()) == 0
