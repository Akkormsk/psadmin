"""Start a disposable MCP sandbox against freshly generated fixtures only."""
import os
import re
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import BaseCommand, CommandError, call_command
from django.utils import timezone


class Command(BaseCommand):
    help = "Run isolated MCP fixture service over a Unix socket (no real DB or network)."

    def handle(self, *args, **options):
        db = settings.DATABASES["default"]
        if (not getattr(settings, "MCP_ISOLATED_FIXTURE", False)
                or db["ENGINE"] != "django.db.backends.sqlite3"
                or str(db["NAME"]) != "/tmp/psadmin-mcp-fixture.sqlite3"
                or len(settings.DATABASES) != 1):
            raise CommandError("Dedicated fixture settings required")
        if Path(db["NAME"]).exists():
            raise CommandError("Fresh disposable database required")
        digest = os.environ.get("PSADMIN_MCP_TEST_TOKEN_SHA256", "")
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise CommandError("Missing credential digest")
        shared = Path("/mcp-socket")
        if not shared.is_dir():
            raise CommandError("Dedicated socket volume missing")
        credential = shared / "credential.sha256"
        socket = shared / "mcp.sock"
        for path in (credential, socket):
            path.unlink(missing_ok=True)
        os.umask(0o077)
        call_command("migrate", interactive=False, verbosity=0)
        actor = get_user_model().objects.create(username="mcp-fixture", is_staff=True, is_superuser=True)
        actor.set_unusable_password()
        actor.save(update_fields=["password"])
        from cash.models import CashTransaction
        from tender_selection.models import TenderHistory
        from tenders.models import OwnerInteraction
        from tenders.assistant_mcp import MCPReadBridge
        from tenders.assistant_mcp_http import build_mcp_http_app

        for amount in (100, 200, 300):
            CashTransaction.objects.create(operation_date=timezone.localdate(), account="cash",
                direction="expense", amount=amount, reason="Synthetic fixture", created_by=actor)
        now = timezone.now()
        TenderHistory.objects.bulk_create([
            TenderHistory(purchase_number=f"DEMO-{index:03}", title=f"Тестовая закупка {index}",
                archived_at=now - timedelta(days=index % 20 + 1),
                participation_snapshot={"complete": True, "profit": str(index * 1000), "roi": str(index)})
            for index in range(1, 66)
        ])
        conversation = OwnerInteraction.objects.create(status="open", question="Synthetic MCP pilot",
            context={"kind": "assistant_conversation", "owner_id": actor.pk})
        # ACTION is proposal-only. No Django web process or apply route uses this database.
        allowed = None
        if os.environ.get("PSADMIN_MCP_NATIVE_CONTRACT") == "1":
            if os.environ.get("GITHUB_ACTIONS") != "true":
                raise CommandError("Native contract grants are CI-only")
            allowed = ("read_cash_transactions", "read_tender_selection_tender_history",
                       "action_cash_transaction_create", "action_status")
        bridge = MCPReadBridge(actor_id=actor.pk, scopes={}, all_resources=True,
                               conversation_id=conversation.pk, actions=True, allowed_tools=allowed)
        app = build_mcp_http_app(bridge, credential_file=credential,
                                 allowed_hosts=["test.admin.psodin.ru"], max_request_bytes=32768)
        import uvicorn
        tmp = shared / "credential.tmp"
        tmp.write_text(digest, encoding="ascii")
        tmp.chmod(0o600)
        tmp.replace(credential)
        try:
            uvicorn.run(app, uds=str(socket), workers=1, access_log=False, log_level="warning",
                        lifespan="on", timeout_keep_alive=2, timeout_graceful_shutdown=5)
        finally:
            credential.unlink(missing_ok=True)
            socket.unlink(missing_ok=True)
