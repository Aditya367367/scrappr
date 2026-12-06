# Rachayitha

Rachayitha is a Django SaaS app for collecting **publicly visible** posts from LinkedIn, Instagram and X (Twitter). Users get 10 posts free for the lifetime of the account. After that they need a paid plan, which adds a monthly allowance, scheduled scrapes and a REST API.

- **Web:** Django 5.1, HTMX, Alpine.js and Tailwind (server-rendered, no SPA)
- **Jobs:** Celery 5 with Redis. Schedules are stored in Postgres through django-celery-beat.
- **Scraping:** a pluggable `ScraperProvider` with two backends: Apify actors (the default) and Playwright with Crawlee
- **Billing:** Razorpay for India (INR, GST invoices) and Stripe for everyone else (USD), behind one billing interface
- **API:** Django REST Framework with API-key auth. OpenAPI docs are served at `/api/docs/`.

---

## Local setup

You need Python 3.12, PostgreSQL 14+, Redis 6+ and Node 18+ (Node is only used to build the CSS).

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env            # then edit. For local work set:
                                #   DJANGO_SETTINGS_MODULE=config.settings.dev
                                #   DEBUG=True
                                #   SCRAPER_PROVIDER_X=mock (and the same for LinkedIn and Instagram)
createdb rachayitha             # or point DATABASE_URL at an existing database

# Front-end assets: Tailwind build plus vendored HTMX and Alpine
(cd theme && npm install && npm run vendor && npm run build)   # use `npm run watch` while editing templates

python manage.py migrate
ADMIN_EMAIL=you@example.com ADMIN_PASSWORD='choose-one' python manage.py seed_plans
python manage.py runserver
```

In dev, emails print to the console, so you can click the verification link from there.

### Running Celery

```bash
# A single worker that consumes every queue (fine for development)
celery -A config worker -Q default,scrape_free,scrape_paid,scrape_priority -l INFO

# The scheduler: retention, grace-period expiry, the stuck-job reaper and users' scheduled scrapes
celery -A config beat -l INFO --scheduler django_celery_beat.schedulers:DatabaseScheduler

