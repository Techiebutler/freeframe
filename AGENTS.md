# AGENTS.md — freeframed

Homelab-first, single-box NAS fork of [FreeFrame](https://github.com/Techiebutler/freeframe) for one creator, their editor, share-link guests, and preset AI agents (`users.is_agent`).

## Scope boundaries (do not drift)

- Target single-box NAS self-hosting (`Dockerfile.allinone`); SaaS, multi-tenant, and production-house team workflows belong upstream in mainline FreeFrame.
- Keep roles minimal: project roles are only `owner` and `editor`; share links target one asset or one folder (`view` or `comment` only — guests cannot approve/reject).
- Do not reintroduce removed upstream features: notifications feed, activity log, metadata fields/collections, assignments/due dates, admin panel, public projects, direct user shares, project-wide/multi-item share links, project branding/watermark burn-in, or Resolve integration.

## Operational & workflow constraints

- API unit tests in `apps/api/tests/` mock the DB session (`MagicMock`) — they exercise routing, validation, and authz, not SQL. Real Postgres tests live in `apps/api/tests/integration/`.
- Alembic migrations are append-only — never edit an applied migration.
- `MINIO_RELEASE` in `Dockerfile.allinone` may only move forward (older MinIO must not open data a newer one wrote).
- Use `pnpm` only (never `npm install`). Use conventional commits with scope. Never push or merge.
