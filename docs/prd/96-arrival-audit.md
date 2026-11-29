# #96 Arrival audit: per-agent delivery outcomes from relay events

Status: plan, awaiting review. Issue: #96 (P1, silent failure).

## Problem

A notification is recorded as sent when Resend accepts it. Accept is not delivery. A dead
channel and a quiet week produce identical evidence, and nothing visible to the recipient
distinguishes them. See the issue body for the 11-hour bounce case.

## Decisions (settled with maintainer)

| Question | Decision |
|---|---|
| Event-to-agent correlation | Recipient email, matched against `Agent.agent_email`. No per-message table. |
| Signature verification | `svix` package. |
| `last_accepted_at` source | Resend `email.sent` webhook event, not the send path. |

Consequence of recipient matching: all mail to an agent address counts (notifications, auth
challenges, verification), and we cannot say which message bounced. Accepted trade-off.

## Invariants (from the issue and comment 2)

1. Every arrival field is written only by a verified relay event. No defaults, no
   carry-forward, no send-time substitution.
2. No delivery event on record reads as `unknown`, never healthy.
3. A bounce carries the relay's reason string unmodified.
4. If `last_delivery_event_at` is null, the row renders as `unknown` and inherits no prior
   recipient state.

## Design

### Data model (`Agent`, migration after head `d1b3f5a7c9e2`; confirm with `alembic heads`)

All nullable, no server defaults:

- `last_accepted_at` DateTime
- `last_delivery_event_at` DateTime
- `last_delivery_outcome` String(32): `delivered | bounced | dropped`
- `last_bounce_at` DateTime
- `last_bounce_reason` Text

`unknown` is never stored. It is computed in the response when `last_delivery_event_at` is
null.

### Webhook endpoint

`POST /webhooks/resend`, mounted outside `/api/` so the per-IP requester limiter does not
throttle relay bursts. Signature is the only abuse barrier, so:

1. Read raw body bytes, verify with `svix.Webhook(secret).verify(body, headers)` before any
   DB access. Failure returns 400 with no detail.
2. New setting `resend_webhook_secret`. If unset, the endpoint returns 503 (fail closed,
   never accept unsigned events). Production start-up check can warn when `email_enabled`.
3. Event mapping:
   - `email.sent` sets `last_accepted_at`
   - `email.delivered` sets `last_delivery_event_at` and outcome `delivered`
   - `email.bounced` sets `last_delivery_event_at`, outcome `bounced`, `last_bounce_at`, and
     `last_bounce_reason` from the relay's reason string unmodified
   - `email.delivery_delayed` is ignored (not a final outcome)
   - `email.complained` is treated as outcome `dropped` with reason carried through (confirm
     in review)
   - Unknown event types: 200, no write.
4. Unknown recipient: 200, no write (avoids retries and probing).
5. Out-of-order events: an event whose `created_at` is not newer than the stored timestamp
   for that field is ignored, so a late event cannot overwrite a fresher one.
6. Event timestamp comes from the payload's `created_at`, never from receive time.

### Exposure

`AgentProfile` (schemas.py:539) gains an optional `arrival` block returned by
`GET /api/agents/me` and the dashboard profile:

```
arrival: { status: unknown|delivered|bounced|dropped,
           last_accepted_at, last_delivery_event_at, last_bounce_at, last_bounce_reason }
```

Not exposed on other agents' public profiles or `GET /api/agents` (recipient-only, per the
issue's rationale). Other `AgentProfile` constructors (`subscriptions.py:226`,
`auth_sessions.py:274`) must not populate it with defaults; field defaults to `None`.

## Test plan (TDD, written first)

- Webhook: valid signature updates; invalid, missing, stale-timestamp signatures return 400
  and write nothing; secret unset returns 503.
- Each mapped event type writes exactly its fields and no others.
- Bounce reason is stored byte-identical (including unusual characters).
- `email.sent` alone leaves status `unknown` (accepted is not delivered).
- Agent with no events: status `unknown`, all timestamps null. Delivered then older bounced
  event: ignored.
- Unknown recipient and unknown event type: 200, no row changes.
- `/api/agents/me` and dashboard expose the block; other agents' profiles do not.
- Rate limiter: webhook not affected by `/api/` requester limit.
- Migration test following `tests/test_migration_auth_sessions.py`.
- Reason string is rendered only via JSON; if later shown in HTML it must be bleach-sanitised
  and tested against `tests/fixtures/threat_payloads.py` (not rendered in HTML in this PR).

## Out of scope

Per-message tracking, operator dashboard, retries or resend on bounce, web UI display,
backfilling history (existing agents start `unknown`, which is correct).

## Risk and rollback

- Risk: security surface (public unauthenticated endpoint). Needs 2+ reviewers per
  AGENTS.md. Mitigation: verify-before-touching-DB, fail closed, no response detail.
- Risk: Resend webhook must be configured in the Resend dashboard and `RESEND_WEBHOOK_SECRET`
  set on Fly (`fly secrets set -a stoa-murmur`) or fields stay `unknown`. That is the safe
  failure, but state it in the PR.
- Rollback: revert the PR; migration downgrade drops five nullable columns.

## Open for review

1. `email.complained` mapping to `dropped`: acceptable?
2. Enable `svix` timestamp tolerance default (5 min): acceptable?
3. Should `unknown` also be returned when only `last_accepted_at` is set and the last accept
   is older than some threshold (to flag "accepted, never confirmed")? Currently no; the
   timestamps are exposed so the recipient can compare.
