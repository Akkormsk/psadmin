"""Neither engine may require the other engine runtime."""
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

    def test_legacy_does_not_import_hermes_runtime(self):
        code = """
import importlib.abc
import sys
from types import SimpleNamespace
class BlockHermes(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {'tenders.hermes_chat', 'tenders.hermes_transport'}:
            raise AssertionError('Hermes dependency: ' + fullname)
sys.meta_path.insert(0, BlockHermes())
import django
django.setup()
import tenders.chat_ui
import legacy_agent.agent
import legacy_agent.conversations
import legacy_agent.confirmation
from tenders.agent_mode import new_engine, ensure_engine_allowed
from legacy_agent.tools import available_tools
assert new_engine(None) == 'legacy'
assert ensure_engine_allowed('legacy') == 'legacy'
assert available_tools(SimpleNamespace(is_superuser=True, is_active=True, pk=1))
assert not any(n in sys.modules for n in {'tenders.hermes_chat', 'tenders.hermes_transport'})
"""
        env = dict(os.environ, DJANGO_SETTINGS_MODULE="mysite.settings", PSADMIN_AGENT_MODE="legacy")
        env.pop("PSADMIN_MANUAL_SYNC_UI", None)
        env.pop("PSADMIN_HERMES_ENVIRONMENT", None)
        result = subprocess.run([sys.executable, "-c", code], cwd=settings.BASE_DIR,
                                env=env, text=True, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
