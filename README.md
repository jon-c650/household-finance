# Household Finance

**A private, self-hosted money app for a two-person household.** Bank sync, receipts read by AI, budgets, credit cards, assets and home projects, plain-English questions about your spending, and a weekly email, all running on your own server.

![Overview](docs/screenshots/overview.jpg)

| A transaction and its history | Compare two months | New savings goal |
|---|---|---|
| ![Transaction detail](docs/screenshots/transaction.jpg) | ![Compare months](docs/screenshots/compare.jpg) | ![Goal wizard](docs/screenshots/goal-wizard.jpg) |
| **Credit cards** | **Assets and equity** | **Home projects** |
| ![Credit cards](docs/screenshots/credit-cards.jpg) | ![Assets](docs/screenshots/assets.jpg) | ![Project](docs/screenshots/project.jpg) |
| **Plan ahead** | **Taxes** | **Password-locked backups** |
| ![Plan ahead](docs/screenshots/plan-ahead.jpg) | ![Taxes](docs/screenshots/taxes.jpg) | ![Backups](docs/screenshots/backups.jpg) |
| **Retirement** | | |
| ![Retirement](docs/screenshots/retirement.jpg) | | |

<img src="docs/screenshots/phone.jpg" alt="The overview on a phone" width="260" align="right">

### What makes it different

