name: Indian Equity Event Monitor

on:
  schedule:
    - cron: "45 2 * * 1-5"   # 08:15 AM IST
    - cron: "15 3 * * 1-5"   # 08:45 AM IST
    - cron: "45 4 * * 1-5"   # 10:15 AM IST
    - cron: "45 6 * * 1-5"   # 12:15 PM IST
    - cron: "45 8 * * 1-5"   # 02:15 PM IST
  workflow_dispatch:
    inputs:
      tagged_tickers:
        description: "Comma-separated NSE tickers to tag (e.g. PTCIL,CUPID,IDEA,IEX)"
        required: false
        default: "PTCIL,CUPID,WAAREERTL,IDEA,IEX,YESBANK"

permissions:
  contents: write

jobs:
  predict:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.11"
      - run: pip install requests yfinance numpy
      - env:
          TAGGED_TICKERS: ${{ github.event.inputs.tagged_tickers || 'PTCIL,CUPID,WAAREERTL,IDEA,IEX,YESBANK' }}
        run: python equity_event_monitor.py --tagged "$TAGGED_TICKERS" --out-dir output
      - run: |
          git config user.name "equity-bot"
          git config user.email "bot@users.noreply.github.com"
          git add output/
          git diff --staged --quiet || git commit -m "Update predictions"
          git push
