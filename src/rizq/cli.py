from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import cast

import pandas as pd
from alpaca.trading.client import TradingClient
from alpaca.trading.models import TradeAccount

from rizq.backtest.engine import run_backtest, run_panel_backtest
from rizq.backtest.entry_day import MinuteBarResolver
from rizq.backtest.protocol import SignalFunction, Strategy
from rizq.backtest.schemas import BacktestConfig, BacktestResult
from rizq.backtest.signals.donchian_breakout import donchian_breakout, donchian_breakout_broad
from rizq.backtest.signals.sma_cross import sma_cross
from rizq.config import Settings, get_settings
from rizq.data.ingest import ingest_daily_bars
from rizq.data.minute_bars import fetch_alpaca_minutes
from rizq.data.query import get_bars, get_sessions
from rizq.data.universe_import import (
    DEFAULT_SOURCE,
    import_trade_researcher,
    load_universe,
    universe_aliases,
)
from rizq.funnel.universe import HOLDOUT_START, UniverseRules, summarize, universe_mask
from rizq.logging_setup import setup_logging

SIGNAL_REGISTRY: dict[str, SignalFunction | Strategy] = {
    sma_cross.name: sma_cross,
    donchian_breakout.name: donchian_breakout,
    donchian_breakout_broad.name: donchian_breakout_broad,
}

GOLDEN_FIXTURE_DIR = Path("tests/golden")


def cmd_health() -> int:
    settings = get_settings()
    setup_logging(settings.log_level)

    client = TradingClient(
        api_key=settings.alpaca_paper_api_key,
        secret_key=settings.alpaca_paper_secret_key,
        paper=True,
    )
    account = cast(TradeAccount, client.get_account())
    print(
        f"OK  mode={settings.rizq_mode}  account_status={account.status}  "
        f"equity={account.equity}  buying_power={account.buying_power}"
    )
    return 0


def cmd_ingest_bars(args: argparse.Namespace) -> int:
    settings = get_settings()
    setup_logging(settings.log_level)

    tickers = [t.strip().upper() for t in args.tickers.split(",") if t.strip()]
    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)

    counts = ingest_daily_bars(tickers=tickers, start=start, end=end, settings=settings)
    print(f"Ingested daily bars for {len(counts)} ticker(s) from Alpaca (SIP, raw):")
    for ticker, n in sorted(counts.items()):
        print(f"  {ticker}: {n} rows")
    return 0


def _rules(args: argparse.Namespace) -> UniverseRules:
    return UniverseRules(
        min_price=args.min_price,
        min_dollar_volume=args.min_dollar_volume,
        min_listing_sessions=args.min_listing_sessions,
        kinds=frozenset({"stock", "etf"} if args.include_etfs else {"stock"}),
    )


def cmd_ingest_universe(args: argparse.Namespace) -> int:
    settings = get_settings()
    setup_logging(settings.log_level)
    manifest = import_trade_researcher(Path(args.source), settings.curated_zone)
    print(
        f"Imported {manifest['symbols']} symbols x {manifest['sessions']} sessions "
        f"({manifest['first_session']} -> {manifest['last_session']}) from {manifest['source']}"
    )
    print("Run `rizq universe report` for what is in it and what bias remains.")
    return 0


