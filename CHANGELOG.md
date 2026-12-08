# Changelog

All notable changes to this project will be documented in this file.
Versioning follows Semantic Versioning (`MAJOR.MINOR.PATCH`) and matches the `VERSION` file.

---

## [0.1.1] - 2026-12-08 —— W1 Cold-Read Round 1 Revisions

- Establish `docs/w1-spec.md` as the sole authoritative technical specification for the standalone open-source architecture and add Section 8 independent repository file layout (removing all external dashboard dependencies).
- Define post-approval modification rules: any content edit on a `scheduled` post forces transition back to `draft` with `edit_after_approve` audit entry; pure schedule-time changes follow explicit role-based `reschedule` rules.
- Unify Phase 1 Facebook and Instagram publishing onto a single local-scheduler direct-dispatch path (`tools/social_dispatch.py`), removing `scheduled_remote` to prevent ghost publishes on cancel/edit and ensure uniform duplicate checks.
- Add executable SQLite schema (`db/schema.sql`) with database-level `BEFORE UPDATE` / `BEFORE DELETE` immutability triggers on `social_audit_logs` and automated verification tests (`tests/test_schema.py`).
- Specify SQLite local-disk requirement, daily hot-backup strategy (`SOCIAL_BACKUP_DIR`), PHP 8.3 `pdo_sqlite`/`gd` pre-checks, single SSO identity source for notifications (`NOTIFIER_DRIVER`), FB photo+link behavior, R2/S3 image cleanup rules, effective IG 2,200-char limit check, audit `self_routine` category filter, and per-phase Definition of Done (W1–W4).

## [0.1.0] - 2026-12-08 —— Initial Open-Source Scaffold & Phase 1 (W1) Spec

- Establish standalone MIT open-source repository structure with externalized configuration templates (`config/site.example.json`, `config/channels.example.json`, `config/roles.example.json`, `.env.example`) so organizations can customize branding, channels, and approval roles without modifying core source files.
- Add Phase 1 (W1) technical specification (`docs/w1-spec.md`) covering SQLite data model, post approval state machine, SSO/Access email-header role boundaries, and Meta Graph API dispatch guardrails.
- Add de-identified interactive W1 UI wireframe (`docs/wireframe-w1.html`) with 390px mobile layout, theme-token switching preview, weekly calendar, and role-based approval flow.
- Add automated check suite (`tools/check.sh`, `tests/test_config_examples.py`) and GitHub Actions CI workflow template (`docs/ci-checks.example.yml`) including `gitleaks` secret scanning.
