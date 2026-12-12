<p align="center"><img src="household/static/icon-192.png" alt="" width="88"></p>

<h1 align="center">Household Finance</h1>

<p align="center"><strong>A private money app for a two-person household, on a server you own.</strong><br>
Bank sync, receipts read by AI, budgets and a monthly plan, bills and balance forecasts, savings goals, debt payoff, home projects and taxes. No subscription, and your data never leaves home.</p>

<p align="center">
  <a href="docs/install.md"><strong>Install</strong></a> ·
  <a href="docs/features.md"><strong>Features</strong></a> ·
  <a href="docs/banks-and-ai.md">Banks &amp; AI</a> ·
  <a href="docs/backups.md">Backups</a> ·
  <a href="docs/development.md">Development</a>
</p>

<p align="center">
  <a href="https://github.com/jon-c650/household-finance/actions/workflows/tests.yml"><img src="https://github.com/jon-c650/household-finance/actions/workflows/tests.yml/badge.svg" alt="Tests"></a>
  <a href="https://github.com/jon-c650/household-finance/pkgs/container/household-finance"><img src="https://img.shields.io/badge/docker-ghcr.io-2496ED?logo=docker&logoColor=white" alt="Docker image"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="MIT license"></a>
</p>

![The overview](docs/screenshots/overview.jpg)

## Why it's different

- **Your data stays home.** It runs on a small VM you own (Docker Compose: Flask, PostgreSQL, Caddy). Bank access is read-only through [SimpleFIN Bridge](https://beta-bridge.simplefin.org); bank passwords never touch the app.
- **AI that can't make numbers up.** AI reads receipts, suggests categories and answers questions, but the totals always come from the ledger. Every figure an AI writes or finds is checked against its source (your data, or the public page it cites) and rejected if it doesn't match. Nothing it suggests is saved until you accept it. It works with a local model through [Ollama](https://ollama.com), so receipts and questions can stay on your network; Claude is optional.
- **Built for two.** Each person has their own login and a second step at every sign-in: a passkey (Face ID, Touch ID or the device PIN) or an authenticator code. Mine / Spouse's / Combined views.
- **Made for the phone too.** Installs to the home screen; snap a receipt and it's read and matched to the card charge when it arrives.
- **Careful with your money's history.** Password-protected nightly backups with restore from the admin panel, audit log of every change, and no data ever leaves except what you set up (bank sync, optional email, optional AI).

## A look around

| Plan the month from your paychecks | See where balances are heading | Every transaction has a page |
|---|---|---|
| ![Monthly plan](docs/screenshots/monthly-plan.jpg) | ![Balance forecast](docs/screenshots/balance-forecast.jpg) | ![Transaction detail](docs/screenshots/transaction.jpg) |
| **Compare two months** | **Credit cards in one place** | **Savings goals in three steps** |
| ![Compare months](docs/screenshots/compare.jpg) | ![Credit cards](docs/screenshots/credit-cards.jpg) | ![Goal wizard](docs/screenshots/goal-wizard.jpg) |
| **Your home's value and equity** | **Home projects** | **Plan ahead for big changes** |
| ![Assets](docs/screenshots/assets.jpg) | ![Project](docs/screenshots/project.jpg) | ![Plan ahead](docs/screenshots/plan-ahead.jpg) |
| **Retirement** | **Taxes, ready for your preparer** | **Password-locked backups** |
| ![Retirement](docs/screenshots/retirement.jpg) | ![Taxes](docs/screenshots/taxes.jpg) | ![Backups](docs/screenshots/backups.jpg) |

<img src="docs/screenshots/phone.jpg" alt="The overview on a phone" width="240" align="right">

## What it does

- **Everyday money:** bank sync with pending items, an Inbox for everything that needs a decision, rules that categorize for you, splits, tags and notes, receipts read from a photo and matched to the card charge, credit cards with limits and statements.
- **Budgets and bills:** category budgets that can roll over, a monthly plan that gives every dollar a job, bills and recurring charges found automatically, a balance forecast with low-balance warnings, and alerts for large charges, deposits and fees.
- **Saving and planning:** savings goals and a planner, ways to save from your own spending, debt payoff by snowball or avalanche, plan ahead for a move or a new job, and retirement projections.
- **Home and business:** assets and equity, house papers read for you, home projects, side-business invoices, FSA and HRA claims, work expense reports and a tax-time summary.
- **For two people:** a login each with Face ID, a fingerprint or an authenticator; Mine, Spouse's and Combined views; reminder and weekly emails.

The full list is in [Features](docs/features.md).

<br clear="right">

## Install

On a Linux server or VM at home with Docker:

```bash
curl -fsSLO https://raw.githubusercontent.com/jon-c650/household-finance/main/install.sh
bash install.sh
```

The installer asks for the server's address on your home network, a name to open it by, your time zone, and each person's login. It makes every other password and key itself, downloads the ready-made app (Intel/AMD or ARM), starts it and schedules the daily bank sync and backups. Run it again any time to update. The [install guide](docs/install.md) walks through each step, including trusting the app's certificate on your phones.

## Documentation

| | |
|---|---|
| [Install](docs/install.md) | Installing, the certificate, the phone app, updating, outside access |
| [Features](docs/features.md) | Everything the app does, by section |
| [Banks, receipts and AI](docs/banks-and-ai.md) | SimpleFIN bank sync, receipt reading, Ollama and Claude |
| [Using the ledger](docs/ledger.md) | Opening balances, imports, transfers and corrections |
| [Backups](docs/backups.md) | Encrypted backups, restoring, moving to a new server |
| [Development](docs/development.md) | Tests, running it locally, building and publishing the image |

> **Note:** this is a personal project shared as-is. It isn't financial advice, and you're responsible for securing your own server.

## License

[MIT](LICENSE): use it, change it and share it, with the copyright notice kept. It comes with no warranty; it handles financial data, so review it and secure your own server before trusting it with yours.