- **Your data stays home.** It runs on a small VM you own (Docker Compose: Flask, PostgreSQL, Caddy). Bank access is read-only through [SimpleFIN Bridge](https://beta-bridge.simplefin.org); bank passwords never touch the app.
- **AI that can't make numbers up.** AI reads receipts, suggests categories and answers questions, but the totals always come from the ledger. Every figure an AI writes or finds is checked against its source (your data, or the public page it cites) and rejected if it doesn't match. Nothing it suggests is saved until you accept it. It works with a local model through [Ollama](https://ollama.com), so receipts and questions can stay on your network; Claude is optional.
- **Built for two.** Each person has their own login and a second step at every sign-in: a passkey (Face ID, Touch ID or the device PIN) or an authenticator code. Mine / Spouse's / Combined views.
- **Made for the phone too.** Installs to the home screen; snap a receipt and it's read and matched to the card charge when it arrives.
- **Careful with your money's history.** Password-protected nightly backups with restore from the admin panel, audit log of every change, and no data ever leaves except what you set up (bank sync, optional email, optional AI).

### What it does

Overview and monthly summary · seven sections with page tabs · Inbox for everything that needs a decision · bank sync with pending items and available balances · receipts with OCR and automatic matching · budgets · reports with CSV, print and email · compare any two months · a detail page for every transaction · cash flow and savings rate · bills and recurring charges · credit cards (limits, use, statement PDFs for reconciliation) · assets with equity and looked-up values · home projects with "will it add value?" research · savings goals, a goal wizard and a planner with per-person cut-backs · plan ahead for changes like a new mortgage · FSA/HRA claims · work expense reports · taxes: business expenses, home office and deductions for your preparer · gift and set-aside funds · reminder and weekly status emails · passkey sign-in · password-locked backups with restore. Details below.

<br clear="right">

> **Note:** this is a personal project shared as-is. It isn't financial advice, and you're responsible for securing your own server. See [Deploy on the VM](#deploy-on-the-vm) and [Encrypted backups and recovery](#encrypted-backups-and-recovery).

## Features

- **Overview** is built to encourage saving, not to dwell on debt. It opens with a word of encouragement and this month's wins, all computed from the ledger: spending less than the same days last month, income kept, categories that came down, money added to savings, payments made toward cards and loans, budgets on track and the goal closest to done. When spending is running higher it leads with what's going right and says the rest gently. Below that: what you've kept, spent, saved and paid down this month, the monthly summary, spending by category, cash flow, recent transactions, accounts (cards and loans folded into one line), budgets and upcoming bills. Net worth and the full debt picture live on Accounts, Credit cards and Pay off debt.
- **Banks** pulls balances and transactions automatically from most US banks, card issuers and lenders through [SimpleFIN Bridge](https://beta-bridge.simplefin.org) (read-only, about $15/year paid to SimpleFIN). Each sync records the bank's balance as a statement, so the account page shows whether the ledger matches the bank.
- **Accounts** cover checking, savings, cards, PayPal, Amazon financing, auto loans, mortgages and other assets and liabilities. Besides sync, each account takes **OFX/QFX** downloads (the "Quicken" export almost every bank offers), mapped **CSV** imports and manual entries, plus statement reconciliation.
- **Receipts** stores photos and PDFs, reads them with OCR (merchant, date, total, tax, line items), files them under a category such as **Gas & fuel**, and catalogues them. A receipt counts toward spending immediately. When the matching card charge arrives (same amount, posted up to a week later), the two are linked automatically so the purchase is counted once and the bank transaction takes the receipt's category. Photos are cropped to the paper, straightened and evened out like a scanner app (OpenCV) before they're read; the photo as taken is kept and one tap puts it back. Choose a **project** on the receipt (or the Snap page) and it counts there right away, then moves to the bank transaction when they match.
- **Snap receipt** is a phone-friendly camera page. Install the site to your home screen and it behaves like an app: tap the icon, tap **Take photo**, and the receipt is uploaded and read.
- **Reports** cover any date range (with presets for this month, last month, year to date, last 12 months and last year), any set of categories, one account or all, and either spouse or combined. Group by category, month, merchant or account, and download the transactions as CSV.
- **Transaction detail**: click any transaction (in reports, the overview or an account) for its own page: date, account, category, receipt and fund tags, what you spend at that merchant this year and per month, the typical purchase, and the other transactions there across all accounts. Change its category or project, or exclude it from totals, right on the page.
- **Compare months** (a tab under Spending) puts two months side by side: spent, income and the difference, then every category with paired bars and the change, and the merchants that changed most. While a month is still under way it compares the same days of the other month, with a link to compare the whole month instead.
- **Get older history**: SimpleFIN only sends about 90 days on the first sync. **Get older history** on a connection asks for up to a year more without changing today's balances, and says how far back each account already goes when nothing older is available.
- **Rules** auto-categorize imported and synced transactions. Your rules run first ("description contains X → category"), then built-in keywords for common merchants (Shell, Chevron, Costco Gas → Gas & fuel; Safeway, Trader Joe's → Groceries; card payments → Transfer; payroll → Income). Checking **Always use this category** on a receipt creates a rule.
- **Inbox** collects everything that needs a decision in one place: transactions to categorize (one choice per merchant, optionally remembered as a rule), receipts to check, receipts whose bank charge never arrived, bills due this week, budgets near or over their limit, bank syncs that are failing, and subscription price increases. The sidebar and phone tab bar show how many items are waiting.
- **Credit cards** puts every card on one page: what's owed, the credit limit, credit available and the share of the limit used (with a bar per card and in total), plus this month's charges, payments, pending items and the top categories each card was used for. Limits come from the bank's figures where it reports them, or from the limit entered on the card's page.
- **Documents** for each asset keep the appraisal, mortgage papers, deed, insurance and more with it (PDFs and photos, stored in the database and in encrypted backups). For a home, appraisals and mortgage papers are read on the server (text, or Tesseract for scans) for the value, loan amount, rate and dates. An AI service is asked only when you press its button, sees only short passages with long numbers hidden, and any figure it gives that isn't in them is dropped. You check the figures, they wait until closing day, and one press then sets the value, adds the mortgage and links the two.
- **Assets** lists your home, vehicles (a new account type) and other things of value with what each is worth, the loan linked to it and the equity. **Update the value by hand**, open a home's address with **Check on Zillow** and type in its Zestimate (the app never reads Zillow itself), or **Look up today's value**: the app searches through your own SearXNG server (set under Admin → AI services → Web search), reads the top public pages (HTTPS, public hosts only, capped so a local model's context isn't overrun) and the first AI service proposes a value. Every figure it cites must appear on the page it cites, the estimate must lie within them, and nothing changes until you accept it. Value changes are recorded as Transfer entries, so they move net worth but never count as income or spending.
- **Card pictures**: each credit card can show a picture of its front (uploaded on the card's page under **Card picture**; resized, metadata stripped, never fetched from the internet). Without one, a card face in a chosen color shows the card's name, last 4 digits and a simple drawn network mark (Visa, Mastercard, American Express, Discover), with the network guessed from the bank's name for the card when it says so.
- **Statements** can be uploaded as PDFs on any account page (Reconcile statements). The app reads the closing date, new balance and credit limit straight from the PDF's text (no AI), shows them for checking, then records the statement against the ledger and keeps the PDF. Scanned statements have no text, so their figures are typed in. A statement that closed before the account's records in the app begin can't be compared, so it's kept for reference (PDF and credit limit) instead. Recorded statements have a **Remove** button and kept PDFs a **Delete** button.
- **Business** keeps side gigs apart from the household: each has its own clients, numbered PDF invoices, income and costs. **Invoice design** sets the logo, color, style and wording, with a PDF preview, and **Services & products** keeps what you sell and its price to pick from on an invoice. An invoice can have as many lines as it needs, and a client can have several contacts who all get its invoices. Every invoice is listed in the client's documents. **Recurring invoices** are made on a schedule, emailed automatically or left as a draft to check. Connect **PayPal** or **Stripe** (optional, one at a time per business, keys stored encrypted) to put a Pay button on invoices; clients pay on that service's page, and the app asks it what was paid (daily, when you open your invoices, or when you press **Check for payments**), so it needs no public address. PayPal's page can also offer Venmo, cards and bank payment. Add your **Zelle** and **Venmo** details to show them as buttons in the invoice email and PDF (Zelle's shows where to send, because Zelle has no payment link): when a Zelle, Venmo or check deposit for the same amount arrives, the invoice asks you to confirm it. **To bill** collects extra hours and purchases for a client's next invoice, **Renewals** tracks domains, certificates, licenses and warranties, **Profit** shows income and costs by month, type and client with a PDF for a tax preparer, and **Tax set-aside** works out how much of each payment to put aside and when federal estimated payments are due. With a Stripe test key or PayPal's Sandbox, invoices go to your own address and never count as income. Payments are matched to their bank deposits, and income and fees appear under Taxes. `flask --app household invoices` checks payments and sends what is due; `scripts/daily-sync.sh` runs it after the bank sync.
- **Business documents** keep contracts, W-9s, insurance, licenses and project papers for each client or the business itself: PDFs, photos and Office files, with notes, search and filters. They're stored in the database and in encrypted backups, and never read or sent anywhere.
- **Email** (optional) sends reminders and a weekly status through your own mail provider. An admin enters the SMTP server under **Admin → Email** (password stored encrypted; STARTTLS or SSL only) and can send a test. Each person adds their address under **My account** and chooses **Reminders** (bills due in 3 days, budgets over, bank sync problems, cards at 90% of their limit, FSA claims near the deadline; each sent once) and/or the **Weekly status** (it opens with the month's wins, the same as the overview, then the month so far, budgets, bills ahead, debt paid down, cards and balances). Emails go out when `flask --app household notify` runs, daily from cron; the weekly status goes on Mondays. **Email me the status now** on My account sends one immediately.
- **Budgets** set a monthly limit per category, with suggested amounts from the last three months of real spending. Each budget shows spent, remaining, and whether you are ahead of pace for the month. The overview shows the same progress bars.
- **Recurring charges** are detected automatically from the last 13 months: subscriptions, utilities, insurance, loan payments. The page shows the monthly and yearly total, flags price increases, and lists charges that seem to have stopped. **Track as bill** turns one into a bill with the next expected due date.
- **Bills** are marked paid automatically when a payment within 10% of the bill amount posts to the bill's account within a week of the due date; the due date then moves to the next period. **Mark paid** handles payments made another way.
- **Cash flow** compares money in with money out for this month, last month, year to date, the last 12 months or last year. It shows the savings rate ("you kept 35¢ of every $1"), a bar of how each dollar of income was split between spending and savings, monthly income-vs-spending columns, a month-by-month table with a Healthy / OK / Tight / Over status for each month, where income came from, and the biggest spending categories as a share of income. Income is anything categorized **Income**; transfers are ignored, and uncategorized deposits are flagged instead of being guessed at. Paid on the last day of the month? Tick that paycheck at the bottom of the page and it counts toward the month ahead in every month total, while the transaction, reports and taxes keep its real date. The overview shows a six-month version.
- **FSA & HRA** tracks Health FSA, Limited-purpose FSA, Dependent care FSA and HRA accounts, one per plan year, with the election, administrator and claim deadline. Eligible purchases from the plan year are offered with health (or, for dependent care, kids) purchases pre-ticked; choosing the account on **Snap receipt** adds the receipt straight away. Each expense moves from **To submit** to **Submitted** (with a claim number) to **Reimbursed** or **Denied**, and the eligible amount can be lower than the charge. A printable **claim packet** (list plus receipt images, save as PDF) and a CSV are ready for the administrator's site. The Inbox lists claims waiting to be submitted and counts them toward its badge in the last 30 days before the deadline. Reimbursed amounts stop counting as household spending; categorize the reimbursement deposit as **Transfer**.
- **Funds** track money that came from one place, such as a gift, inheritance or bonus, and what it paid for. Pick the deposit it arrived in (it can be categorized **Gift received**), tick the purchases it paid for, and see received, spent and what's left. Fund money, both arriving and spent, stays out of regular spending, budgets, cash flow and the savings planner, so a large gift-funded purchase doesn't distort a normal month; Reports can include it (tagged) with **Include money from funds**, and Cash flow and the monthly summary say how much was paid from funds.
- **Savings** gathers savings, money market, CD, investment and retirement accounts (new account types) with their balances, what was added this month, the six-month average, and a 12-month balance chart. **Goals** have a target, an optional date and a priority; a goal can count the balance of an account (shared accounts fill goals in priority order) or an amount you track yourself, and shows what it needs per month to finish on time. An emergency-fund guide sizes 3 and 6 months of your essential spending and turns either into a goal with one click.
- **Savings planner** answers "how much can we save each month?" from your own last 3, 6 or 12 full months: average income, minus fixed bills and subscriptions (bills plus detected recurring charges), minus everyday spending, minus a cushion for irregular costs (5% of income by default). It compares the result with what you actually moved into savings, splits it across goals by priority, and lets you override any figure or try trimming everyday spending by 5–25%. **Ways to save** lists your biggest regular merchants and categories with what cutting back would add up to; each person's cut-backs are remembered, and the **Both** view adds them together. The Savings page suggests cut-backs on non-essential merchants and says how much sooner each would reach your top goal, and **New goal** is a three-step wizard (what for, how much, where it goes) that shows the monthly amount needed before you save it.
- **Plan ahead** (under Goals) is a what-if for money changes that haven't happened yet, such as a new mortgage, a move, a new job or a new car. It starts from your average month (income and spending over the last 3, 6 or 12 full months), then applies each change from the month it happens: things that **stop** (pick one of your bills or recurring charges, with an optional last partial payment such as prorated rent), **new costs** (monthly, yearly or one-time) and **income changes** (a raise, or a one-time bonus). It shows a typical month now against a month after the changes, a month-by-month table with a running total and what's new each month, months that would come up short, and whether savings goals and the debt plan's extra payment still fit. Numbers that are still moving can be marked as estimates and updated as you learn more; **Copy to compare** makes a second version (a 15-year vs a 30-year loan, say). Nothing here changes your real numbers until you choose **Add to Bills** on a cost.
- **Categories are clickable everywhere** (overview, budgets, inbox, receipts, reports). A click opens every transaction in that category, for the same month when you came from a monthly view or all time otherwise, grouped by merchant, with a CSV download.
- **Work expenses** turns a business trip into an expense report. Name the trip and its dates; the report lists every charge from those dates with travel, dining, fuel and transport pre-ticked so you only untick personal ones. While travelling, pick the trip on the **Snap receipt** page and each receipt is added automatically (the app remembers the trip for your next snap). Each report shows totals by category and which items still need a receipt, and exports as CSV or as a printable page (summary, itemized list and receipt images) that you can save as PDF. Mark it **Submitted**, then **Reimbursed**; reimbursed expenses drop out of household spending, reports and budgets. Categorize the reimbursement deposit as **Transfer**.
- **Taxes** (under Spending) gathers a tax year for whoever does your taxes. Mark a transaction as a **business expense** (with a type such as Supplies or Phone & internet, and a business-use share; business meals count at half), a **home cost** for the home office, **charity**, **medical**, **property tax** or a **tax payment**, from the transaction's page or by searching the year. **Every purchase from this place** marks a merchant automatically, and **Might count** suggests places from categories that often matter (health, donations, utilities, taxes). The **home office** is worked out both ways: simplified ($5 a square foot up to 300) and regular (the office's share of rent or mortgage interest, property tax, insurance, utilities and repairs), with the higher one highlighted; business **mileage** uses the rate you enter for the year. Amounts that aren't bank transactions, such as mortgage interest from Form 1098 or property tax paid at closing, are entered by hand. Charges on a work expense report or claimed from an FSA are left out. **Download CSV** lists every line and total for your preparer. The page gathers numbers; what's deductible is up to you and your preparer.
- **Passkeys**: under **My account → Passkeys**, add a passkey for each phone or computer (adding one within 15 minutes of signing in needs no extra code). Sign-in is then the password plus Face ID, Touch ID or the device PIN, and the admin area unlocks the same way; the authenticator code stays as the backup. Passkeys belong to one web address, `PUBLIC_HOST` (or `PASSKEY_HOST`), and are checked with [py_webauthn](https://github.com/duo-labs/py_webauthn); each challenge works once. Resetting someone's authenticator also removes their passkeys.
- **Admin → People** (admins only) adds and manages logins. Roles: **Admin** (everything, including this page), **Full access** (everything except managing users) and **View only** (can see everything, change nothing). Up to two users are **household members**, who own accounts and get the My accounts / Spouse's accounts views; anyone else (an older child, a bookkeeper) sees the combined household. New users and password resets get a temporary password shown once; at first sign-in the person sets up an authenticator and must choose their own password. Admins can also reset authenticators, deactivate or delete users. Opening the admin area needs a fresh authenticator code and stays unlocked for 15 minutes. You can't change your own role, deactivate yourself, or remove the last active admin. Every change is in the activity log. **My account** (click your name) changes your password and signs out your other devices. **Admin → AI services** sets up receipt reading (see below).
- **Time zone** (Admin → People) sets the household's zone: what counts as today, when a month starts, and every time shown in the app and emails. Times are stored in UTC and shown in this zone. It defaults to the `TZ` in compose.yaml (Pacific).
- **Pay off debt** compares three ways to pay off cards and loans: **Avalanche** (highest interest rate first), **Snowball** (smallest balance first) and **Promo-first** (clears each 0% "no interest if paid in full" promo before it ends, then highest rate first), plus paying only the minimums. The app works each plan out month by month in whole cents from your balances, interest rates and minimum payments: debt-free date, total interest, payoff order, this month's payment to each debt, and any promo a plan would leave unpaid. Interest rates, minimum payments, due dates and promo balances are read from uploaded statement PDFs (checked before use) or typed in. Mortgages and auto loans start outside the plan. The extra-payment suggestion comes from the last three months of income and spending. Optionally the AI explains the plans in plain words; it only gets the computed figures, and an explanation with any number that isn't in them is thrown away. The weekly status email shows the plan, and a reminder goes out 45 days before a promo ends.
- **Retirement** (Goals → Retirement) totals retirement accounts per person, plus any investment accounts you tick, with month-end balances for the past year and what went in this year against a yearly limit you enter. Each of you can add a plan (birth year, retirement age, monthly contributions, employer match and the yearly return you expect after inflation) for a projection in today's dollars, including what an extra $100 a month adds. Every assumption is yours; it's an estimate, not advice.
- **Projects** (replaces the home purchase planner) track home improvements, repairs and other household projects: kind, status (idea → planned → in progress → done), budget, the asset it's for, and the purchases that paid for it (ticked from your transactions; they still count as normal spending). **Will it add value?** searches public sources for that kind of project in your city and state (never the street address) and the AI reports typical cost, resale value added and percent recouped; every figure must appear on the page it cites. When a project is done, one click adds its value to the asset. Any transaction can be tagged with a project from its detail page, and the project's search looks through every account and date for purchases that belong to it.
- **Admin → Backups** makes a compressed backup of everything (accounts, transactions, receipts, statement PDFs, people and settings) locked with a backup password you set there. Only a public key derived from the password is stored, so the server can lock nightly backups but can't open them. Download a backup to keep off the server, or restore one from your home network: the app opens it with the password, shows what's in it, asks for your sign-in password and authenticator code, backs up the current data first, then replaces everything. See [Encrypted backups and recovery](#encrypted-backups-and-recovery).
- **Amazon orders** and **Activity** work as before. The old /planner address redirects to Projects.

- **Tone**: the app is meant to encourage saving, not to shame anyone about debt. Pages and emails lead with what's going right; amounts owed, over budget or running short are shown in a calm amber rather than red (red is kept for errors and delete buttons), card and loan balances aren't highlighted at all, and accounts list what you have before what's owed.

## Architecture

Caddy terminates HTTPS on the VM’s private LAN IP. It forwards requests to a small server-rendered Flask app in Gunicorn, which accesses PostgreSQL 16 over a private Compose network. PostgreSQL and the app publish no host ports. The web container also joins an outbound-only `egress` network so it can reach SimpleFIN and, if enabled, the Claude API. Nothing listens on that network. Receipt images are stored in PostgreSQL, so the encrypted backups include them. The web process connects as the household database owner with no PostgreSQL superuser privileges. The deployment uses one database and two web workers, with no cache service or queue. The target VM is 2 vCPU, 4 GB RAM, and a 64 GB disk. Browser assets are served locally. Receipt photos are downscaled, re-encoded and stripped of metadata (including GPS location) before they are stored.

Passwords use salted PBKDF2. Every sign-in requires a second step: a passkey, or a TOTP authenticator code (always set up, as the backup). Enrollment uses a locally generated QR code, and PostgreSQL stores the authenticator seed encrypted by a separate deployment key. The app rejects replayed codes, rate-limits password and MFA attempts, checks CSRF tokens on writes, and expires authenticated sessions after eight hours. Admins manage users, temporary passwords and authenticator resets in the app; each change revokes the affected user’s sessions and is logged. The VM console remains the recovery path: `set-user` (re)creates a household member as an admin, `set-admin` creates or restores any admin, and `reset-mfa` takes a slot number or username. VM and backup access are managed through your Proxmox and Ubuntu accounts.

## Connect your banks

1. Sign up at [beta-bridge.simplefin.org](https://beta-bridge.simplefin.org) and connect each institution there. Your bank passwords go to SimpleFIN and its partner MX, never to this app.
2. In SimpleFIN choose **New app connection** and copy the setup token.
3. In Household Finance open **Banks**, paste the token and choose **Connect**. The token is exchanged once for an access key that is stored encrypted with `MFA_KEY`.
4. For each bank account pick an existing ledger account or **Create a new account** (choose its type and owner), pick how much history to import, and choose **Save links and sync**. New accounts get an opening balance calculated so the ledger matches the bank's current balance.
5. Schedule a daily sync from the VM account that manages Docker with `crontab -e` (the VM clock is UTC, so this is 9 AM Pacific, 10 AM in summer; SimpleFIN refreshes from the banks about once a day, so syncing after its refresh gets the newest data). It does the same as **Sync now** for every connection and logs to `backups/sync.log`; a failed sync also shows up in the Inbox.

   ```bash
   7 17 * * * /opt/stacks/household-finance/scripts/daily-sync.sh >> /opt/stacks/household-finance/backups/sync.log 2>&1
   ```

The Banks page shows each linked account's type and owner, and **Save links and sync** applies changes to them. If the same card arrives through two institutions (for example an Amazon card that also appears under Synchrony), the page flags both copies; set one to **Don't sync**. An account that was created by mistake and has no transactions, bills or goals can be deleted with the **Delete account** button at the top of its page. Unlinked accounts the bank stops reporting (for example after removing them on SimpleFIN) drop off the Banks page on the next sync.

Each sync re-reads the last 10 days so late-posting transactions are caught, and skips anything already imported. Pending transactions are never recorded until they post, so balances, reports and budgets only use posted money. Each sync does keep the bank's latest pending items and its available balance for display: the account page lists them under **Pending at the bank** and shows the bank's available figure next to the recorded balance, and the Accounts and Overview lists show it under each balance. Credit cards show their remaining credit ("credit available") and pending count instead; loans show their pending total. Some issuers (Synchrony) don't report available credit; enter the card's **Credit limit** under **Edit account details** and the app works it out as limit minus what's owed and pending. If an institution isn't supported by SimpleFIN, download its OFX/QFX file and import it on the account page. To stop syncing, choose **Disconnect** and also revoke the app connection on the SimpleFIN website.

## Receipts and AI

Set up receipt reading under **Admin → AI services**. Add any of these; they're tried in the order you choose, and if one fails or is unreachable the next one is used:

| Service | Setup | Notes |
| --- | --- | --- |
| **Your own AI server (Ollama)** | Install [Ollama](https://ollama.com) on a machine on your network, run `ollama pull qwen2.5vl:7b`, set `OLLAMA_HOST=0.0.0.0` so it listens on the network, then add its address (for example `http://192.168.1.50:11434`) | Receipt photos never leave your network. Needs a vision model. A graphics card or Apple Silicon Mac answers in seconds; CPU-only can take a minute or more. If Ollama runs on this VM itself, use `http://host.docker.internal:11434`. Photos only. |
| **Claude (Anthropic cloud)** | Paste an Anthropic API key | Most accurate on crumpled, faded or angled receipts, and reads PDFs. Images are sent to Anthropic's API, typically a few cents per receipt. |
| **Tesseract** | Built into the Docker image | Always tried last. Runs on the VM; fine for clean receipts. |

The first enabled service also helps in two other places:

- **Category suggestions.** After each import or bank sync, descriptions that no rule recognizes are sent to the AI in one batch. The Inbox then shows a cleaned-up merchant name ("SQ *BLUE BOTTLE COF" → "Blue Bottle Coffee") with the suggested category pre-selected and marked **AI**. Tap Save, change it, or use **Accept all suggestions**. Your own rules and the built-in keywords always run first.
- **FSA/HRA eligibility.** When a receipt with line items goes onto an FSA or HRA account, the AI marks each item eligible or not for that account type (for example ibuprofen and bandages yes, shampoo and candy no) and sets the eligible amount, including a proportional share of tax. **Check receipts for eligible items** does the same for claims added earlier. Review the list before submitting.

- **Ask** (top of the overview, or **Ask** in the menu) answers plain-English questions such as "How much did we spend eating out this summer?", "Costco this year", "Groceries this month vs last month", "Biggest purchases in the last 90 days" or "How much has Sam spent on gas in Q3?". The AI only turns the question into filters (dates, categories, store, account, whose accounts); every amount is computed from the ledger, the page shows how the question was read, and **Open in Reports** lists exactly the transactions counted. Reports also gained a **Description contains** search that knows common bank spellings (AMZN for Amazon, WM Supercenter for Walmart).

- **Monthly summary** at the top of the overview: a few sentences on the month so far (spending against the same days last month, the biggest category, anything that jumped, budgets over, price increases, FSA claims waiting, income left after spending). The plain version is built straight from your numbers and always shown. **Write it up** asks the AI to rewrite those same facts more naturally; the result is rejected unless every number in it appears in the facts, it's withdrawn as soon as new transactions change the figures, and **The figures** shows exactly what it was given. `flask --app household summarize` writes it from cron if you want it fresh each morning.

Requests to Ollama turn off the model's "thinking" pass, which made answers several times faster with the same results. Every answer also has a length limit sized to the task (400 tokens for a question, about 3,000 for a receipt), so a model that starts looping is cut off within seconds instead of keeping the GPU busy for minutes; a cut-off answer is treated as no answer. If the AI is unreachable, imports and claims carry on without suggestions.

Each service has a **Test** button that checks the connection and that the model is installed. API keys and tokens are stored encrypted with `MFA_KEY` and never displayed again. If no services are set up in the admin area, `ANTHROPIC_API_KEY` or `OLLAMA_URL` in `.env` are used instead. If nothing can read a receipt, the photo is stored and you type the details.

A receipt that is read with a total and a date is catalogued immediately. If anything is missing it is marked **Needs review** and the Inbox shows it. Use **Paid with cash** on a receipt to add it to a cash or other unsynced account.

## Install the phone app

The site is a Progressive Web App. Install it on each phone after the Caddy root certificate is trusted on that phone (step 4 below):

- **iPhone/iPad:** open the HTTPS address in Safari, tap **Share → Add to Home Screen**.
- **Android:** open it in Chrome, tap **⋮ → Install app** (or **Add to Home screen**).

Launch it from the home screen and tap **Snap receipt**. Long-press the icon for a **Snap receipt** shortcut on Android. The app only works while the phone can reach the VM, on home Wi-Fi or over WireGuard. Each sign-in still requires the password and authenticator code and lasts eight hours.

## Deploy on the VM

### If Docker and Dockge are already installed

Copy the entire project into a `household-finance` directory inside Dockge’s configured stacks directory (normally `/opt/stacks/household-finance`). The stack needs the source files, Dockerfile, Caddyfile and database initialization script next to `compose.yaml`. Generate `.env` and start the services from that directory using step 3 below. In Dockge, use **Scan Stacks Folder** to pick up the stack. Keep the same directory and stack name for future updates so Compose finds the existing database and certificate volumes. See the [Dockge instructions for existing stacks](https://github.com/louislam/dockge#can-i-manage-existing-stacks).

### First startup

1. If needed, install Docker Engine and the Compose plugin using the [official Ubuntu instructions](https://docs.docker.com/engine/install/ubuntu/). Install the age utility with `sudo apt install age`. Copy this project folder to the VM if you haven’t already.
2. Choose a private DNS name, such as `finance.home.arpa`. If you plan to use the name, resolve it to the VM’s static LAN IP on your household devices. You can also open the LAN IP directly without DNS. Caddy redirects HTTP on port 80 to HTTPS on port 443 for both addresses. Keep inbound access on the private LAN or WireGuard. For WireGuard clients, provide a route to the VM LAN IP. Avoid public port forwarding. Docker publishes ports directly, so enforce any extra network restrictions in Proxmox or with Docker-aware firewall rules.
3. From the project directory, generate credentials and start the services. Substitute your actual private IP and name.

   ```bash
   ./scripts/setup-env.sh finance.home.arpa 192.168.1.40
   docker compose config --quiet
   docker compose up -d --build --wait
   docker compose ps
   ```

4. Export Caddy’s public root certificate and trust it on both spouses’ devices. Copy it over a trusted channel such as SSH and verify the fingerprint on the VM before installing it. On iOS or iPadOS, enable full trust for the certificate after installing the profile. Preserve the `caddy_data` volume to keep that trust working across rebuilds.

   ```bash
   docker compose cp proxy:/data/caddy/pki/authorities/local/root.crt ./household-root.crt
   openssl x509 -in household-root.crt -noout -sha256 -fingerprint
   curl --fail --cacert household-root.crt https://192.168.1.40/health
   ```

5. Create both logins using separate password-manager-generated passwords. The CLI prompts for each password. Each spouse signs in at the private HTTPS URL and scans their own QR code.

   ```bash
   docker compose exec web flask --app household set-user 1 alex "Alex"
   docker compose exec web flask --app household set-user 2 sam "Sam"
   ```

   Run the same `set-user` command for an existing slot to reset its password. Use `docker compose exec web flask --app household reset-mfa 1` after verifying the relevant spouse’s identity if their authenticator is lost. That spouse signs in and enrolls again.

6. Start with the two sample CSVs in [examples](examples/). Create a sample checking account with an opening date of 2025-01-01 and a zero balance. Import `statement.csv` with `Transaction ID` as the ID header, then reconcile against **$2,842.72** on 2025-01-31. Confirm both spouses can see the account. Use a disposable installation for sample data if you want your production ledger to start empty. Complete a backup and restore check before importing real records.

## Behind a reverse proxy

To reach the app at a public name through a reverse proxy such as Nginx Proxy Manager, add two lines to `.env` and run `docker compose up -d`:

```bash
PUBLIC_HOST=finance.example.com
PROXY_IP=192.168.1.40
```

`PROXY_IP` is the reverse proxy's address. The public name is accepted only from that address; any other machine using it gets a 403. The proxy should forward to `https://<VM IP>:443` (the proxy doesn't need to verify the app's internal certificate) and handle the public Let's Encrypt certificate. Visitors' real addresses are passed through for login rate limiting. Logins are also limited per username, so guesses from many addresses still stop.

Exposing the app to the internet is a step beyond the LAN/WireGuard design: every account needs a strong password and an authenticator, and the proxy's access lists or a VPN can narrow who reaches it at all.

## Use the ledger

Set each account’s opening balance at the close of a specific statement date, then import transactions from the following day onward. For an older CSV, choose an opening date and balance before the first transaction you plan to include.

- Enter assets as positive balances and amounts owed as negative balances. Use negative amounts for spending and positive amounts for inflows or credit-card payments. CSV import can reverse an export’s signs or map separate unsigned debit and credit columns. Review a small file first and reconcile against your institution statement.
- Map date, description, amount, and optional stable transaction ID headers by their exact names. CSV must be comma-separated UTF-8 with a header, at most 2 MB and 10,000 rows, with ISO or US dates. Use one consistent import format per account. With IDs, repeated IDs are skipped and conflicting reuse rejects the whole file. Without IDs, matching dates, normalized descriptions, amounts, and occurrence counts are used. Overlapping exports containing distinct identical transactions can be ambiguous. Prefer stable IDs or use nonoverlapping statement periods and reconcile afterward.
- Categorize both legs of internal transfers and card payments as **Transfer** to exclude them from spending and cash flow. For mortgage principal or other debts with one combined payment, split principal and interest manually when needed to avoid treating principal repayment as an expense. The opening balance plus signed entries drives the recorded balance. Statement reconciliation checks that running balance without silently changing it.
- To correct a bad transaction, exclude it from the ledger and record a corrected manual entry. Excluded entries stay visible and can be restored. Repeat imports will continue to recognize the original row. Keep an audit trail of changes through the Activity page.
- Map an Amazon CSV using a unique order ID or a stable ID for each order line. Include refunds as negative order totals when available. Import Amazon cards and financing separately as accounts using the lender’s exports.

## Encrypted backups and recovery

Backups are made by the app and locked with a **backup password** set in **Admin → Backups**. The password is never stored: it is stretched with scrypt into a key pair and only the public half is kept, so the server (and the nightly job) can lock backups but nothing on it can open them. Each `.hfbackup` file holds every table, including receipt photos, statement PDFs, people and settings, compressed and encrypted (X25519 + ChaCha20-Poly1305). **If the password is lost, the backups can't be opened.** Changing it only affects new backups; older ones still need the password they were made with.

In **Admin → Backups** you can back up now, download any backup to keep off the server, and restore. A restore shows what the backup contains and asks for your sign-in password and an authenticator code. It saves the current data as a backup first, replaces everything in one transaction, and signs everyone out. For safety, restoring only works from the home network, not through `PUBLIC_HOST`.

Backups live in the `app_backups` Docker volume. For nightly backups with 30-day retention, schedule `scripts/daily-backup.sh` from cron (see the comment at the top of the script; the VM clock is UTC, so `30 10 * * *` is 2:30 AM Pacific). It logs to `backups/backup.log`. `scripts/deploy.sh` makes a backup before each update. Manual backups are kept until you delete them.

Keep a copy of `.env` somewhere safe as well. Its `MFA_KEY` encrypts authenticator enrollments and stored service passwords (bank connection, email, AI keys); after restoring onto a new server with a different key, people must re-enroll their authenticator and those passwords must be entered again. Protect Proxmox snapshots and the live VM disk too, since the database is readable by VM administrators.

To recover onto a **fresh deployment**, restore the original `.env`, start the stack, copy the backup into the container and restore it from the command line (it asks for the backup password and shows what it contains before replacing anything):

```bash
docker compose up -d --build --wait
docker compose cp /path/to/household-....hfbackup web:/backups/
docker compose exec -it web flask --app household restore /backups/household-....hfbackup
```

Verify HTTPS, sign-ins and MFA, ledger balances, and statement records before relying on the recovered deployment. Preserve Compose volumes when stopping or rebuilding the stack. Older `.dump.age` backups from before Admin → Backups can still be restored with `pg_restore` and the age key (`scripts/restore-check.sh` tests one).

## Run tests and a local copy

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
```

To click around locally without Docker, run `.venv/bin/python scripts/dev.py` and open http://localhost:5050. It uses a throwaway SQLite database in `dev/` and creates a `demo` login whose password is in `dev/settings.json`. Never use it for real data.

Tests default to isolated temporary SQLite files for fast checks. To exercise PostgreSQL, set `HOUSEHOLD_TEST_POSTGRES` to a connection string for a disposable PostgreSQL server or test database with permission to create schemas. Each test creates and drops its own schema. No institution credentials or real data are used by the tests.

## License

[MIT](LICENSE): use it, change it and share it, with the copyright notice kept. It comes with no warranty; it handles financial data, so review it and secure your own server before trusting it with yours.
