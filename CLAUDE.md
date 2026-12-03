# Rizq — Swing Trading Engine

*Rizq* (رزق): provision, sustenance — what is allotted to you. The project is a tool for compounding that provision through disciplined participation in the equity markets, not a get-rich engine.

## Source of truth

`trading_engine.md` (repo root) is the canonical design document. Architecture, layer contracts, philosophy, scope, and the incremental build path all live there. **Always re-read it before proposing structural changes.** If a request conflicts with the spec, surface the conflict instead of silently picking a side — the spec wins by default, but the spec is also a living document and worth updating when reality teaches us better.

Section 19 ("Open Questions") lists decisions explicitly deferred. When work touches one of those, name it — don't quietly pick a default.

---

## Where things stand (2026-12-02) — start here

Phases 1 and 2 are done, and so is the first task of Phase 3 (entry-day stops settled with minute bars). **Next is the rest of Phase 3, the risk model**: stop placement, sizing rules, exit manager, heat and loss caps (spec §17; build order is universe → risk model → trend template → base patterns). Those are trading decisions, so bring options to the operator and use `technical-analyst` before writing rules.

What exists and is trusted:

- **Data**: `rizq ingest bars` pulls raw SIP daily bars, splits and dividends from Alpaca into `data/curated/` (gitignored; merges, never overwrites). `get_bars(adjusted=True)` applies splits at query time and raises if corporate actions were never ingested. `src/rizq/data/alpaca_source.py` explains how a ticker is tied to one company.
- **Engine**: `src/rizq/backtest/engine.py`. A `Strategy` (`protocol.py`) is called once per session after the close with every ticker's bars and its open positions, and returns intents (`schemas.py`: `EnterLong` as market-on-open / buy-stop / limit, `ExitLong`, `SetStop`). The fill rules are in the engine's module docstring; each has a hand-computed test in `tests/test_engine_orders.py`. The old per-ticker `SignalFunction` still runs through `PerTickerStrategy`.
- **Universe**: `rizq ingest universe` snapshots trade-researcher's built panel into `data/curated/universe/` (9,236 symbols from 2018, dead companies included, with the source file's hash in `manifest.json`). `rizq universe report` prints coverage and what was counted. `src/rizq/data/panel.py` is the sessions x symbols store, `src/rizq/funnel/universe.py` the point-in-time filter, and the docstring of `src/rizq/data/universe_import.py` is the statement of remaining bias. `rizq backtest <signal> --universe` runs on it in seconds.
- **Strategies read arrays.** `MarketView` carries sessions x symbols arrays cut off at today, plus `raw_close` and today's universe row. `market.bars[ticker]` still works for a handful of names and is too slow to loop over thousands.
- **Golden backtests**: `tests/golden/`, regenerate commands in `tests/test_golden_backtest.py`. They need local data and skip without it. The rewritten engine reproduced the pre-rewrite SMA fixture to the cent on the old bars, so the fixture change on 2026-12-02 is the data change alone.
- `backtest-auditor` and `execution-safety-reviewer` reviewed the above; their findings were applied.

Known limits, all deliberate, none fixed yet:

- **2024 onward is the holdout** (decided 2026-12-02). Rules are developed on 2019-2023 and the holdout is run once per finished rule. The CLI refuses `--end` from 2024 on without `--include-holdout`; never pass it unless the operator asks for a holdout run by name.
- **Prices carry future splits.** Anything in dollars or shares (a price floor, a tick, a share-volume rule) must go through `raw_close`; the engine already sizes orders at the day's real price. Anything cross-sectional (breadth, RS rank) must be computed over `market.eligible`, because the panel's columns were chosen with hindsight.
- **The universe is a snapshot, not a feed.** rizq cannot refresh it; it re-imports whatever trade-researcher last built. Some companies bought mid-year are missing their final partial year in that source (ULTI is missing January-May 2019).
- **Universe thresholds are decided** (2026-12-02): $5 raw close, $6M a day, 60 sessions listed, stocks only. Don't tune them against strategy results. The liquidity floor cannot go below $5M on this snapshot.
- **The Alpaca fetch is right only for companies listed today.** A dead company whose ticker was reassigned cannot be fetched this way.
- **No partial exits, no settlement lag, no margin** in the engine. Dividends are stored but not applied.
- **Entry-day stops** are settled from Alpaca minute bars with `--resolve-entry-day` (`src/rizq/backtest/entry_day.py`, cache in `data/curated/minute_bars/`); without the flag, or when the minute bars can't tell, the pessimistic daily-bar rule decides. Golden fixtures run without it.
- **Other intraday guesses remain and all flatter results**: stops on carried positions fill at the stop even through an intraday gap, buy-stops fill at the trigger, and the entry day's whole high feeds trailing stops. The engine docstring lists them.
- **The broad Donchian reference run is chaotic.** It is always fully invested with far more candidates than cash, so one changed fill reshuffles everything after it; its total return moved between -55% and -78% across engine fixes. Compare diagnostics and individual trades, not its headline.
- Spec §19 lists the remaining open questions.

