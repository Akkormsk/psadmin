"""Dedicated synthetic MCP sandbox. Never import a live database or credentials."""
from .settings import *  # noqa: F401,F403

MCP_ISOLATED_FIXTURE = True
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3",
                         "NAME": "/tmp/psadmin-mcp-fixture.sqlite3"}}
DEBUG = False
