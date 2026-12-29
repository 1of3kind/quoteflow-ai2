# Putting E-ZFlow online (Railway free plan)

You need three services in one Railway project. The free plan allows one
project, three services and one volume, so the web app and the background
worker share a service.

| Service | How to add it | Notes |
|---|---|---|
| `Postgres` | Create > Database > PostgreSQL | uses the one volume |
| `Redis` | Create > Docker Image > `redis:8.2.1` | no volume; see below |
| `app` | Create > GitHub Repo > this repo, branch `main` | builds the Dockerfile |

Name them exactly as above, because the variables refer to those names.

## 1. Redis

Start command:

`/bin/sh -c 'exec redis-server --bind "*" --requirepass "$REDIS_PASSWORD" --save ""'`

Variable: `REDIS_PASSWORD`, a long random value (letters and digits only).

Redis has no volume, so jobs waiting in the queue are lost if it restarts.
Quotes and accounts live in Postgres and are not affected.

## 2. App settings

- Start command: `bash scripts/start_all.sh`
- Pre-deploy command: `alembic upgrade head`
- Health check path: `/health`
- Replicas: 1 (more would send scheduled messages twice)
- Networking > Generate Domain gives the public address

## 3. App variables

- `APP_ENV=production`
- `DATABASE_URL=${{Postgres.DATABASE_URL}}`
- `REDIS_URL=redis://default:${{Redis.REDIS_PASSWORD}}@${{Redis.RAILWAY_PRIVATE_DOMAIN}}:6379/0`
- `JWT_SECRET`, `FEEDBACK_API_KEY`, `EMAIL_WEBHOOK_SECRET`: three different long random values
- `CORS_ALLOW_ORIGINS`, `PUBLIC_BASE_URL`, `FRONTEND_BASE_URL`: the public `https://` address
- `REQUIRE_VERIFIED_EMAIL=false` only until email sending works; `true` before real customers
- `PAYMENTS_ENABLED=false` until Stripe is set up

Enter secrets only on Railway's Variables page. Never put them in this repo.

## 4. Photo quotes (OpenAI)

1. Create an account at platform.openai.com and add billing credit.
2. Create an API key.
3. Add it to the `app` service as `OPENAI_API_KEY` and deploy.

Without the key, the app refuses to analyse photos in production.

## 5. Check it

- Open `/health` on the public address: it must say `"database": "ok"`.
- The `app` logs must show the worker saying `ready`.
- Sign up as a new user and make a quote.

If the monthly free allowance runs out, the site stops until the next month or
until you move to a paid plan. For separate web and worker services, see
[docs/RAILWAY.md](docs/RAILWAY.md).
