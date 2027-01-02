# AI Workflows for TaxProtest

This project is **Docker-first** for development and validation.

Do not assume host Python tooling is installed. Use `scripts/dc` for linting and tests, and Docker Compose for ingestion, refresh, and app workflows.

On the deployment host, plain `docker compose` in the main checkout acts on the live site. To try an ingestion, refresh, or app workflow there, use `scripts/throwaway-stack`. The rules are in `AGENTS.md`, "Running tests and quality gates".

## Recommended Agent Roles

### Data Ingestion Agent
- **Scope:** ETL pipeline, extraction, row readers, COPY fast loaders, refresh orchestration.
- **Guardrails:** Stream large files, keep batch sizes reasonable (5,000–10,000), avoid committing generated artifacts.

### Comparables Engine Agent
- **Scope:** Comparable search, similarity math, scoring curves, distance filtering, exports.
- **Guardrails:** Keep views thin, implement pure business logic in `counties/common/` or county scoring modules, maintain full test coverage.

### Web UX Agent
- **Scope:** UI templates, interaction flow, usability changes across shared county views.
- **Guardrails:** Keep behavior testable, avoid coupling view code to heavy database ETL logic, maintain Docker-based validation.

### DevOps & Quality Agent
- **Scope:** Docker Compose workflows, lint/type/test gates, deployment automation (`scripts/deploy.sh`).
- **Guardrails:** Prefer `.env`/`.env.example`, avoid host-only setup steps, ensure migrations and static files build cleanly.

## Standard Validation Commands

```bash
# Formatting, guard tests, and lint, type and migration checks; the last line gives the result
scripts/dc gates

# Full test suite: push the branch and wait for its CI run
scripts/ci-wait

# Targeted county test suites
scripts/dc pytest counties/harris/tests -q -n 4 --dist loadfile
scripts/dc pytest counties/brazos/tests -q -n 4 --dist loadfile
scripts/dc pytest counties/brazoria/tests -q -n 4 --dist loadfile
scripts/dc pytest counties/common/tests -q -n 4 --dist loadfile
```
