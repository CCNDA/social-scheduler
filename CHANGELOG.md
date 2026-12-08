# Changelog

All notable changes to this project will be documented in this file.
Versioning follows Semantic Versioning (`MAJOR.MINOR.PATCH`) and matches the `VERSION` file.

---

## [0.1.0] - 2026-12-08 —— Initial Open-Source Scaffold & Phase 1 (W1) Spec

- Establish standalone MIT open-source repository structure with externalized configuration templates (`config/site.example.json`, `config/channels.example.json`, `config/roles.example.json`, `.env.example`) so organizations can customize branding, channels, and approval roles without modifying core source files.
- Add Phase 1 (W1) technical specification (`docs/w1-spec.md`) covering SQLite data model, post approval state machine, SSO/Access email-header role boundaries, and Meta Graph API dispatch guardrails.
- Add de-identified interactive W1 UI wireframe (`docs/wireframe-w1.html`) with 390px mobile layout, theme-token switching preview, weekly calendar, and role-based approval flow.
- Add automated check suite (`tools/check.sh`, `tests/test_config_examples.py`) and GitHub Actions CI workflow template (`docs/ci-checks.example.yml`) including `gitleaks` secret scanning.
