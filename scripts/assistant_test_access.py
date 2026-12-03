"""Run inside the TEST Django container; no external API or model calls."""
import json
import os
from django.db import connection, transaction
from tenders.assistant_board_access import access, administrator

request = json.loads(os.environ["ASSISTANT_TEST_REQUEST"])
with transaction.atomic():
    if request["mode"] in {"catalog", "read", "boards"}:
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
    result = access(administrator(request.get("username")), request,
                    run_url=os.environ["ASSISTANT_RUN_URL"])
print(json.dumps(result, ensure_ascii=False, default=str))
