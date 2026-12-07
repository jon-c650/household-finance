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
-- Household-wide settings, one row each. time_zone: the zone for "today" and every time shown.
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
