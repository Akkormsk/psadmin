"""Hermes and its MCP catalogue must work without importing Legacy."""
import os
import subprocess
import sys
from django.conf import settings
from django.test import SimpleTestCase


class AgentBoundaryTests(SimpleTestCase):
    def test_hermes_and_mcp_do_not_import_legacy(self):
        code = """
import importlib.abc
import sys
from types import SimpleNamespace
class BlockLegacy(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'legacy_agent' or fullname.startswith('legacy_agent.') or (
            fullname.startswith('tenders.assistant_')
        ):
            raise AssertionError('Legacy dependency: ' + fullname)
sys.meta_path.insert(0, BlockLegacy())
import django
django.setup()
import mysite.hermes_private_mcp
import tenders.hermes_chat
import tenders.chat_ui
from tenders.mcp_bridge import audit_mcp_catalogue
assert audit_mcp_catalogue(SimpleNamespace(is_superuser=True, is_active=True, pk=1)) == ([], [])
assert not any(n == 'legacy_agent' or n.startswith('legacy_agent.') for n in sys.modules)
"""
        env = dict(os.environ, DJANGO_SETTINGS_MODULE="mysite.settings", PSADMIN_AGENT_MODE="hermes")
        result = subprocess.run([sys.executable, "-c", code], cwd=settings.BASE_DIR,
                                env=env, text=True, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
