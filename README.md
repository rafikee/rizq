# rizq

Semi-autonomous swing trading engine. See `trading_engine.md` for the design spec.

## Setup (local)

```bash
brew install uv
cp .env.example .env  # fill in Alpaca paper keys
uv sync
uv run rizq health    # read-only check of config + Alpaca paper connection
uv run uvicorn rizq.api:app --reload
```

## Research

```bash
# daily bars + splits/dividends from Alpaca into data/curated (merges, never overwrites history)
uv run rizq ingest bars --start 2019-01-01 --end 2025-12-31 --tickers ASTS,MVST,IREN,MU,AMD,IOT,HIMS,TTD

uv run rizq backtest sma_50_200_cross --start 2021-01-01 --end 2025-12-31 --data-start 2019-01-01 \
  --tickers ASTS,MVST,IREN,MU,AMD,IOT,HIMS,TTD --out data/backtests/sma.json
uv run rizq backtest donchian_breakout --risk-pct 0.01 ...   # buy-stops, stops, risk sizing

uv run streamlit run app.py   # dashboard over tests/golden and data/backtests
uv run pytest                 # golden tests need the ingest above; they skip without it
```

## Deploy

Push to `main` on GitHub. The build workflow:
1. Builds a `linux/arm64` image.
2. Pushes `ghcr.io/rafikee/rizq:latest` and `:<sha>`.
3. Triggers Coolify on baradapi to pull and redeploy.

Required GitHub secrets:
- `COOLIFY_API_TOKEN`
- `COOLIFY_RIZQ_UUID`  (the app UUID Coolify assigns when you create the app)

Required Coolify env vars (set in Coolify's UI, not in the repo):
- `ALPACA_PAPER_API_KEY`, `ALPACA_PAPER_SECRET_KEY`
- `ALPACA_PAPER_BASE_URL=https://paper-api.alpaca.markets`
- `RIZQ_MODE=paper`

Coolify must mount a persistent volume at `/data`.