def cmd_universe_report(args: argparse.Namespace) -> int:
    settings = get_settings()
    setup_logging(settings.log_level)
    panel, m = load_universe(settings.curated_zone)
    rules = _rules(args)
    mask = universe_mask(panel, rules, m["source_liquidity_floor"])

    print(f"Snapshot of {m['source']}")
    print(f"  sha256 {m['source_sha256'][:16]}..., imported {m['imported_at'][:19]}Z")
    print(
        f"  {m['first_session']} -> {m['last_session']}: "
        f"{m['sessions']} sessions, {m['bars']:,} bars"
    )
    print(f"  symbols: {m['kinds']}; splits applied: {m['splits_applied']}")
    print(
        f"\nUniverse: {sorted(rules.kinds)}, raw close >= ${rules.min_price:g}, "
        f"{rules.adv_window}-day dollar volume >= ${rules.min_dollar_volume:,.0f}, "
        f">= {rules.min_listing_sessions} sessions listed"
    )
    table = summarize(panel, mask)
    if not args.include_holdout:
        table = table[table["year"] < HOLDOUT_START.year]
        print(f"(years from {HOLDOUT_START.year} on are held out; --include-holdout shows them)")
    print(table.to_string(index=False, float_format=lambda v: f"{v:,.0f}"))

    print("\nCounted, not dropped silently:")
    cov = m.get("coverage")
    if cov:
        print(
            f"  symbols Databento saw that Alpaca returned no bars for, common-stock types: "
            f"{cov['unpriced_stock_type_total']} symbol-years, "
            f"{cov['unexplained_total']} of them with no rename on record"
        )
    print(f"  zero-volume bars dropped at import: {m.get('zero_volume_bars_dropped'):,}")
    cut = m.get("histories_cut_at_year_end") or {}
    print(
        f"  stock histories that end on a year's final session (about 1 a year by chance): "
        f"{sum(cut.values())}  {cut}"
    )
    links = m.get("source_year_links") or {}
    print(
        f"  ticker handling: {links.get('ticker changed', '?')} ticker changes followed, "
        f"{links.get('ticker reused by another company', '?')} reused tickers split apart, "
        f"{links.get('unlinked', '?')} symbol-years the builder could not link to a prior year"
    )
    acts = (m.get("source_build_report") or {}).get("actions", {})
    if acts:
        print(
            f"  repairs by the source builder: {acts.get('splits_dropped_prices_disagree')} split "
            f"records dropped, {acts.get('splits_added_from_adjusted_prices')} added, "
            f"{acts.get('reverse_splits_inferred')} reverse splits inferred, "
            f"{acts.get('bars_blanked_bad_open')} bars blanked for a bad open"
        )
    print("\nRemaining bias is listed in full in the docstring of rizq/data/universe_import.py.")
    return 0


def _entry_day_resolver(
    args: argparse.Namespace, settings: Settings, aliases: dict[str, list[str]] | None = None
) -> MinuteBarResolver | None:
    if not args.resolve_entry_day:
        return None

    def fetch(symbol: str, day: date) -> pd.DataFrame:
        return fetch_alpaca_minutes(
            symbol, day, settings.alpaca_paper_api_key, settings.alpaca_paper_secret_key
        )

    return MinuteBarResolver(settings.curated_zone / "minute_bars", fetch, aliases)


def _print_resolver_stats(resolver: MinuteBarResolver | None) -> None:
    if resolver is not None:
        print(f"  entry-day minute bars: {dict(sorted(resolver.stats.items()))}")


def cmd_backtest_universe(args: argparse.Namespace) -> int:
    settings = get_settings()
    setup_logging(settings.log_level)
    signal = SIGNAL_REGISTRY[args.signal]
    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)

    if end >= HOLDOUT_START and not args.include_holdout:
        print(
            f"--end is on or after {HOLDOUT_START}, which is the holdout (spec §19): it is "
            "run once per finished rule. Pass --include-holdout for that run."
        )
        return 2
    panel, manifest = load_universe(settings.curated_zone)
    sessions = panel.sessions(start, end)
    if not sessions:
        print("No sessions in the universe panel for that range.")
        return 1
    mask = universe_mask(panel, _rules(args), manifest["source_liquidity_floor"])

    cfg = BacktestConfig.from_settings(settings)
    if args.risk_pct is not None:
        cfg = cfg.model_copy(update={"risk_per_trade_pct": args.risk_pct})
    resolver = _entry_day_resolver(args, settings, universe_aliases(settings.curated_zone))
    result = run_panel_backtest(
        signal, panel, sessions, cfg, universe=mask, entry_day_resolver=resolver
    )
    result.tickers = [f"universe:{manifest['source_sha256'][:12]}"]
    _print_metrics_summary(result)
    _print_resolver_stats(resolver)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(_serialize_result(result))
        print(f"\nResult written: {out}")
    return 0


