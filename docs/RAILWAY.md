# Running on Railway

On the free plan (three services), follow [DEPLOY.md](../DEPLOY.md) instead.

Four services in one project:

| Service | Source | Start command |
|---|---|---|
| `api` | this repo (Dockerfile) | image default |
| `worker` | this repo (Dockerfile) | `celery -A workers.celery_tasks.celery_app worker -B --loglevel=info --concurrency 1 -s /tmp/celerybeat` |
| `Postgres` | Railway database | |
| `Redis` | Railway database | |

The worker also runs the scheduler (`-B`), which saves a service. Keep it at
**one replica**: two would run every scheduled job twice. To scale out, drop
`-B` and run `celery ... beat` as its own single-replica service.

`api` settings: pre-deploy command `alembic upgrade head`, health check path
`/health`, and a public domain. `/health` answers 200 even when the database is
down, so also check that its body says `"database": "ok"`.

Variables for both `api` and `worker` (use the same secrets on both):

- `APP_ENV=production`
- `DATABASE_URL=${{Postgres.DATABASE_URL}}`
- `REDIS_URL=${{Redis.REDIS_URL}}`
- `JWT_SECRET`, `FEEDBACK_API_KEY`, `EMAIL_WEBHOOK_SECRET`: long random values
- `CORS_ALLOW_ORIGINS`, `PUBLIC_BASE_URL`, `FRONTEND_BASE_URL`: the public `https://` address
- `REQUIRE_VERIFIED_EMAIL`: `false` only until email sending works; `true` before real customers
- `PAYMENTS_ENABLED=false` until Stripe is set up
- `OPENAI_API_KEY` and the Twilio, SendGrid and Stripe values once those accounts exist