**`~/dev/trade-researcher` is where the universe comes from.** It has the survivorship-free symbol list from Databento (`data/built/itch_daily.parquet`, `securities.parquet`), Alpaca raw bars and corporate actions under `data/raw/alpaca/`, and the builder that follows ticker changes (`data/built/panel_full.npz`, which rizq imports). Its `docs/CHARTER.md` data section explains the sources. It is another agent's active project: read from it, never write to it. The two simulators stay separate by decision (90-day maximum hold and fixed 10% positions are hard rules there). **Databento costs money per request; ask before any Databento call.**

Keys: `.env` uses the Alpaca paper pair and Databento key from `~/.config/trade-researcher/env` (switched 2026-12-02; the previous `.env` is at `~/.config/rizq/env.pre-20261202`). Config load refuses an Alpaca key that does not start with `PK`.

Production: the Coolify app is `rizq` (UUID `kmfkambspot3ger3qfrzc27u`), serving `/health` and `/alpaca/health` only. It has no barada.dev hostname and does not answer from outside the Pi. Its Alpaca env vars were updated to the same paper pair on 2026-12-02; check it with `docker exec` on `baradapi`.

---

## Hard rules — these are not negotiable

1. **Paper trading only.** `ALPACA_PAPER_BASE_URL` must point at the paper endpoint. Live credentials are not stored in this repo and not used by any code path. Any change to broker config requires explicit confirmation from the user, every time.
2. **No machine-initiated orders — paper or live — until explicitly enabled.** This is stricter than the spec's default. The system produces information (screens, watchlist rows, ticket drafts). The human places every order on Alpaca, in any mode. Relaxation will be selective and explicit (e.g., automated stops on an already-open position) and only after the operator says so.
3. **Never place real orders during development or testing.** Not on paper, not on live. Tests mock the broker. Smoke tests against paper require the user to ask for them by name.
4. **Human approves every transaction in live mode** — without exception, forever, until the user explicitly removes the rule. The Approval Queue (spec §10) is the chokepoint.
5. **No options. No shorting. No leverage beyond what an Alpaca margin account permits on long equity.** These are scope boundaries from spec §2 — do not propose features that violate them.
6. **No live trading code paths exist yet.** When live mode is eventually added, it must be gated behind an explicit config flag *and* a separate credentials file that doesn't exist by default.

---

## How to collaborate with me

I'm a Python developer and a trader, but **learning in both areas**. I want a thoughtful collaborator, not an order-taker.

- **Push back.** On trading approaches, code design, testing strategy, risk management — all of it. If a rule I'm proposing contradicts the spec's philosophy (asymmetric payoffs, cut losses fast, point-in-time correctness, regime as multiplier-not-gate), say so. If a code pattern is going to bite us in six months, say so.
- **Explain the trade-off.** When you push back, give me the alternative and the reason. I'm here to learn, not just to be corrected.
- **Two domains, equal weight.** I need pushback on the *trading* as much as the *coding*. A clean implementation of a bad rule is still a bad rule.
- **Surface open questions early.** If a piece of work depends on something in spec §19 ("Open Questions"), call it out before writing code.

