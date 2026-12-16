# Naukri auto-apply agent

## Setup (once)
```bash
cd naukri_agent
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium
python agent.py login        # log in manually in the window, press Enter in terminal
```

## Daily use
```bash
python agent.py run          # DRY RUN: shows what it would apply to, clicks nothing
python agent.py run --live   # really applies (respects daily cap + filters)
python agent.py report       # today's results + jobs needing manual action
```

Run the dry run first and compare with what you'd apply to by hand. Tune `config.yaml` until it matches.

## What it skips (listed in the report for you to handle)
- Jobs that open a questionnaire/chatbot (`needs_manual`)
- Jobs that redirect to the company site (`external`)
- Jobs you already applied to, or seen before (stored in `jobs.db`)

## If it stops working
Naukri changes its page markup occasionally. All selectors are at the top of `agent.py`;
open a job page, right-click the Apply button, Inspect, and update the selector.

## Scheduling (optional)
Cron example (weekdays 10:00): `0 10 * * 1-5 cd /path/naukri_agent && .venv/bin/python agent.py run --live`
