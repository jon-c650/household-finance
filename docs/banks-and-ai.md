# Banks, receipts and AI

## Connect your banks

1. Sign up at [beta-bridge.simplefin.org](https://beta-bridge.simplefin.org) and connect each institution there. Your bank passwords go to SimpleFIN and its partner MX, never to this app.
2. In SimpleFIN choose **New app connection** and copy the setup token.
3. In Household Finance open **Banks**, paste the token and choose **Connect**. The token is exchanged once for an access key that is stored encrypted with `MFA_KEY`.
4. For each bank account pick an existing ledger account or **Create a new account** (choose its type and owner), pick how much history to import, and choose **Save links and sync**. New accounts get an opening balance calculated so the ledger matches the bank's current balance.
5. The installer schedules the daily sync for you. To do it by hand, add it with `crontab -e` from an account that can use Docker (the VM clock is UTC, so this is 9 AM Pacific, 10 AM in summer; SimpleFIN refreshes from the banks about once a day, so syncing after its refresh gets the newest data). It does the same as **Sync now** for every connection and logs to `backups/sync.log`; a failed sync also shows up in the Inbox.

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
