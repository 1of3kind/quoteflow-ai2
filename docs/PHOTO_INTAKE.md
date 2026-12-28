# Photo quote intake

All photo quotes remain **drafts**. Only the contractor's existing Send action
can deliver a price to the customer.

## Email provider

`POST /webhook/email` requires the existing `X-EZFlow-Webhook-Secret` header.
An inbound address must already be registered to the organization in Channels.
Configure the provider/adapter to send the secret; a provider that cannot add
that header needs a trusted adapter. Do not expose an unauthenticated relay.

Supported:

- SendGrid-style multipart `from`, `to`, `subject`, `text` and uploaded image
  files (JPEG, PNG, WebP or GIF). Display-name addresses are normalized.
- The existing JSON adapter contract: `attachments: 1`, `attachment1_url`,
  `attachment1_type: "image/jpeg"` alongside the message fields.

Multipart images are durably stored with their job, not on an API instance's
temporary disk; Celery receives only the job ID. Limit: 10 images, 20 MB total
image content, 28 MB total webhook request. A job has the same photo limits.

JSON URL adapters must set `EMAIL_MEDIA_ALLOWED_HOSTS` on **workers**, a
comma-separated list of exact trusted HTTPS image hostnames. It is empty by
default (fail closed). Only configure hosts you control or trust to serve
public image files; never configure internal, loopback or metadata hosts.
Redirect targets need their own entry. No Twilio or email credentials are sent
to these hosts. Native multipart uploads do not need a hostname allowlist.

Use a supported trade in the email subject/body, or an already-selected trade
on that sender's conversation. Messages with no detectable trade retain the
existing behavior (no quote); this PR does not add an email trade-selection bot.

## Split texts and job lifecycle

- Each org/contact/channel has one pending/unsent photo job, for up to 24 hours.
  After that, or if the job's photos could not be processed, new photos start a new job.
- Each arrival queues a task with a 60-second collection delay. The first task
  analyzes all photos committed when it starts. Duplicate tasks and retries
  serialize on the durable job row in PostgreSQL.
- Quote creation, usage metering and the job's quote ID commit together.
- More photos while its draft exists attach to that same job: **no second
  draft, no second usage charge, no silent overwrite of contractor edits**.
  The owner is notified to review the customer's original messages. Late
  photos do not automatically recalculate an already-created draft.
- Once that quote is sent or otherwise no longer a draft, the next photo
  starts a new job with a fresh photo set. Two separate jobs from one contact
  before sending the first draft cannot yet be distinguished automatically.
- Email and SMS contacts are not cross-channel merged.

Run `alembic upgrade head` before deploying the new API and workers. Existing
deployments that use startup `init_db` also create the new table, but migration
is the recommended deployment path. Keep the old task registered until old
broker messages are drained.

No live provider account was used in verification; signoff still needs real
SendGrid/adapter delivery, Twilio media hosting and OpenAI photo analysis.