def cmd_backtest(args: argparse.Namespace) -> int:
    if args.signal not in SIGNAL_REGISTRY:
        print(f"Unknown signal: {args.signal}. Available: {sorted(SIGNAL_REGISTRY)}")
        return 2
    if args.universe:
        if args.golden:
            print("--golden fixtures are for the hand-picked list, not the universe.")
            return 2
        return cmd_backtest_universe(args)
    if not args.tickers:
        print("Give --tickers, or --universe to run on the imported universe.")
        return 2

    settings = get_settings()
    setup_logging(settings.log_level)
    signal = SIGNAL_REGISTRY[args.signal]

    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)
    data_start = (
        date.fromisoformat(args.data_start) if args.data_start else start - timedelta(days=365)
    )
    tickers = [t.strip().upper() for t in args.tickers.split(",") if t.strip()]

    sessions = get_sessions(tickers, start, end, settings.curated_zone)
    if not sessions:
        print("No sessions found in curated zone for the given tickers/range.")
        return 1

    def loader(ticker: str) -> object:
        return get_bars(ticker, data_start, end, settings.curated_zone, adjusted=True)

    def raw_loader(ticker: str) -> object:
        return get_bars(ticker, data_start, end, settings.curated_zone, adjusted=False)

    resolver = _entry_day_resolver(args, settings)

    cfg = BacktestConfig.from_settings(settings)
    if args.risk_pct is not None:
        cfg = cfg.model_copy(update={"risk_per_trade_pct": args.risk_pct})
    result = run_backtest(
        signal=signal,
        tickers=tickers,
        sessions=sessions,
        bars_loader=loader,  # type: ignore[arg-type]
        cfg=cfg,
        raw_bars_loader=raw_loader,  # type: ignore[arg-type]
        entry_day_resolver=resolver,
    )

    _print_metrics_summary(result)
    _print_resolver_stats(resolver)

    if args.golden:
        GOLDEN_FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
        path = GOLDEN_FIXTURE_DIR / f"{args.signal}_{start.year}_{end.year}.json"
        path.write_text(_serialize_result(result))
        print(f"\nGolden fixture written: {path}")
    elif args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(_serialize_result(result))
        print(f"\nResult written: {out}")

    return 0


def _print_metrics_summary(result: BacktestResult) -> None:
    print(f"\n{result.signal_name}  {result.start} -> {result.end}")
    print(f"  tickers: {','.join(result.tickers[:20])}")
    print(
        f"  trades: {int(result.metrics.get('num_trades', 0))} closed, "
        f"{int(result.metrics.get('num_open_trades', 0))} still open"
    )
    print(f"  total return: {result.metrics.get('total_return', 0):.2%}")
    print(f"  CAGR: {result.metrics.get('cagr', 0):.2%}")
    print(f"  max drawdown: {result.metrics.get('max_drawdown', 0):.2%}")
    print(f"  Sharpe: {result.metrics.get('sharpe', 0):.2f}")
    print(f"  invested Sharpe: {result.metrics.get('invested_sharpe', 0):.2f}")
    print(f"  time in market: {result.metrics.get('time_in_market', 0):.2%}")
    print(f"  hit rate: {result.metrics.get('hit_rate', 0):.2%}")
    print(f"  expectancy: {result.metrics.get('expectancy_r', 0):.2f}R (closed trades with a stop)")
    print(f"  final equity: ${result.metrics.get('final_equity', 0):,.2f}")
    if result.diagnostics:
        print(f"  diagnostics: {result.diagnostics}")


def _serialize_result(result: BacktestResult) -> str:
    obj = result.model_dump(mode="json")
    obj["_generated_at"] = datetime.now().isoformat()
    obj["equity_curve_monthly"] = _monthly_equity(result)
    return json.dumps(obj, indent=2, sort_keys=True)


