# Tech Valuation Platform

[![CI](https://github.com/devil-deng25/tech-valuation-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/devil-deng25/tech-valuation-platform/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![version](https://img.shields.io/badge/version-1.0.0-informational.svg)](CHANGELOG.md)
[![tests](https://img.shields.io/badge/tests-436%20passed%20%7C%205%20skipped-brightgreen.svg)](tests)

> **An enterprise-grade AI valuation & agent platform for technology transfer.** It turns a single-file HTML calculator into a platform that is **deterministic, traceable, auditable, agent-ready, and production-ready**.

**Portfolio map**: [Product Overview](docs/PRODUCT_OVERVIEW.md) · [Case Study](docs/CASE_STUDY.md) · [My Contribution](docs/MY_CONTRIBUTION.md) · [Demo Script](docs/DEMO_SCRIPT.md) · [Engineering Reference](docs/ENGINEERING.md)

---

## 1. Why this project

Valuing a patent, technical secret, or software copyright before transfer, licensing, investment, or financing is deceptively hard:

- valuation rules, parameters, and versions are often inconsistent across people;
- users see only the final number, not the formulas, intermediate values, parameter snapshots, or data lineage;
- letting an LLM "estimate a number" is not reproducible, auditable, or safe;
- a single-file calculator cannot provide permissions, audit logs, concurrency, observability, or multi-worker deployment.

This project solves the problem in layers:

- **Product layer**: a tech valuation workbench — deterministic cost-approach calculation + agent orchestration + reflection guardrails + report draft.
- **Platform layer**: a controlled enterprise AI agent runtime — tool gateway, checkpoint/resume, reflection gates, audit, RBAC, observability, and multi-worker deployment.

**Who it is for**: technology transfer officers / valuation analysts, tech companies and universities, financial institutions and parks, platform admins and auditors. (Roles are based on the author's domain experience and are hypotheses to validate with real users.)

## 2. Screenshots & demo

| Workbench | Agent run & result |
|---|---|
| ![Workbench](assets/screenshots/01_workbench.png) | ![Agent result](assets/screenshots/02_agent_result.png) |
| **Reflection guardrail (blocked)** | **Report draft** |
| ![Reflection blocked](assets/screenshots/03_reflection_blocked.png) | ![Report](assets/screenshots/04_report.png) |

- **Demo video**: [`assets/demo/tech-valuation-platform-demo.mp4`](assets/demo/tech-valuation-platform-demo.mp4) (60-second walkthrough from real screenshots; 2–3 minute recording script in [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md))
- **Run locally**: `make setup && make api`, then open `http://127.0.0.1:8000/ui/` (demo token: `dev-analyst-token`)

## 3. Core capabilities

| Capability | User value |
|---|---|
| **Deterministic engine** | 3 acquisition ways × 3 pricing purposes × 7 achievement types; pure functions, zero IO, `Decimal` throughout; returns all intermediate values and formula steps |
| **Data governance** | Raw → corrections → DQ → clean parameters with version and lineage; LPR corrections are traceable; parameter releases require golden-case re-check and dual approval |
| **Controlled agent orchestration** | Plan-and-Solve → ReAct tool calls → reflection → report; checkpoint/resume, circuit breaker, tool auth/rate-limit/timeout/audit |
| **Reflection guardrails** | L1 rules + L2 cross-check; High severity is a veto; up to 2 retries, then escalate to a human; reports are never emitted on failure |
| **Enterprise security** | 29 APIs, 170-rule permission matrix, hash-chained audit log, idempotency, OIDC/JWT, S3-compatible storage, multi-worker, Prometheus/OTel/Grafana |
| **Verifiable quality** | `make check` runs lint + data gate + full tests; fault injection, reflection drills, E2E, and load tests are reproducible |

### Key design trade-offs

1. **The LLM never calculates numbers**: the deterministic engine does; the LLM only plans, extracts, and drafts reports, with template-plan fallback.
2. **Reflection is rule-based first**: L1 rules + L2 cross-checks are reproducible and explainable; L3 semantic review is optional and currently disabled.
3. **Enterprise hardening before v1.0 governance**: v0.5 covers multi-worker, parameter release gates, observability, audit archive, security, OIDC/S3; v1.0 covers branch protection, required checks, dependency security, and release discipline.
4. **Honest boundaries**: reports are drafts for human review, not formal valuation/legal opinions; business-side metrics require pilot validation.

## 4. Verified results

| Area | Result | Evidence |
|---|---|---|
| Golden cases (AC-01) | **67/67 aligned** (value + pricing + all intermediate steps) | `tests/golden/cases.json` |
| Reflection (AC-03) | **30/30 interception (100%)**, false positive 1.59% | `var/ac03_result.json`, [docs/AC03_REFLECTION.md](docs/AC03_REFLECTION.md) |
| Fault injection (AC-02) | **30 types × 3 runs = 90/90 degraded as expected** | `var/ac02_result.json`, [docs/AC02_FAULT_INJECTION.md](docs/AC02_FAULT_INJECTION.md) |
| Performance (AC-05) | 50 concurrency × 500 runs, 0 errors, **P95 2.25ms** | `var/perf_ac05_result.json` |
| E2E (AC-06) | **20/20 passed**, E2E P95 155.8ms | `var/ac06_result.json`, [docs/AC06_E2E.md](docs/AC06_E2E.md) |
| Automated tests | **436 passed / 5 skipped** | `make test` / CI |
| Policy matrix (AC-04) | 170 rules; unauthorized calls 100% denied + audited + alerted | `services/api/app/policy.py` |

> These are engineering acceptance metrics. Business metrics such as valuation turnaround time, manual review rate, and first-pass report rate have not been validated in a real pilot and are not claimed here.

## 5. Quick start

```bash
git clone https://github.com/devil-deng25/tech-valuation-platform.git
cd tech-valuation-platform
make setup
make check
make api       # http://127.0.0.1:8000/docs and http://127.0.0.1:8000/ui/
```

Demo token: `dev-analyst-token` (local/CI only; production requires `VALUATION_TOKENS` or OIDC, otherwise startup fails).

```bash
export VALUATION_TOKEN=dev-analyst-token  # local demo token
curl -s localhost:8000/api/v1/evaluations/calc \
  -H "Authorization: Bearer $VALUATION_TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"Solid-state battery cathode material","achievement_type":"发明专利","acquisition_way":"自主研发",
       "transaction_purpose":"转让实施一次性定价","base_date":"2026-07","apply_date":"2024-05",
       "start_date":"2023-03","end_date":"2025-10","life_years":20,
       "rd_expense":"560","material_cost":"40","travel_cost":"20","other_cost":"20",
       "staff_total":"260","items_count":4,"implementation_times":4}'
# eval_value = "1081.700642" (10k CNY)
```

Container: `docker compose up --build`; optional `--profile obs` starts Prometheus + Grafana.

## 6. Documentation

| Category | Docs |
|---|---|
| Product | [Product Overview](docs/PRODUCT_OVERVIEW.md) · [Case Study](docs/CASE_STUDY.md) · [Demo Script](docs/DEMO_SCRIPT.md) · [English Project Brief](docs/PROJECT_BRIEF_EN.md) |
| Personal | [My Contribution & Boundaries](docs/MY_CONTRIBUTION.md) |
| Engineering | [Engineering Reference](docs/ENGINEERING.md) · [Architecture](docs/ARCHITECTURE.md) · [API](docs/API.md) · [Data Governance](docs/DATA_GOVERNANCE.md) · [Observability](docs/OBSERVABILITY.md) |
| Acceptance | [AC-02 Fault Injection](docs/AC02_FAULT_INJECTION.md) · [AC-03 Reflection](docs/AC03_REFLECTION.md) · [AC-06 E2E](docs/AC06_E2E.md) |
| Governance | [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md) · [License](LICENSE) |

## 7. Boundaries

1. Reports are **drafts** for human review; they are not formal valuation, audit, transaction pricing, or legal opinions.
2. External LLMs are used only for planning and extraction, never for numerical calculation; when unavailable, the planner falls back to a template plan.
3. Reflection is L1 rules + L2 cross-checks; L3 semantic review is not enabled.
4. Demo tokens, SQLite, and local storage are for local/CI only; production requires OIDC/tokens, PostgreSQL, S3-compatible storage, and TLS.
5. Business metrics are pilot targets, not measured results yet.

## 8. Contribution & AI-assisted development

This is a personal portfolio project. Product definition, domain rules, reflection threshold, acceptance criteria, and review were led by the author; engineering implementation was completed with AI coding tools in a collaborative workflow. See [docs/MY_CONTRIBUTION.md](docs/MY_CONTRIBUTION.md) for the detailed boundary and verifiable outputs.

## 9. License

[MIT](LICENSE) © 2026 devil-deng25