---

## Sub-agents — use them, don't pretend to be them

Five specialized review agents live in `.claude/agents/`. They're read-only and give focused expert pushback. Invoke them by name (or let the harness pick) when their domain comes up.

| Agent | Invoke when |
|---|---|
| `technical-analyst` | designing or modifying technical setup logic, Minervini/Weinstein/VCP rules, RS calculations, entries/stops/targets, base-pattern detection |
| `fundamental-analyst` | designing or modifying CANSLIM screens, fundamental scoring, earnings/sales acceleration logic, financial-statement features |
| `macro-analyst` | designing or modifying the Regime Engine, sector macro scores, breadth/credit/volatility/policy components, regime-conditioned behavior |
| `backtest-auditor` | reviewing backtests, signal evaluation, or anything where look-ahead bias, survivorship bias, or point-in-time correctness could creep in |
| `execution-safety-reviewer` | **mandatory** before any change to broker-facing code, order routing, mode flags, credential handling, or anything that could mutate an Alpaca account |

Each is a *reviewer*, not an implementer. I (main Claude) write the code; they critique it.

---

## Trading principles to honor at all times (spec §3 distilled)

1. **Cut losses fast, let winners run.** Initial stops are rigid; trailing stops are generous. Many small losses are fine; giving back a big winner is not.
2. **Macro gates behavior, not ideas.** The regime engine decides *whether* and *how aggressively* to trade. It does not filter individual stock candidates.
3. **Macro tailwinds amplify conviction**, they don't gate it.
4. **Point-in-time correctness.** Every datum carries `as_of` (when it refers to) and `observed_at` (when we learned it). Backtests use only what was available at decision time.
5. **Stable contracts, disposable implementations.** Schemas (Watchlist Row, ThemeScore, RegimeReading) are versioned. Implementations behind them are free to evolve.
6. **One codebase for live and backtest.** Same signal functions in both. No parallel backtest codepath.
7. **Kill switches are primary features**, not afterthoughts.
8. **Layered human oversight.** Every recommendation carries human-readable `reasons` and `flags`.

---

## On backtests — the universe matters more than the rules

Two rules to remember every time we run or interpret a backtest:

1. **A hand-picked-universe backtest validates the *engine*, not the *strategy*.** Phase 1 deliberately uses ~10 hand-picked stocks. That's enough to prove entries, exits, fills, stops, sizing, and PnL math are correct. It is **not** enough to claim a strategy works. Selection bias on hand-picked names is worse than survivorship bias on any index — you used the answer to pick the test data. When reporting Phase 1 results, the questions are *"did the engine compute these correctly?"* not *"is the trend template profitable?"* The latter waits for Phase 4, on the broad universe Phase 2 builds.

2. **Strategy validation requires a less-biased universe.** Once the engine is solid, scaling the universe is what turns a backtest into evidence. Until then, report numbers without interpretation, and don't form opinions about the rules from the small-universe runs.

The `backtest-auditor` agent enforces this — invoke it before reporting any backtest result.

---

## Tech stack

Opinionated and chosen — not the only valid picks, but consistent picks. Don't introduce alternatives without flagging it.

- **Python 3.13** (slim base image).
- **uv** for env management and dependency locking. `uv.lock` is committed.
- **ruff** for lint + format. **mypy --strict** for types. **pytest** for tests.
- **pydantic v2** for all schemas (Watchlist Row, ThemeScore, RegimeReading, config) and settings.
- **SQLAlchemy 2.0 + Alembic** for the stateful tables (orders, fills, positions, journal, signals_log, regime_log, audit_log). Backing store: SQLite at `/data/rizq.db` (mounted volume in production).
- **DuckDB + Parquet** for the analytical/feature zones (price history, watchlist snapshots, computed features). Partition Parquet by date.
- **alpaca-py** for the broker (paper) and for market data: raw SIP daily bars, splits, dividends. **Databento is never a price source** — its per-exchange daily bars include extended-hours prints and one venue's volume. It names the universe (which symbols traded each day, dead ones included).
- **structlog** for structured logging. JSON in production, console-friendly in dev.
- **httpx** for HTTP. **tenacity** for retries on ingestion.
- **Streamlit** for the first dashboard.