def _monthly_equity(result: BacktestResult) -> list[dict[str, object]]:
    if not result.equity_curve:
        return []
    by_month: dict[str, tuple[date, float]] = {}
    for point in result.equity_curve:
        key = f"{point.date.year:04d}-{point.date.month:02d}"
        existing = by_month.get(key)
        if existing is None or point.date > existing[0]:
            by_month[key] = (point.date, point.equity)
    return [{"date": d.isoformat(), "equity": eq} for _, (d, eq) in sorted(by_month.items())]


def _add_universe_rules(p: argparse.ArgumentParser) -> None:
    d = UniverseRules()
    p.add_argument("--min-price", type=float, default=d.min_price, help="floor on the raw close")
    p.add_argument(
        "--min-dollar-volume",
        type=float,
        default=d.min_dollar_volume,
        help="floor on 20-day average dollar volume",
    )
    p.add_argument("--min-listing-sessions", type=int, default=d.min_listing_sessions)
    p.add_argument("--include-etfs", action="store_true", help="ETFs are survivors only")
    p.add_argument(
        "--include-holdout",
        action="store_true",
        help=f"allow sessions from {HOLDOUT_START} on, which are held out by default",
    )


def main() -> int:
    parser = argparse.ArgumentParser(prog="rizq")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("health", help="check config + Alpaca paper connectivity")

    ingest = sub.add_parser("ingest", help="ingest market data into the curated zone")
    ingest_sub = ingest.add_subparsers(dest="ingest_cmd", required=True)
    ingest_bars = ingest_sub.add_parser(
        "bars", help="daily OHLCV bars + splits/dividends from Alpaca (merged into curated)"
    )
    ingest_bars.add_argument("--start", required=True, help="start date YYYY-MM-DD")
    ingest_bars.add_argument("--end", required=True, help="end date YYYY-MM-DD")
    ingest_bars.add_argument("--tickers", required=True, help="comma-separated tickers")

    ingest_universe = ingest_sub.add_parser(
        "universe", help="snapshot the broad-universe panel built by trade-researcher"
    )
    ingest_universe.add_argument("--source", default=str(DEFAULT_SOURCE), help="its data directory")

    uni = sub.add_parser("universe", help="inspect the imported universe")
    uni_sub = uni.add_subparsers(dest="universe_cmd", required=True)
    _add_universe_rules(uni_sub.add_parser("report", help="coverage, counts and remaining bias"))

    bt = sub.add_parser("backtest", help="run a backtest")
    bt.add_argument("signal", help=f"signal name (one of: {sorted(SIGNAL_REGISTRY)})")
    bt.add_argument("--start", required=True)
    bt.add_argument("--end", required=True)
    bt.add_argument("--tickers", default=None)
    bt.add_argument(
        "--universe",
        action="store_true",
        help="run on the imported broad universe instead of --tickers",
    )
    _add_universe_rules(bt)
    bt.add_argument(
        "--data-start",
        default=None,
        help="data window start (defaults to --start minus 365 days for signal pre-warm)",
    )
    bt.add_argument(
        "--risk-pct",
        type=float,
        default=None,
        help="size entries that carry a stop to risk this fraction of equity (e.g. 0.01)",
    )
    bt.add_argument(
        "--resolve-entry-day",
        action="store_true",
        help="settle ambiguous entry-day stops with Alpaca 1-minute bars (cached)",
    )
    bt.add_argument("--golden", action="store_true", help="write/refresh golden fixture")
    bt.add_argument("--out", help="path to write full result JSON")

    args = parser.parse_args()

    if args.cmd == "health":
        return cmd_health()
    if args.cmd == "ingest" and args.ingest_cmd == "bars":
        return cmd_ingest_bars(args)
    if args.cmd == "ingest" and args.ingest_cmd == "universe":
        return cmd_ingest_universe(args)
    if args.cmd == "universe" and args.universe_cmd == "report":
        return cmd_universe_report(args)
    if args.cmd == "backtest":
        return cmd_backtest(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
