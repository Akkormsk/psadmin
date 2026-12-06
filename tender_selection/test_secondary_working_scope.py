from unittest.mock import patch
from django.test import TestCase
from django.utils import timezone
from .models import Tender
from .services import _secondary_working,retry_pending_notifications

class SecondaryWorkingScopeTests(TestCase):
    def test_direct_secondary_skips_unreviewed_archive_and_results(self):
        def make(number,**kwargs):
            return Tender.objects.create(purchase_number=number,source=Tender.EIS,**kwargs)
        incoming=make("incoming")
        evaluation=make("evaluation",review=Tender.INTERESTING)
        calculation=make("calculation",status=Tender.PUSHED)
        bidding=make("bidding",status=Tender.PUSHED,outcome_status=Tender.OUTCOME_PENDING)
        won=make("won",status=Tender.PUSHED,outcome_status=Tender.OUTCOME_WON)
        archived=make("archived",status=Tender.DISMISSED,archived_at=timezone.now())
        expected={evaluation.pk,calculation.pk,bidding.pk}
        with patch.dict("os.environ",{"EIS_DIRECT_INTAKE":"1"}),patch("tender_selection.services.notification_for",return_value={"ok":True}) as fetch:
            self.assertEqual(set(_secondary_working(Tender.objects.all()).values_list("pk",flat=True)),expected)
            self.assertEqual(retry_pending_notifications(),(3,3))
            self.assertEqual({x.args[0].pk for x in fetch.call_args_list},expected)