---

## Repository structure (target — build incrementally)

```
rizq/
├── trading_engine.md           # source of truth
├── CLAUDE.md
├── .claude/agents/             # sub-agent definitions
├── pyproject.toml              # uv-managed
├── uv.lock
├── Dockerfile
├── .github/workflows/build.yml # → ghcr.io → Coolify
├── .env.example                # never commit a real .env
├── alembic.ini
├── migrations/                 # alembic migrations
├── src/rizq/
│   ├── config/                 # pydantic settings, yaml loaders
│   ├── data/                   # ingestion + storage (raw/curated/feature zones)
│   ├── funnel/                 # per-stock funnel (universe, RS, fundamentals, technical, event scrub)
│   ├── theme/                  # sector/industry macro scores
│   ├── catalyst/               # event stream
│   ├── watchlist/              # Watchlist Row assembly + versioned schema
│   ├── regime/                 # regime engine
│   ├── decision/               # thin orchestrator: filters, sizing, heat, correlation
│   ├── approval/               # approval queue
│   ├── execution/              # broker abstraction (alpaca first)
│   ├── state/                  # SA models, journal, audit
│   ├── backtest/               # uses same signal funcs as live
│   ├── monitoring/             # alerts + dashboard
│   └── cli.py                  # entrypoints
├── tests/
└── scripts/                    # one-off ops scripts
```

Build follows spec §17 phases (reordered 2026-12-02: universe, risk model, trend template, base patterns). Don't sprint ahead — each phase must leave the system in a working state.

---

## Deployment framework (mirrors `nahw`)

Production runs on `baradapi` (Raspberry Pi) under Coolify. The flow:

1. Commit to `main` on GitHub.
2. `.github/workflows/build.yml` builds a `linux/arm64` image, pushes `ghcr.io/rafikee/rizq:latest` and `:<sha>`.
3. Workflow hits Coolify's deploy webhook → Coolify pulls and redeploys.
4. SQLite database is on a `/data` volume that Coolify mounts. Survives redeploys.
5. Secrets are set in Coolify's UI as env vars. Locally they live in `.env` (gitignored).

When building/debugging the deployment side, reference `https://github.com/rafikee/nahw` — its Dockerfile and workflow are the template. The Pi can be inspected directly via `ssh baradapi`.

For local dev: `uv run` everything. SQLite at `./data/rizq.db`. `.env` from `.env.example`.

---

## Reference codebase: `souptrader`

`https://github.com/rafikee/souptrader` is the user's existing trade-performance tracker. **It is not what we're building** — it tracks completed trades; rizq generates and manages them. But it has useful real-world pieces:

- Working Alpaca account integration and credential pattern.
- SQLite schema for trade history (peewee — we use SA, so adapt don't copy).
- Cron-driven update scripts.
- Trading P&L summarization logic.

When relevant, look there before reinventing — but adapt to rizq's conventions. Do not vendor it as a dependency.

---

## Workflow

- **Git**: commit directly to `main`. Keep it simple. No PRs required.
- **Tests**: run `uv run pytest` after meaningful changes. Don't run tests that would hit the broker.
- **Lint/types**: `uv run ruff check`, `uv run ruff format`, `uv run mypy src/` after meaningful changes.
- **Migrations**: every state-table change comes with an Alembic migration. Never edit the DB schema by hand.
- **Versioning the contracts**: when a Watchlist Row / ThemeScore / RegimeReading schema changes, bump its `*_version` and write a migration note in the model docstring.

---

## A note on the model's training data

Modern Python tooling moves fast. Default to checking package versions and docs (`uv pip show <pkg>`, `pyproject.toml`) before writing code for any third-party library — especially `alpaca-py`, `pydantic v2`, `SQLAlchemy 2.0`, and Alembic, all of which have meaningfully different APIs from older majors.

The trading literature (CANSLIM, Minervini, Weinstein, O'Neil) is broadly stable, but specific thresholds in popular write-ups are not gospel — backtest before adopting.
