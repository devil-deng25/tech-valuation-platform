# Project Brief (EN) — Tech Valuation Platform

> One-page brief for recruiters / interviewers. Full repository: [tech-valuation-platform](https://github.com/devil-deng25/tech-valuation-platform)

## What it is

An **AI valuation and agent platform for technology transfer**. It turns a single-file HTML cost-approach calculator into a deterministic, traceable, auditable, agent-ready, and production-ready product.

- **Product layer**: a valuation workbench — input achievement data, run a controlled agent workflow, get a valuation result with intermediate values, formula steps, parameter/data versions, reflection results, and a report draft.
- **Platform layer**: a controlled enterprise AI agent runtime — LangGraph Plan-and-Solve + ReAct orchestration, tool gateway, L1/L2 reflection guardrails, checkpoint/resume, RBAC, hash-chained audit, observability, and multi-worker deployment.

## Problem

Technology valuation before transfer, licensing, investment, or financing is hard because:

1. rules, parameters, and versions are often inconsistent;
2. results are opaque — users cannot inspect formulas, intermediate values, or data lineage;
3. letting an LLM calculate values is not reproducible or auditable;
4. single-file tools lack permissions, audit, concurrency, and operability.

## Solution & key trade-offs

- **Deterministic engine does the math; LLM never calculates numbers.** Pure functions, zero IO, `Decimal`, full intermediate values and formula steps. The LLM only plans, extracts, and drafts reports; fallback to a template plan when unavailable.
- **Reflection is rule-based first.** L1 rules + L2 cross-checks; High severity is a veto, up to 2 retries, then escalate to a human. L3 semantic review is optional and currently disabled.
- **Parameter governance is a release pipeline.** Raw → corrections → DQ → clean parameters with version/lineage; golden-case re-check and dual approval before release.
- **Enterprise hardening before feature expansion.** Multi-worker state, audit archive, dead-letter replay, OIDC/SSO, S3-compatible storage, Prometheus/OTel/Grafana, CI security baseline.

## Verified results (engineering)

| Metric | Result |
|---|---|
| Golden cases (AC-01) | 67/67 aligned (value + pricing + all intermediate steps) |
| Reflection interception (AC-03) | 30/30 (100%), false positive 1/63 = 1.59% |
| Fault injection (AC-02) | 30 types × 3 runs = 90/90 as expected |
| Performance (AC-05) | 50 concurrency × 500 runs, 0 errors, P95 2.25ms |
| E2E (AC-06) | 20/20 passed, P95 155.8ms |
| Automated tests | 436 passed / 5 skipped |
| Permission matrix | 170 rules, unauthorized calls 100% denied + audited |

## My role & boundaries

- **Led by author**: product definition, domain rules, reflection thresholds, acceptance criteria, version roadmap, documentation and review.
- **AI-assisted**: engineering implementation and tests were completed with AI coding tools in a collaborative workflow; verified by repo tests, CI, and acceptance artifacts. See [My Contribution](MY_CONTRIBUTION.md).
- **Boundaries**: reports are drafts for human review, not formal valuation/legal opinions; business metrics (turnaround time, manual review rate, first-pass rate) still need a real pilot; L3 semantic reflection is not enabled; this is a personal portfolio project, not a paid commercial delivery.

## Links

- [Product Overview](PRODUCT_OVERVIEW.md)
- [Case Study](CASE_STUDY.md)
- [Demo Script](DEMO_SCRIPT.md)
- [Engineering Reference](ENGINEERING.md)
- [Screenshots](../assets/screenshots/)
- [English README](../README.en.md)

## Recommended 30-second pitch

> "I built a tech valuation platform that upgrades a single-file calculator into an auditable AI agent platform. The key choice: a deterministic Decimal engine does the valuation, and an LLM never calculates numbers. An agent orchestrates the workflow, and L1/L2 reflection guardrails block risky outputs. The repo ships with 436 tests, 67 golden cases, 30/30 reflection interception, and 90/90 fault-injection drills. Reports are drafts for human review — business metrics still need a real pilot."
