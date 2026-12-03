"""Run inside the TEST Django container; no external API or model calls."""
import json
import os
from django.db import connection, transaction
from django.contrib.auth import get_user_model
from tenders.models import WorkBoard
from tenders.assistant_board_access import access, administrator

request = json.loads(os.environ["ASSISTANT_TEST_REQUEST"])
with transaction.atomic():
    if request["mode"] in {"identity", "catalog", "read", "boards"}:
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
    if request["mode"] == "identity":
        result = {"administrators": [
            {"username": user.get_username(), "boards": list(WorkBoard.objects.filter(created_by=user).values("id", "name"))}
            for user in get_user_model().objects.filter(is_active=True, is_superuser=True)
        ]}
    else:
        result = access(administrator(request.get("username")), request,
                        run_url=os.environ["ASSISTANT_RUN_URL"])
print(json.dumps(result, ensure_ascii=False, default=str))
