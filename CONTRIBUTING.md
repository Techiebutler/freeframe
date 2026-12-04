# Contributing to freeframed

freeframed is a NAS-first fork of [FreeFrame](https://github.com/Techiebutler/freeframe)
for individual creators and small teams self-hosting on one box. Contributions that
improve the single-box, low-ops creator workflow belong here; work aimed at SaaS,
multi-tenant, or production-house deployments belongs upstream in mainline FreeFrame.

See also:

- **[Deployment Guide](docs/deployment.md)** — NAS all-in-one setup, Docker, environment variables
- **[Agent Instructions](AGENTS.md)** — product scope boundaries and operational constraints

## Quick Start

```bash
git clone https://github.com/YOUR_USERNAME/freeframed.git
cd freeframed
cp .env.example .env
docker compose -f docker-compose.dev.yml up --build
# Open http://localhost:3000
```

## Database Migrations

When you change SQLAlchemy models, create an append-only Alembic migration (never edit an applied migration):

```bash
# Generate a new migration
docker compose -f docker-compose.dev.yml exec api sh -c "cd apps/api && alembic revision --autogenerate -m 'describe your change'"

# Apply migrations
docker compose -f docker-compose.dev.yml exec api sh -c "cd apps/api && alembic upgrade head"

# Roll back one migration
docker compose -f docker-compose.dev.yml exec api sh -c "cd apps/api && alembic downgrade -1"
```

Always review auto-generated migrations before committing.

## Pull Request Process

1. Fork and create a branch: `git checkout -b feat/my-feature`
2. Make your changes and write tests
3. Ensure CI passes: `python -m pytest apps/api/tests/ -v` and in `apps/web`: `pnpm test`, `pnpm exec tsc --noEmit`, `pnpm lint`, `pnpm build`
4. Open a PR against `main`

## Reporting Issues

- **Bugs & features**: open an issue on [neyako/freeframed](https://github.com/neyako/freeframed/issues)
- **Upstream FreeFrame issues**: [Techiebutler/freeframe](https://github.com/Techiebutler/freeframe/issues)
- **Security**: See [SECURITY.md](SECURITY.md)

## License

By contributing, you agree that your contributions will be licensed under the [MIT License](LICENSE).
