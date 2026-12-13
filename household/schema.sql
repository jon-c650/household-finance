CREATE TABLE IF NOT EXISTS spouse (
    slot INTEGER PRIMARY KEY CHECK (slot IN (1,2)),
    username TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    password TEXT NOT NULL,
    secret TEXT,
    last_step BIGINT NOT NULL DEFAULT -1,
    version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS throttle (
    identity TEXT PRIMARY KEY,
    bucket BIGINT NOT NULL,
    attempts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS account (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    institution TEXT NOT NULL,
    kind TEXT NOT NULL,
    owner INTEGER NOT NULL CHECK (owner IN (0,1,2)),
    opening BIGINT NOT NULL,
    opened TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entry (
    id TEXT PRIMARY KEY,
    account TEXT NOT NULL REFERENCES account(id),
    posted TEXT NOT NULL,
    memo TEXT NOT NULL,
    amount BIGINT NOT NULL,
    category TEXT NOT NULL,
    UNIQUE (account, id)
);
CREATE INDEX IF NOT EXISTS account_posted ON entry(account, posted);
CREATE TABLE IF NOT EXISTS audit (
    id TEXT PRIMARY KEY,
    happened TEXT NOT NULL,
    actor TEXT NOT NULL,
    account TEXT REFERENCES account(id),
    action TEXT NOT NULL,
    detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_account_action ON audit(account, action, happened);
CREATE TABLE IF NOT EXISTS statement (
    account TEXT NOT NULL REFERENCES account(id),
    ending TEXT NOT NULL,
    observed BIGINT NOT NULL,
    PRIMARY KEY (account, ending)
);
CREATE TABLE IF NOT EXISTS bill (
    id TEXT PRIMARY KEY,
    account TEXT NOT NULL REFERENCES account(id),
    name TEXT NOT NULL,
    amount BIGINT NOT NULL CHECK (amount > 0),
    due TEXT NOT NULL,
    cadence TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS shopping (
    id TEXT PRIMARY KEY,
    ordered TEXT NOT NULL,
    amount BIGINT NOT NULL,
    memo TEXT NOT NULL,
    owner INTEGER NOT NULL CHECK (owner IN (0,1,2))
);
CREATE TABLE IF NOT EXISTS plan (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    price BIGINT NOT NULL,
    down BIGINT NOT NULL,
    rate TEXT NOT NULL,
    years INTEGER NOT NULL,
    closing BIGINT NOT NULL,
    extras BIGINT NOT NULL,
    income BIGINT NOT NULL,
    debts BIGINT NOT NULL,
    savings BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS bill_anchor (
    bill TEXT PRIMARY KEY REFERENCES bill(id),
    day INTEGER NOT NULL CHECK (day BETWEEN 1 AND 31)
);
CREATE TABLE IF NOT EXISTS excluded_entry (
    entry TEXT PRIMARY KEY REFERENCES entry(id)
);
CREATE TABLE IF NOT EXISTS receipt (
    id TEXT PRIMARY KEY,
    uploaded TEXT NOT NULL,
    actor TEXT NOT NULL,
    owner INTEGER NOT NULL CHECK (owner IN (0,1,2)),
    filename TEXT NOT NULL,
    mime TEXT NOT NULL,
    merchant TEXT NOT NULL DEFAULT '',
    purchased TEXT,
    total BIGINT,
    tax BIGINT,
    category TEXT NOT NULL DEFAULT 'Uncategorized',
    payment TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    items TEXT NOT NULL DEFAULT '[]',
    ocr_text TEXT NOT NULL DEFAULT '',
    engine TEXT NOT NULL DEFAULT 'Manual',
    status TEXT NOT NULL DEFAULT 'review' CHECK (status IN ('review','confirmed')),
    entry TEXT UNIQUE REFERENCES entry(id)
);
CREATE INDEX IF NOT EXISTS receipt_purchased ON receipt(purchased);
CREATE TABLE IF NOT EXISTS receipt_file (
    receipt TEXT PRIMARY KEY REFERENCES receipt(id) ON DELETE CASCADE,
    content BYTEA NOT NULL
);
CREATE TABLE IF NOT EXISTS category_rule (
    id TEXT PRIMARY KEY,
    pattern TEXT UNIQUE NOT NULL,
    category TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bank_connection (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    label TEXT NOT NULL,
    secret TEXT NOT NULL,
    created TEXT NOT NULL,
    last_sync TEXT,
    last_status TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS bank_link (
    connection TEXT NOT NULL REFERENCES bank_connection(id) ON DELETE CASCADE,
    remote TEXT NOT NULL,
    remote_name TEXT NOT NULL,
    remote_org TEXT NOT NULL,
    account TEXT REFERENCES account(id),
    balance BIGINT,
    balance_date TEXT,
    PRIMARY KEY (connection, remote)
);
CREATE TABLE IF NOT EXISTS budget (
    category TEXT PRIMARY KEY,
    amount BIGINT NOT NULL CHECK (amount > 0)
);
CREATE TABLE IF NOT EXISTS recurring_state (
    key TEXT PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN ('tracked','dismissed')),
    bill TEXT REFERENCES bill(id),
    updated TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dismissal (
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    created TEXT NOT NULL,
    PRIMARY KEY (kind, key)
);
CREATE TABLE IF NOT EXISTS bill_payment (
    entry TEXT PRIMARY KEY REFERENCES entry(id),
    bill TEXT NOT NULL REFERENCES bill(id),
    due TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS expense_report (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    starts TEXT NOT NULL,
    ends TEXT NOT NULL,
    purpose TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','submitted','reimbursed')),
    created TEXT NOT NULL,
    updated TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS expense_item (
    kind TEXT NOT NULL CHECK (kind IN ('entry','receipt')),
    ref TEXT NOT NULL,
    report TEXT NOT NULL REFERENCES expense_report(id) ON DELETE CASCADE,
    note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (kind, ref)
);
CREATE INDEX IF NOT EXISTS expense_item_report ON expense_item(report);
CREATE TABLE IF NOT EXISTS savings_goal (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    target BIGINT NOT NULL CHECK (target > 0),
    target_date TEXT,
    account TEXT REFERENCES account(id),
    saved BIGINT NOT NULL DEFAULT 0,
    priority INTEGER NOT NULL DEFAULT 1,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS app_user (
    id TEXT PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    password TEXT NOT NULL,
    secret TEXT,
    last_step BIGINT NOT NULL DEFAULT -1,
    version INTEGER NOT NULL DEFAULT 1,
    role TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('admin','member','viewer')),
    slot INTEGER UNIQUE CHECK (slot IN (1,2)),
    active INTEGER NOT NULL DEFAULT 1,
    must_change INTEGER NOT NULL DEFAULT 0,
    created TEXT NOT NULL,
    last_login TEXT
);
CREATE TABLE IF NOT EXISTS ai_service (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('ollama','claude')),
    name TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL,
    secret TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    priority INTEGER NOT NULL DEFAULT 1,
    last_status TEXT NOT NULL DEFAULT '',
    last_checked TEXT,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS benefit_account (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    owner INTEGER NOT NULL DEFAULT 0,
    starts TEXT NOT NULL,
    ends TEXT NOT NULL,
    deadline TEXT,
    election BIGINT NOT NULL DEFAULT 0,
    provider TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS benefit_item (
    id TEXT PRIMARY KEY,
    account TEXT NOT NULL REFERENCES benefit_account(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('entry','receipt')),
    ref TEXT NOT NULL,
    amount BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'to_submit' CHECK (status IN ('to_submit','submitted','reimbursed','denied')),
    claim_ref TEXT NOT NULL DEFAULT '',
    submitted TEXT,
    reimbursed TEXT,
    created TEXT NOT NULL,
    UNIQUE (kind, ref)
);
CREATE INDEX IF NOT EXISTS benefit_item_account ON benefit_item(account);
CREATE TABLE IF NOT EXISTS category_suggestion (
    memo TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    merchant TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS benefit_eligibility (
    item TEXT PRIMARY KEY REFERENCES benefit_item(id) ON DELETE CASCADE,
    detail TEXT NOT NULL,
    eligible BIGINT,
    source TEXT NOT NULL,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS summary_cache (
    key TEXT PRIMARY KEY,
    digest TEXT NOT NULL,
    text TEXT NOT NULL,
    source TEXT NOT NULL,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fund (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    extra BIGINT NOT NULL DEFAULT 0,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fund_item (
    entry TEXT PRIMARY KEY REFERENCES entry(id),
    fund TEXT NOT NULL REFERENCES fund(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('source','spend'))
);
CREATE INDEX IF NOT EXISTS fund_item_fund ON fund_item(fund);
CREATE TABLE IF NOT EXISTS bank_available (
    account TEXT PRIMARY KEY REFERENCES account(id),
    available BIGINT,
    pending_total BIGINT NOT NULL DEFAULT 0,
    pending_count INTEGER NOT NULL DEFAULT 0,
    as_of TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_entry (
    account TEXT NOT NULL REFERENCES account(id),
    id TEXT NOT NULL,
    seen TEXT,
    memo TEXT NOT NULL,
    amount BIGINT NOT NULL,
    PRIMARY KEY (account, id)
);
CREATE TABLE IF NOT EXISTS credit_limit (
    account TEXT PRIMARY KEY REFERENCES account(id),
    amount BIGINT NOT NULL CHECK (amount >= 0)
);
CREATE TABLE IF NOT EXISTS statement_file (
    id TEXT PRIMARY KEY,
    account TEXT NOT NULL REFERENCES account(id),
    uploaded TEXT NOT NULL,
    actor TEXT NOT NULL,
    filename TEXT NOT NULL,
    content BYTEA NOT NULL,
    ending TEXT,
    closing BIGINT,
    credit_limit BIGINT,
    status TEXT NOT NULL DEFAULT 'review' CHECK (status IN ('review','recorded'))
);
CREATE INDEX IF NOT EXISTS statement_file_account ON statement_file(account);
CREATE TABLE IF NOT EXISTS mail_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    host TEXT NOT NULL,
    port INTEGER NOT NULL,
    security TEXT NOT NULL CHECK (security IN ('starttls','ssl')),
    username TEXT NOT NULL DEFAULT '',
    secret TEXT,
    sender TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_status TEXT NOT NULL DEFAULT '',
    last_checked TEXT
);
CREATE TABLE IF NOT EXISTS mail_preference (
    user_id TEXT PRIMARY KEY REFERENCES app_user(id) ON DELETE CASCADE,
    email TEXT NOT NULL,
    reminders INTEGER NOT NULL DEFAULT 1,
    weekly INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS mail_log (
    user_id TEXT NOT NULL,
    item TEXT NOT NULL,
    sent TEXT NOT NULL,
    PRIMARY KEY (user_id, item)
);
CREATE TABLE IF NOT EXISTS card_style (
    account TEXT PRIMARY KEY REFERENCES account(id),
    color TEXT NOT NULL DEFAULT 'navy',
    network TEXT NOT NULL DEFAULT '',
    last4 TEXT NOT NULL DEFAULT '',
    mime TEXT,
    content BYTEA,
    updated TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS asset_detail (
    account TEXT PRIMARY KEY REFERENCES account(id),
    description TEXT NOT NULL DEFAULT '',
    loan TEXT REFERENCES account(id),
    purchase_price BIGINT,
    purchase_date TEXT,
    updated TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS asset_estimate (
    id TEXT PRIMARY KEY,
    account TEXT NOT NULL REFERENCES account(id),
    requested TEXT NOT NULL,
    actor TEXT NOT NULL,
    value BIGINT NOT NULL,
    low BIGINT NOT NULL,
    high BIGINT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    sources TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'review' CHECK (status IN ('review','accepted','dismissed'))
);
CREATE INDEX IF NOT EXISTS asset_estimate_account ON asset_estimate(account);
CREATE TABLE IF NOT EXISTS search_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    url TEXT NOT NULL,
    last_status TEXT NOT NULL DEFAULT '',
    last_checked TEXT
);
CREATE TABLE IF NOT EXISTS search_credential (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    username TEXT NOT NULL,
    secret TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('improvement','repair','other')),
    status TEXT NOT NULL CHECK (status IN ('idea','planned','active','done')),
    asset TEXT REFERENCES account(id),
    budget BIGINT,
    notes TEXT NOT NULL DEFAULT '',
    value_added BIGINT,
    value_applied INTEGER NOT NULL DEFAULT 0,
    created TEXT NOT NULL,
    finished TEXT
);
CREATE TABLE IF NOT EXISTS project_item (
    entry TEXT PRIMARY KEY REFERENCES entry(id),
    project TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS project_item_project ON project_item(project);
CREATE TABLE IF NOT EXISTS project_advice (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
    requested TEXT NOT NULL,
    actor TEXT NOT NULL,
    cost_low BIGINT,
    cost_high BIGINT,
    value_low BIGINT,
    value_high BIGINT,
    recoup INTEGER,
    summary TEXT NOT NULL DEFAULT '',
    sources TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'review' CHECK (status IN ('review','accepted','dismissed'))
);
-- Pay off debt: each debt's interest rate and minimum payment, from a statement or typed in.
CREATE TABLE IF NOT EXISTS debt_terms (
    account TEXT PRIMARY KEY REFERENCES account(id),
    apr_bp INTEGER,
    minimum BIGINT,
    due_day INTEGER,
    source TEXT NOT NULL DEFAULT 'manual',
    updated TEXT NOT NULL
);
-- A promotional balance (e.g. "no interest if paid in full by ...") that is part of a debt's balance.
CREATE TABLE IF NOT EXISTS debt_promo (
    id TEXT PRIMARY KEY,
    account TEXT NOT NULL REFERENCES account(id),
    balance BIGINT NOT NULL,
    ends TEXT NOT NULL,
    deferred INTEGER NOT NULL DEFAULT 1,
    note TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'manual',
    updated TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS debt_promo_account ON debt_promo(account);
-- Terms read from an uploaded statement, waiting for review with it.
CREATE TABLE IF NOT EXISTS statement_terms (
    file TEXT PRIMARY KEY REFERENCES statement_file(id) ON DELETE CASCADE,
    apr_bp INTEGER,
    minimum BIGINT,
    due TEXT,
    promos TEXT NOT NULL DEFAULT '[]'
);
-- The household's chosen plan: extra paid each month, which plan, which debts are in it.
CREATE TABLE IF NOT EXISTS debt_plan (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    extra BIGINT NOT NULL DEFAULT 0,
    strategy TEXT NOT NULL DEFAULT 'avalanche',
    choices TEXT NOT NULL DEFAULT '{}',
    started TEXT,
    start_total BIGINT,
    updated TEXT NOT NULL
);
-- The AI's plain-words explanation of the current plans, kept until the figures change.
CREATE TABLE IF NOT EXISTS debt_explanation (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    digest TEXT NOT NULL,
    text TEXT NOT NULL,
    source TEXT NOT NULL,
    created TEXT NOT NULL
);
-- A payment out of one account (usually checking) applied to a loan tracked by hand: the entries it
-- added to the loan. ``added`` is 0 when it was linked to a payment already entered on the loan.
CREATE TABLE IF NOT EXISTS entry_link (
    source TEXT PRIMARY KEY,
    account TEXT NOT NULL REFERENCES account(id),
    payment TEXT NOT NULL,
    interest TEXT,
    added INTEGER NOT NULL DEFAULT 1,
    created TEXT NOT NULL
);
-- A promo that covers everything on the card until it ends (like an intro APR on new purchases too):
-- its balance follows what's owed instead of the amount stored with it.
CREATE TABLE IF NOT EXISTS debt_promo_whole (
    promo TEXT PRIMARY KEY REFERENCES debt_promo(id)
);
-- How transfers to a merchant with no matching entry in another account are counted: spending=1 means
-- money that left for an account not in the app (counted as spending), 0 means it isn't spending
-- (savings or investing outside the app, or an account in the app missing the other side).
CREATE TABLE IF NOT EXISTS transfer_rule (
    merchant TEXT PRIMARY KEY,
    spending INTEGER NOT NULL,
    updated TEXT NOT NULL
);
-- Cut-back choices from the savings planner's Ways to save, per person (0 when the household has no named people).
CREATE TABLE IF NOT EXISTS plan_trim (
    who INTEGER NOT NULL,
    category TEXT NOT NULL,
    pct INTEGER NOT NULL CHECK (pct IN (25, 50, 100)),
    updated TEXT NOT NULL,
    PRIMARY KEY (who, category)
);
-- When each Ways to save cut-back was first chosen, and what was spent in that category a month before it
-- (average of the six full months before), so the planner can show how the cut-back is going.
CREATE TABLE IF NOT EXISTS plan_trim_start (
    who INTEGER NOT NULL,
    category TEXT NOT NULL,
    started TEXT NOT NULL,
    baseline BIGINT NOT NULL,
    PRIMARY KEY (who, category)
);
CREATE TABLE IF NOT EXISTS backup_key (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    salt TEXT NOT NULL,
    n INTEGER NOT NULL,
    r INTEGER NOT NULL,
    p INTEGER NOT NULL,
    public TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    created TEXT NOT NULL,
    created_by TEXT NOT NULL
);
-- Plan ahead: a what-if of future money changes (a new mortgage, rent that stops, a bonus), projected
-- month by month from today's averages. Nothing here changes the ledger, bills or reports.
CREATE TABLE IF NOT EXISTS forecast (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    lookback INTEGER NOT NULL DEFAULT 6 CHECK (lookback IN (3, 6, 12)),
    notes TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL,
    created_by TEXT NOT NULL,
    updated TEXT NOT NULL
);
-- kind: cost (new spending), income (more coming in), stop (spending that ends). amount is per
-- occurrence for cost and income, and the monthly amount that goes away for stop. final is what's
-- still paid in a stop's first month (prorated rent). estimate marks a number that's still moving.
CREATE TABLE IF NOT EXISTS forecast_item (
    id TEXT PRIMARY KEY,
    forecast TEXT NOT NULL REFERENCES forecast(id),
    kind TEXT NOT NULL CHECK (kind IN ('cost', 'income', 'stop')),
    name TEXT NOT NULL,
    amount BIGINT NOT NULL CHECK (amount >= 0),
    every TEXT NOT NULL CHECK (every IN ('month', 'year', 'once')),
    starts TEXT NOT NULL,
    ends TEXT,
    final BIGINT,
    estimate INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    bill TEXT,
    updated TEXT NOT NULL
);
-- Taxes: transactions marked as tax-related (a business expense, a home cost for the home office,
-- charity, medical, property tax or a tax payment). kind 'none' means looked at and not tax-related.
-- share is the business-use percent (a phone used half for work is 50).
CREATE TABLE IF NOT EXISTS tax_mark (
    entry TEXT PRIMARY KEY REFERENCES entry(id),
    kind TEXT NOT NULL CHECK (kind IN ('business', 'home', 'charity', 'medical', 'property_tax', 'tax_paid', 'none')),
    type TEXT NOT NULL DEFAULT '',
    share INTEGER NOT NULL DEFAULT 100 CHECK (share BETWEEN 1 AND 100),
    updated TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT ''
);
-- Marks every purchase from one merchant (merchant_key) the same way, unless a purchase has its own mark.
CREATE TABLE IF NOT EXISTS tax_rule (
    merchant TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('business', 'home', 'charity', 'medical', 'property_tax', 'tax_paid', 'none')),
    type TEXT NOT NULL DEFAULT '',
    share INTEGER NOT NULL DEFAULT 100 CHECK (share BETWEEN 1 AND 100),
    created TEXT NOT NULL
);
-- Home office size and business miles for one tax year. mile_rate is in tenths of a cent (725 = 72.5¢).
CREATE TABLE IF NOT EXISTS tax_year (
    year INTEGER PRIMARY KEY,
    office_sqft INTEGER NOT NULL DEFAULT 0 CHECK (office_sqft >= 0),
    home_sqft INTEGER NOT NULL DEFAULT 0 CHECK (home_sqft >= 0),
    office_months INTEGER NOT NULL DEFAULT 12 CHECK (office_months BETWEEN 1 AND 12),
    miles INTEGER NOT NULL DEFAULT 0 CHECK (miles >= 0),
    mile_rate INTEGER NOT NULL DEFAULT 0 CHECK (mile_rate >= 0),
    notes TEXT NOT NULL DEFAULT '',
    updated TEXT NOT NULL
);
-- Amounts that aren't bank transactions: mortgage interest from the 1098, property tax paid at closing,
-- a cash donation. kind adds mortgage_interest to the tax_mark kinds.
CREATE TABLE IF NOT EXISTS tax_extra (
    id TEXT PRIMARY KEY,
    year INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('business', 'home', 'charity', 'medical', 'property_tax', 'tax_paid', 'mortgage_interest')),
    type TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    amount BIGINT NOT NULL CHECK (amount > 0),
    created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tax_extra_year ON tax_extra(year);
-- Passkeys (WebAuthn): used in place of the authenticator code once a person has added one. id is the
-- credential id and public_key the COSE key, both base64url. The authenticator code stays as the backup.
CREATE TABLE IF NOT EXISTS passkey (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES app_user(id),
    name TEXT NOT NULL,
    public_key TEXT NOT NULL,
    sign_count BIGINT NOT NULL DEFAULT 0,
    transports TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL,
    last_used TEXT
);
-- One-time challenges handed to the browser. Each is deleted when used, so a passkey answer can't be replayed.
CREATE TABLE IF NOT EXISTS passkey_challenge (
    id TEXT PRIMARY KEY,
    challenge TEXT NOT NULL,
    user_id TEXT NOT NULL,
    purpose TEXT NOT NULL,
    created BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS entry_original (
    entry TEXT PRIMARY KEY REFERENCES entry(id),
    memo TEXT NOT NULL,
    updated TEXT NOT NULL,
    updated_by TEXT NOT NULL
);
-- The context window (num_ctx) sent to an Ollama server with every request. Ollama reloads a model whenever a
-- request asks for a different context size than the one loaded, so this should match the server's own setting
-- and other apps using it. No row: Ollama's default.
CREATE TABLE IF NOT EXISTS ai_service_context (
    service TEXT PRIMARY KEY,
    tokens INTEGER NOT NULL
);
-- Household-wide settings, one row each. time_zone: the zone for "today" and every time shown.
-- Subscriptions the household chose to manage: what to keep, what to cancel, trial and renewal dates.
-- match_key links one to a recurring charge (finance.merchant_key, lower case) so cancellations can be checked.
CREATE TABLE IF NOT EXISTS subscription (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    match_key TEXT,
    amount BIGINT NOT NULL CHECK (amount >= 0),
    cadence TEXT NOT NULL CHECK (cadence IN ('Weekly','Every 2 weeks','Monthly','Quarterly','Yearly')),
    owner INTEGER NOT NULL CHECK (owner IN (0,1,2)),
    status TEXT NOT NULL CHECK (status IN ('keep','review','cancel','cancelled')),
    renews TEXT,
    trial_ends TEXT,
    cancel_url TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    cancelled_on TEXT,
    reviewed TEXT NOT NULL,
    created TEXT NOT NULL,
    created_by TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS household_setting (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- A receipt tagged with a project before its bank charge arrives. When they match, the tag moves to the
-- transaction (project_item) and this row goes away.
CREATE TABLE IF NOT EXISTS receipt_project (
    receipt TEXT PRIMARY KEY REFERENCES receipt(id) ON DELETE CASCADE,
    project TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE
);
-- The photo as taken, when the stored one (receipt_file) was cropped and cleaned up automatically.
-- "Use the original photo" puts it back.
CREATE TABLE IF NOT EXISTS receipt_original (
    receipt TEXT PRIMARY KEY REFERENCES receipt(id) ON DELETE CASCADE,
    content BYTEA NOT NULL
);
-- Retirement plan per household member (slot 1 or 2): the assumptions for the projection, all entered
-- by the person. return_bp is the expected yearly return after inflation, in basis points.
CREATE TABLE IF NOT EXISTS retirement_plan (
    slot INTEGER PRIMARY KEY,
    birth_year INTEGER,
    retire_age INTEGER,
    monthly BIGINT NOT NULL DEFAULT 0,
    employer BIGINT NOT NULL DEFAULT 0,
    return_bp INTEGER,
    yearly_limit BIGINT,
    updated TEXT NOT NULL
);
-- Investment accounts that count toward retirement. Retirement accounts always count.
CREATE TABLE IF NOT EXISTS retirement_account (
    account TEXT PRIMARY KEY REFERENCES account(id) ON DELETE CASCADE
);
-- Business: side gigs and self-employment, each with its own clients, invoices and (optional) Stripe account.
-- stripe_secret is encrypted like bank and email secrets. stripe_mode is '', 'test' or 'live'.
CREATE TABLE IF NOT EXISTS business (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    owner INTEGER NOT NULL CHECK (owner IN (0,1,2)),
    email TEXT NOT NULL,
    phone TEXT NOT NULL DEFAULT '',
    address TEXT NOT NULL DEFAULT '',
    prefix TEXT NOT NULL DEFAULT '',
    next_number INTEGER NOT NULL DEFAULT 1001,
    terms_days INTEGER NOT NULL DEFAULT 15,
    pay_note TEXT NOT NULL DEFAULT '',
    remind INTEGER NOT NULL DEFAULT 0,
    stripe_secret TEXT,
    stripe_mode TEXT NOT NULL DEFAULT '',
    stripe_methods TEXT NOT NULL DEFAULT 'both' CHECK (stripe_methods IN ('both','bank','card')),
    stripe_status TEXT NOT NULL DEFAULT '',
    stripe_checked TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS business_client (
    id TEXT PRIMARY KEY,
    business TEXT NOT NULL REFERENCES business(id),
    name TEXT NOT NULL,
    contact TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL,
    address TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    created TEXT NOT NULL
);
-- A retainer or other invoice that repeats. auto 1 emails it on the day, 0 leaves a draft to check first.
CREATE TABLE IF NOT EXISTS invoice_schedule (
    id TEXT PRIMARY KEY,
    business TEXT NOT NULL REFERENCES business(id),
    client TEXT NOT NULL REFERENCES business_client(id),
    description TEXT NOT NULL,
    amount BIGINT NOT NULL CHECK (amount > 0),
    cadence TEXT NOT NULL CHECK (cadence IN ('Monthly','Quarterly','Yearly')),
    next_date TEXT NOT NULL,
    anchor INTEGER NOT NULL,
    auto INTEGER NOT NULL DEFAULT 1,
    active INTEGER NOT NULL DEFAULT 1,
    created TEXT NOT NULL
);
-- bill_to is copied from the client when the invoice is made, so old invoices don't change. test 1 means it was sent
-- with a Stripe test key: it goes to the business's own address and never counts as income.
CREATE TABLE IF NOT EXISTS invoice (
    id TEXT PRIMARY KEY,
    business TEXT NOT NULL REFERENCES business(id),
    client TEXT NOT NULL REFERENCES business_client(id),
    number TEXT NOT NULL,
    issued TEXT NOT NULL,
    due TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft','sending','sent','void')),
    bill_to TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    schedule TEXT,
    schedule_date TEXT,
    auto INTEGER NOT NULL DEFAULT 0,
    test INTEGER NOT NULL DEFAULT 0,
    send_error TEXT NOT NULL DEFAULT '',
    sent_at TEXT,
    created TEXT NOT NULL,
    created_by TEXT NOT NULL,
    UNIQUE (business, number),
    UNIQUE (schedule, schedule_date)
);
-- quantity is in hundredths (1.5 hours is 150).
CREATE TABLE IF NOT EXISTS invoice_line (
    id TEXT PRIMARY KEY,
    invoice TEXT NOT NULL REFERENCES invoice(id),
    position INTEGER NOT NULL,
    description TEXT NOT NULL,
    quantity BIGINT NOT NULL,
    rate BIGINT NOT NULL,
    amount BIGINT NOT NULL
);
-- Pages at Stripe (ids start plink_) or PayPal where an invoice can be paid. state is '', 'processing', 'failed', 'returned' or 'paid'.
CREATE TABLE IF NOT EXISTS invoice_link (
    id TEXT PRIMARY KEY,
    invoice TEXT NOT NULL REFERENCES invoice(id),
    url TEXT NOT NULL,
    amount BIGINT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL
);
-- reference is Stripe's payment id, PayPal's invoice id, or the row's own id for payments entered by hand. entry is the bank deposit.
CREATE TABLE IF NOT EXISTS invoice_payment (
    id TEXT PRIMARY KEY,
    invoice TEXT NOT NULL REFERENCES invoice(id),
    paid_on TEXT NOT NULL,
    amount BIGINT NOT NULL CHECK (amount > 0),
    fee BIGINT,
    method TEXT NOT NULL,
    reference TEXT NOT NULL UNIQUE,
    entry TEXT,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS invoice_email (
    id TEXT PRIMARY KEY,
    invoice TEXT NOT NULL REFERENCES invoice(id),
    kind TEXT NOT NULL CHECK (kind IN ('invoice','reminder')),
    sent_to TEXT NOT NULL,
    sent TEXT NOT NULL
);
-- Bank deposits counted as business income without an invoice here, and which business a merchant's costs belong to.
CREATE TABLE IF NOT EXISTS business_income (
    entry TEXT PRIMARY KEY,
    business TEXT NOT NULL REFERENCES business(id)
);
CREATE TABLE IF NOT EXISTS business_merchant (
    merchant TEXT PRIMARY KEY,
    business TEXT NOT NULL REFERENCES business(id)
);
-- How a business's invoices look. No row: the standard look. logo is a PNG the app made from the uploaded picture.
CREATE TABLE IF NOT EXISTS business_design (
    business TEXT PRIMARY KEY REFERENCES business(id),
    style TEXT NOT NULL CHECK (style IN ('classic','band','simple')),
    accent TEXT NOT NULL,
    title TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    footer TEXT NOT NULL DEFAULT '',
    show_name INTEGER NOT NULL DEFAULT 1,
    show_quantity INTEGER NOT NULL DEFAULT 1,
    logo BYTEA,
    updated TEXT NOT NULL
);
-- Services and products a business sells, to pick from when making an invoice. Invoices keep their own copy.
CREATE TABLE IF NOT EXISTS business_item (
    id TEXT PRIMARY KEY,
    business TEXT NOT NULL REFERENCES business(id),
    kind TEXT NOT NULL CHECK (kind IN ('service','product')),
    name TEXT NOT NULL,
    unit TEXT NOT NULL DEFAULT '',
    price BIGINT NOT NULL CHECK (price > 0),
    active INTEGER NOT NULL DEFAULT 1,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS invoice_line_detail (
    line TEXT PRIMARY KEY REFERENCES invoice_line(id),
    kind TEXT NOT NULL CHECK (kind IN ('service','product')),
    unit TEXT NOT NULL DEFAULT ''
);
-- More people at a client who get its invoices, besides the main address on business_client.
CREATE TABLE IF NOT EXISTS business_contact (
    id TEXT PRIMARY KEY,
    client TEXT NOT NULL REFERENCES business_client(id),
    position INTEGER NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL
);
-- What a retainer bills each time. invoice_schedule keeps the total and a summary. No rows: one line from those.
CREATE TABLE IF NOT EXISTS invoice_schedule_line (
    id TEXT PRIMARY KEY,
    schedule TEXT NOT NULL REFERENCES invoice_schedule(id),
    position INTEGER NOT NULL,
    description TEXT NOT NULL,
    quantity BIGINT NOT NULL,
    rate BIGINT NOT NULL,
    kind TEXT NOT NULL,
    unit TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT ''
);
-- The longer description under a saved item's or an invoice line's name.
CREATE TABLE IF NOT EXISTS business_item_text (
    item TEXT PRIMARY KEY REFERENCES business_item(id),
    detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS invoice_line_text (
    line TEXT PRIMARY KEY REFERENCES invoice_line(id),
    detail TEXT NOT NULL
);
-- The chosen invoice layout. It overrides business_design.style, which only allows the first three.
CREATE TABLE IF NOT EXISTS business_layout (
    business TEXT PRIMARY KEY REFERENCES business(id),
    style TEXT NOT NULL
);
-- The share of business income to put aside for taxes, in hundredths of a percent. A year without a row uses the one before.
CREATE TABLE IF NOT EXISTS business_tax_rate (
    business TEXT NOT NULL REFERENCES business(id),
    year INTEGER NOT NULL,
    rate INTEGER NOT NULL CHECK (rate BETWEEN 0 AND 6000),
    PRIMARY KEY (business, year)
);
-- Money put aside for taxes ('saved') and estimated payments made ('paid', with the quarter it was for).
-- A paid row of 0 means nothing was due that quarter.
CREATE TABLE IF NOT EXISTS business_tax_move (
    id TEXT PRIMARY KEY,
    business TEXT NOT NULL REFERENCES business(id),
    kind TEXT NOT NULL CHECK (kind IN ('saved','paid')),
    year INTEGER NOT NULL,
    quarter INTEGER,
    payee TEXT NOT NULL DEFAULT '',
    moved_on TEXT NOT NULL,
    amount BIGINT NOT NULL CHECK (amount >= 0),
    created TEXT NOT NULL
);
-- Which client a cost or an uninvoiced deposit belongs to. A cost with several clients is split evenly.
-- client_cost is for one purchase and wins over client_cost_merchant, which is for every purchase from a merchant.
CREATE TABLE IF NOT EXISTS client_cost (
    entry TEXT NOT NULL,
    client TEXT NOT NULL REFERENCES business_client(id),
    PRIMARY KEY (entry, client)
);
CREATE TABLE IF NOT EXISTS client_cost_merchant (
    merchant TEXT NOT NULL,
    client TEXT NOT NULL REFERENCES business_client(id),
    PRIMARY KEY (merchant, client)
);
CREATE TABLE IF NOT EXISTS client_income (
    entry TEXT PRIMARY KEY,
    client TEXT NOT NULL REFERENCES business_client(id)
);
-- Work and purchases to bill on a client's next invoice. invoice and line are set once they are on one.
-- entry is the bank purchase it was for, when there is one.
CREATE TABLE IF NOT EXISTS client_extra (
    id TEXT PRIMARY KEY,
    client TEXT NOT NULL REFERENCES business_client(id),
    done_on TEXT NOT NULL,
    description TEXT NOT NULL,
    quantity BIGINT NOT NULL,
    rate BIGINT NOT NULL,
    kind TEXT NOT NULL,
    unit TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    entry TEXT,
    invoice TEXT,
    line TEXT,
    created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS client_extra_line ON client_extra(line);
-- Domains, certificates, licenses and warranties with an end date. months is how long each renewal lasts, 0 for one time.
CREATE TABLE IF NOT EXISTS business_renewal (
    id TEXT PRIMARY KEY,
    business TEXT NOT NULL REFERENCES business(id),
    client TEXT REFERENCES business_client(id),
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    expires TEXT NOT NULL,
    months INTEGER NOT NULL,
    remind_days INTEGER NOT NULL,
    renews_itself INTEGER NOT NULL DEFAULT 0,
    price BIGINT NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    created TEXT NOT NULL
);
-- Papers kept with a home or other asset. found holds the figures read from it (JSON), for a person to check.
CREATE TABLE IF NOT EXISTS asset_document (
    id TEXT PRIMARY KEY,
    account TEXT NOT NULL REFERENCES account(id),
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    filename TEXT NOT NULL,
    mime TEXT NOT NULL,
    size BIGINT NOT NULL,
    uploaded TEXT NOT NULL,
    actor TEXT NOT NULL,
    found TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS asset_document_account ON asset_document(account);
CREATE TABLE IF NOT EXISTS asset_document_file (
    document TEXT PRIMARY KEY REFERENCES asset_document(id) ON DELETE CASCADE,
    content BYTEA NOT NULL
);
-- A home purchase, checked by a person. It waits here until closing day, then is recorded in one step.
CREATE TABLE IF NOT EXISTS asset_purchase (
    account TEXT PRIMARY KEY REFERENCES account(id),
    value BIGINT,
    valued TEXT,
    price BIGINT,
    closing TEXT,
    loan_amount BIGINT,
    lender TEXT,
    rate TEXT,
    payment BIGINT,
    first_payment TEXT,
    status TEXT NOT NULL CHECK (status IN ('waiting','done')),
    updated TEXT NOT NULL
);
-- The rest of a home's monthly payment (property taxes, insurance and mortgage insurance, usually paid through escrow) and the total.
CREATE TABLE IF NOT EXISTS asset_payment (
    account TEXT PRIMARY KEY REFERENCES account(id),
    tax BIGINT,
    insurance BIGINT,
    mortgage_insurance BIGINT,
    total BIGINT,
    updated TEXT NOT NULL
);
-- Papers kept with a business, for one client or for the business itself (client NULL).
CREATE TABLE IF NOT EXISTS business_document (
    id TEXT PRIMARY KEY,
    business TEXT NOT NULL REFERENCES business(id),
    client TEXT REFERENCES business_client(id),
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    filename TEXT NOT NULL,
    mime TEXT NOT NULL,
    size BIGINT NOT NULL,
    uploaded TEXT NOT NULL,
    actor TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS business_document_business ON business_document(business);
CREATE TABLE IF NOT EXISTS business_document_file (
    document TEXT PRIMARY KEY REFERENCES business_document(id) ON DELETE CASCADE,
    content BYTEA NOT NULL
);
-- Where clients can send money directly, shown on invoices. The business table's stripe_ columns are for whichever
-- service makes the Pay button, so for PayPal stripe_secret holds its encrypted client ID and secret.
CREATE TABLE IF NOT EXISTS business_pay_to (
    business TEXT PRIMARY KEY REFERENCES business(id),
    zelle TEXT NOT NULL DEFAULT '',
    zelle_name TEXT NOT NULL DEFAULT '',
    venmo TEXT NOT NULL DEFAULT '',
    updated TEXT NOT NULL
);
-- Paychecks (by account and merchant name) that count toward the next month when they arrive in a month's last days.
-- Only month totals use this. The transactions keep their dates.
CREATE TABLE IF NOT EXISTS pay_ahead (
    account TEXT NOT NULL REFERENCES account(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    PRIMARY KEY (account, source)
);
-- A transaction split across categories, such as one store trip that was part groceries and part household.
-- The parts add up to the transaction's amount and replace its single category in every total.
-- entry.category keeps the biggest part's category for lists that show one category.
CREATE TABLE IF NOT EXISTS entry_split (
    entry TEXT NOT NULL REFERENCES entry(id),
    part INTEGER NOT NULL,
    category TEXT NOT NULL,
    amount BIGINT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (entry, part)
);
-- Budgets whose leftover (or overspending) carries into the next month, counted from the month in since (YYYY-MM).
CREATE TABLE IF NOT EXISTS budget_rollover (
    category TEXT PRIMARY KEY,
    since TEXT NOT NULL
);
-- Tags the household makes up, such as a trip or a project, and the transactions that carry them.
CREATE TABLE IF NOT EXISTS tag (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entry_tag (
    entry TEXT NOT NULL REFERENCES entry(id),
    tag TEXT NOT NULL REFERENCES tag(id),
    PRIMARY KEY (entry, tag)
);
-- A note someone wrote on a transaction, separate from its description.
CREATE TABLE IF NOT EXISTS entry_note (
    entry TEXT PRIMARY KEY REFERENCES entry(id),
    note TEXT NOT NULL,
    updated TEXT NOT NULL,
    updated_by TEXT NOT NULL
);
-- The balance an account's forecast should warn about going below. Without a row the warning is for going below $0.
CREATE TABLE IF NOT EXISTS balance_floor (
    account TEXT PRIMARY KEY REFERENCES account(id),
    floor BIGINT NOT NULL
);
-- Each person's alerts, sent with their reminder email: charges and deposits over an amount (NULL is off), bank fees
-- and interest charges, for the whole household's accounts or only their own and joint ones.
CREATE TABLE IF NOT EXISTS alert_setting (
    user_id TEXT PRIMARY KEY REFERENCES app_user(id) ON DELETE CASCADE,
    large_charge BIGINT,
    large_deposit BIGINT,
    fees INTEGER NOT NULL DEFAULT 0,
    whose TEXT NOT NULL DEFAULT 'all' CHECK (whose IN ('all', 'mine')),
    updated TEXT NOT NULL
);
-- The monthly plan's expected income when someone typed it in, per month (YYYY-MM). Without a row the plan uses the
-- paychecks the app expects.
CREATE TABLE IF NOT EXISTS month_plan (
    month TEXT PRIMARY KEY,
    income BIGINT NOT NULL CHECK (income >= 0),
    updated TEXT NOT NULL,
    updated_by TEXT NOT NULL
);
-- How many days ahead each person's reminder email mentions a bill. Without a row it's 3 days.
CREATE TABLE IF NOT EXISTS reminder_lead (
    user_id TEXT PRIMARY KEY REFERENCES app_user(id) ON DELETE CASCADE,
    days INTEGER NOT NULL CHECK (days BETWEEN 1 AND 14),
    updated TEXT NOT NULL
);
-- A company's website, typed in on Settings → Company logos, for a bill or merchant name (lowercased) the app
-- doesn't recognize. Its logo comes from that site.
CREATE TABLE IF NOT EXISTS payee_site (
    name TEXT PRIMARY KEY,
    domain TEXT NOT NULL,
    updated TEXT NOT NULL
);
-- Logos fetched from each company's own website, as small PNGs for the emails. image is empty when the site
-- offered nothing usable, and the app tries again after a month.
CREATE TABLE IF NOT EXISTS company_logo (
    domain TEXT PRIMARY KEY,
    image BYTEA,
    fetched TEXT NOT NULL
);
