import tempfile
from unittest.mock import patch
from django.test import SimpleTestCase
from . import intake_shared_budget as budget
from .intake_quota import SafeError

class SharedIntakeBudgetTests(SimpleTestCase):
    def test_two_environments_share_actual_reservations_and_gate(self):
        with tempfile.TemporaryDirectory() as directory,patch.dict("os.environ",{"PSADMIN_SHARED_INTAKE_QUOTA_DIR":directory,"PSADMIN_INTAKE_SHARED_QUOTA_REQUIRED":"1"}):
            self.assertFalse(budget.ready())
            with self.assertRaises(SafeError):
                budget.reserve(((60,2),),0)
            with patch.dict("os.environ",{"PSADMIN_INTAKE_SHARED_QUOTA_REQUIRED":"0"}):
                budget.reserve(((60,2),),0)
            with budget.ledger() as db:
                db.execute("UPDATE state SET ready=1 WHERE id=1")
            self.assertTrue(budget.ready())
            budget.reserve(((60,2),),0)
            with patch.dict("os.environ",{"PSADMIN_INTAKE_SHARED_QUOTA_REQUIRED":"0"}),self.assertRaises(SafeError):
                budget.reserve(((60,2),),0)
            budget.blocked(30)
            with self.assertRaises(SafeError):
                budget.reserve(((60,100),),0)
