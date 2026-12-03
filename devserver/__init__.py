"""Local fake of the Bellhaven CRM API + public website, for demos and manual testing.

Run: python -m devserver   (port 5055, or DEVSERVER_PORT)
Token: DEVSERVER_TOKEN (default "dev-token"); send as Authorization: Bearer <token>.
POST /__reset restores the seed dataset (no auth; local only).
"""