# Monitoring
celery -A config flower --basic_auth=admin:secret
```

To skip running a worker entirely, set `CELERY_TASK_ALWAYS_EAGER=True` and tasks run inline.

**Queues:**

| Queue | Who uses it | Production workers |
|---|---|---|
| `default` | Billing webhooks, emails, retention, job webhooks | `worker` |
| `scrape_free` | Free plan | `worker` (2 slots) |
| `scrape_paid` | Starter and Pro | `worker-paid` (6 slots) |
| `scrape_priority` | Business | `worker-priority` (4 slots), plus `worker-paid` |

Each plan's queue is stored in `Plan.queue` and can be changed in the admin.

### Tests and code quality

```bash
pytest                       # 89 tests. Needs Postgres (the DB user must have CREATEDB); tasks run eagerly.
ruff check apps config tests
black --check apps config tests
mypy apps config
```

The suite covers:

- **Quota:** capping, refunds, billing windows, yearly plans, the grace period, and a threaded test of concurrent reservations
- **Webhooks:** signature checks and idempotency for both providers, plus activation, renewal, failure, cancellation and refund
- **API:** key auth, plan gating, 402/409/403 responses, object isolation, throttling and signed job webhooks
- **End to end:** signup, email verification, a free scrape, hitting the limit, upgrading and scraping again
- **Scraping:** provider mappers, scheduled-run dedupe, retention, XSS escaping and CSV formula-injection protection

---

## Environment variables

Every variable is listed with a comment in [`.env.example`](.env.example). The main ones:

| Variable | Purpose |
|---|---|
| `SECRET_KEY`, `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`, `SITE_URL` | Core Django and production security |
| `DATABASE_URL`, `REDIS_URL`, `CACHE_URL`, `CELERY_BROKER_URL` | Infrastructure |
| `FREE_POST_LIMIT` | Lifetime free posts per person (default 10) |
| `SCRAPER_PROVIDER_{LINKEDIN,INSTAGRAM,X}` | `external` (Apify), `inhouse` (Playwright) or `mock` |
| `APIFY_TOKEN`, `APIFY_ACTOR_*` | The external provider |
| `INHOUSE_PROXY_URLS`, `INHOUSE_MAX_CONCURRENCY`, `INHOUSE_MAX_RETRIES` | The in-house provider |
| `RAZORPAY_KEY_ID/SECRET/WEBHOOK_SECRET`, `RAZORPAY_PLAN_<PLAN>_<MONTHLY/YEARLY>` | Indian billing |
| `STRIPE_SECRET_KEY/WEBHOOK_SECRET`, `STRIPE_PRICE_<PLAN>_<MONTHLY/YEARLY>` | International billing |
| `COMPANY_*`, `GST_RATE_PERCENT` | Details printed on GST invoices |
| `GOOGLE_CLIENT_ID/SECRET` | Google sign-in |
| `SENTRY_DSN`, `LOG_JSON`, `FLOWER_USER/PASSWORD` | Observability |

---

## Architecture notes

### Quota (`apps/billing/quota.py`)
- Every deduction is a `UsageLedger` row. Usage is computed by summing rows: free-tier rows over the account's lifetime, and paid rows inside the current billing window. For yearly plans the window is the current month-long slice of the year.
- `reserve()` locks the user row with `SELECT … FOR UPDATE`, caps the request at what remains and writes a reservation, all in the same transaction that creates the job. When a job finishes, `settle()` shrinks the reservation to `posts_scraped`. **Users are charged only for posts they actually receive.**
- Paid allowances reset only when the provider's webhook confirms a renewal, by moving `current_period_*`.
- Free-tier abuse controls:
  - email verification is mandatory
  - disposable email domains are blocked
  - one free tier per inbox: plus-tags and Gmail dots are normalised, and a hash of the inbox survives account deletion
  - signup is rate-limited per IP

### Job flow (`apps/scraping/services.py` and `tasks.py`)
1. `create_job()` checks AUP acceptance, the input type and the plan's concurrency limit, reserves quota, and enqueues `run_scrape_job` through `transaction.on_commit` on the plan's queue.
2. The task iterates the provider and bulk-inserts posts in batches of 25 (`ignore_conflicts=True`). It updates `posts_scraped` after every batch and stops exactly at the limit.
3. The job ends as `completed`, `partial` or `failed`. Unused quota is released, and the job's webhook and the schedule's summary email are queued.
4. Settings: `soft_time_limit=900`, `time_limit=960`, `acks_late=True` and `max_retries=2`. Only transient provider errors are retried, and a retry resumes from what was already saved. `reap_stuck_jobs` closes jobs whose worker died.

### Billing (`apps/billing/services/`)
- `BillingProvider` is implemented by `RazorpayBilling` and `StripeBilling`. Each one turns verified webhook payloads into provider-agnostic `BillingEvent`s, and `events.apply_event()` updates the `Subscription`.
- The webhook views verify the signature, store a `WebhookEvent` (deduplicated on `event_id`), and process it in a Celery task. Webhook events can be re-run from the admin.
- A failed payment sets `past_due` with a 3-day `grace_until`. The hourly `expire_grace_periods` task then downgrades the user to Free.
- When Razorpay confirms a charge, a GST invoice PDF is rendered with WeasyPrint. Customers in the same state as the company are charged CGST+SGST; others are charged IGST, decided by the GSTIN's state code.

### API (`apps/api/`)
- Requests use `Authorization: Bearer rk_xxxxxxxx_<secret>`. Only the SHA-256 hash and the visible prefix are stored.
- The API requires a plan with `allows_api` and is throttled to 60 requests per minute per key.
- Endpoints:
  - `POST /api/v1/jobs/`
  - `GET /api/v1/jobs/`
  - `GET /api/v1/jobs/{id}/`
  - `GET /api/v1/jobs/{id}/posts/?format=json|csv&page=N`
- The optional `webhook_url` must be a public HTTPS address (checked against SSRF). It is signed as `X-Rachayitha-Signature: sha256=HMAC(secret, "<timestamp>.<body>")`.

---

## Adding a new ScraperProvider

1. Subclass `apps.scrapers.base.ScraperProvider` and implement `scrape(input, limit)`, yielding `NormalizedPost` objects. Leave any field you can't get as `None` or `[]`, never a guess. Raise `TransientScraperError` for errors worth retrying and `ScraperError` for permanent ones.
2. Register it in `apps/scrapers/registry.py` under `PROVIDERS[platform]["yourname"]`.
3. Set `SCRAPER_PROVIDER_<PLATFORM>=yourname`.
4. Add mapper tests with recorded sample items, as in `tests/test_scraping.py::TestExternalMapping`.

To add a whole new platform, also update:

- `PLATFORM_INPUT_TYPES` in `apps/scrapers/base.py`
- the `Platform` choices in `apps/scraping/models.py` (this needs a migration)
- `INPUT_HELP` in `apps/scraping/forms.py`

**Provider notes:**

- **External (Apify):** this is the default at launch. Apify actors change their output format over time, so the mappers check several candidate keys. When you switch actors via `APIFY_ACTOR_*`, check the new actor's input and output schemas and extend the mapper if needed.
- **In-house (Playwright + Crawlee):**
  - reads only pages a logged-out visitor can see, and respects `robots.txt`
  - treats login walls as "no data" and never bypasses them
  - extracts structured JSON-LD post data
  - supports only profile, company and username targets (keyword and hashtag search need a login)
  - expect many jobs to end as `partial`

---

## Deployment

### Set up on a new Ubuntu/Debian machine

Install Git and Docker Engine with the Compose plugin, then run the checked-in setup script:

```bash
git clone <your-repository-url> rachayitha
cd rachayitha
bash setup.sh
```

`setup.sh` creates a local development `.env` with generated passwords, builds the containers, and starts the app at `http://localhost`. It selects the in-house X provider; public X username targets may work, while X search requires an authorized session. For a public production deployment, configure `.env` for your domain and TLS, then use the Docker Compose steps below instead.

