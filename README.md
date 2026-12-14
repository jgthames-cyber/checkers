# Checkers

Three small personal monitors that run on GitHub Actions and post results to private
ntfy feeds. An outside scheduler starts them with `workflow_dispatch`.

| Folder | Workflow | What it does |
|---|---|---|
| `sales/` | `sales.yml` | Checks a few Shopify stores' `products.json` for sales on set thresholds. State is kept in the Actions cache. `sales/laptop/` holds an optional Windows fallback that posts store catalogs from a home computer. |
| `fantasy/` | `fantasy.yml` | Checks Sleeper fantasy lineups before NFL kickoffs and compares them with a lineup optimizer. |
| `sports/` | `sports.yml` | Collects scores, standings and ratings into a daily digest. |

Feed names, logins and usernames are repository secrets. Run logs print only `ok` or an
error; results go to the feeds.

Secrets: `SALES_FEED_TOPIC`, `SALES_PHONE_TOPIC`, `LAPTOP_TOPIC`, `FANTASY_FEED_TOPIC`,
`FANTASY_PHONE_TOPIC`, `SPORTS_FEED_TOPIC`, `SLEEPER_USERNAME`, and optionally
`FF_USERNAME`, `FF_PASSWORD` or `FF_STORAGE_STATE_B64`.

Self-tests: `python sales/watch.py --self-test`, `python fantasy/monitor.py --self-test`,
`python fantasy/relay.py --self-test`, `python fantasy/window.py --self-test`,
`python sports/sports.py --self-test`.
