"""Evidox public assistant (anonymous PUBLIC_V1). Docs: docs/Assistant, docs/Assistant/IMPLEMENTATION_PLAN.md.

Isolation rule (BLD-004): nothing in this package may import the tenant application (app.db, app.models, app.main,
app.security, app.routers, ...). It has its own database, its own app and its own credentials. A test enforces this.
"""