### Docker Compose (VPS)
```bash
cp .env.example .env   # set production values
docker compose up -d --build
```
This starts Postgres, Redis, a one-off `migrate` step (`migrate` plus `seed_plans`), `web` (Gunicorn), three workers, `beat`, `flower` and `nginx`. Put TLS in front, either with certbot on the nginx container or at your load balancer, and firewall port 5555 (Flower).

To build a smaller image without Chromium for the web tier, use `docker build --build-arg INSTALL_BROWSERS=0`. Workers that use the in-house provider need the default image.

### Railway / Render
Build from the `Dockerfile` and create these services, all sharing the same environment:

| Service | Start command |
|---|---|
| Web | Default `CMD` (Gunicorn), health check on `/healthz/`. Release or pre-deploy command: `sh deploy/entrypoint.sh` |
| Worker | `celery -A config worker -Q default,scrape_free,scrape_paid,scrape_priority -c 4` (split by queue as you grow) |
| Beat (exactly one instance) | `celery -A config beat --scheduler django_celery_beat.schedulers:DatabaseScheduler` |
| Managed Postgres and Redis | Set `DATABASE_URL`, `REDIS_URL`, `CACHE_URL` and `CELERY_BROKER_URL` |

### After the first deploy
1. Create plans in Razorpay and prices in Stripe (monthly and yearly). Put their IDs in the `RAZORPAY_PLAN_*` and `STRIPE_PRICE_*` variables and run `seed_plans` again, or edit the plans in the admin.
2. Add webhooks:
   - **Razorpay:** `https://<domain>/billing/webhooks/razorpay/` for the `subscription.*`, `payment.failed` and `refund.processed` events
   - **Stripe:** `https://<domain>/billing/webhooks/stripe/` for `checkout.session.completed`, `invoice.paid`, `invoice.payment_failed`, `customer.subscription.updated`, `customer.subscription.deleted` and `charge.refunded`
3. Enable the Stripe Customer Portal (for plan changes and cancellation).
4. Create a Google OAuth client with the redirect URI `https://<domain>/accounts/google/login/callback/`.
5. Have counsel review the legal pages in `templates/legal/` before launch. They are starting points, not legal advice.

### Admin
- `/admin/` has customised admins for users, plans, subscriptions, jobs, posts, the usage ledger, webhook events (with a re-process action), invoices, API keys, data-removal requests (with a "delete matching posts" action) and the audit log.
- `/admin/metrics/` shows jobs per day, success rate per platform, MRR and free-to-paid conversion.
- Periodic tasks can be edited under **Periodic tasks** (django-celery-beat).
