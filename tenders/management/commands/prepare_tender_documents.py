"""Explicit, single-tender operator pilot using the existing intake executors."""
import json
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from django.urls import reverse

from tender_selection.models import Tender
from tenders.calculation_v2_pipeline import GatewayDocumentEnricher, assess_quality, enrich_suspicious_tender, ingest_source_items
from tenders.tender_data import active_calculation_items
from tenders.models import TenderComputeJob, TenderSourceItem


class Command(BaseCommand):
    help = "Prepare document proposals for exactly one tender; never run routes or the worker queue."

    def add_arguments(self, parser):
        parser.add_argument("--tender-number", required=True)
        parser.add_argument("--max-cost-rub", required=True, type=Decimal)
        parser.add_argument("--max-output-tokens", type=int, default=32000)
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--preflight", action="store_true")
        parser.add_argument("--route-budget-rub", type=Decimal, help="Reserve part of the same total pilot budget for routes")
        parser.add_argument('--items-only', action='store_true', help='Collect item evidence and specifications only')
        parser.add_argument("--full-refresh", action="store_true", help="Verify the normal Update service and one cache-only repeat for this tender")

    def handle(self, *args, **options):
        budget = options["max_cost_rub"]
        if not budget.is_finite() or not Decimal("0") < budget <= Decimal("50" if options["items_only"] else "14"):
            raise CommandError("Pilot budget is outside the allowed range")
        if not 256 <= options["max_output_tokens"] <= 32000:
            raise CommandError("Output limit must be between 256 and 32000 tokens")
        tender = Tender.objects.filter(purchase_number=options["tender_number"]).first()
        if tender is None:
            raise CommandError("Tender not found; nothing was called")
        if options["full_refresh"]:
            if not options["apply"] or options["preflight"]:
                raise CommandError("Full refresh requires apply and cannot use preflight")
            return self.verify_full_refresh(tender, budget, route_budget=options["route_budget_rub"], items_only=options["items_only"])
        if options["preflight"]:
            if options["apply"]:
                raise CommandError("Preflight cannot be combined with apply")
            spent = TenderComputeJob.objects.filter(tender=tender, version__startswith="v2-document-pilot").aggregate(total=Sum("total_cost"))["total"] or Decimal("0")
            enricher = GatewayDocumentEnricher(max_cost_rub=0)
            enricher.DOCUMENT_OUTPUT_TOKEN_LIMIT = options["max_output_tokens"]
            quality = assess_quality(tender, active_calculation_items(tender))
            enricher.extract_tender(tender=tender, source_items=active_calculation_items(tender), documents=quality["documents"])
            reservation = (enricher.diagnostics.get("budget") or {}).get("reserved_cost_rub")
            self.stdout.write(json.dumps({"preflight_only": True, "model_called": False, "model": enricher.model,
                "spent_rub": str(spent), "remaining_rub": str(budget - spent), "required_reservation_rub": reservation,
                "fits_remaining_budget": reservation is not None and Decimal(str(reservation)) <= budget - spent,
                "sources": [{"name": row.get("name"), "reading_status": row.get("reading_status"),
                             "cached_text_chars": row.get("cached_text_chars"), "sent_text_chars": row.get("sent_text_chars"),
                             "has_error": bool(row.get("error")), "error": row.get("error"), "warnings": row.get("warnings"), "cache_kind": row.get("cache_kind"), "image_count": row.get("image_count")}
                            for row in (enricher.diagnostics.get("documents") or {}).get("considered", [])]}, ensure_ascii=False, default=str))
            return
        if not options["apply"]:
            self.stdout.write(json.dumps({"apply": False, "budget_rub": str(budget), "has_notification": bool(tender.notification_raw)}))
            return
        version = "v2-document-pilot-compact-complete-specification"
        with transaction.atomic():
            Tender.objects.select_for_update().get(pk=tender.pk)
            previous = TenderComputeJob.objects.filter(tender=tender, version=version).first()
            if previous:
                details = previous.diagnostics.get("enrichment", [])
                sources = [source for detail in details if isinstance(detail, dict) for source in (detail.get("documents") or {}).get("considered", [])]
                proposals = TenderSourceItem.objects.filter(tender=tender, source_type="document_proposal", is_active=False).select_related("parent")
                self.stdout.write(json.dumps({"reused": True, "status": previous.status, "cost_rub": str(previous.total_cost), "card_path": reverse("tender_selection:detail", args=[tender.pk]),
                    "sources": [{"name": source.get("name"), "reading_status": source.get("reading_status"),
                                 "cached_text_chars": source.get("cached_text_chars"), "sent_text_chars": source.get("sent_text_chars"),
                                 "has_error": bool(source.get("error"))} for source in sources],
                    "pending_proposals": [{"name": item.original_text, "quantity": item.quantity, "unit": item.unit,
                                           "notification_position": (item.parent.metadata or {}).get("notification_index", -1) + 1 if item.parent else None,
                                           "relationship": item.metadata.get("relationship"), "quantity_per_parent": item.metadata.get("quantity_per_parent")}
                                          for item in proposals]}, ensure_ascii=False, default=str))
                return
            history = TenderComputeJob.objects.filter(tender=tender, version__startswith="v2-document-pilot")
            if history.filter(status__in=["preparing_input", "running", "queued"]).exists():
                raise CommandError("Another pilot is active; nothing was called")
            spent = history.aggregate(total=Sum("total_cost"))["total"] or Decimal("0")
            remaining = budget - spent
            if remaining <= 0:
                raise CommandError("Pilot budget is exhausted; nothing was called")
            old_proposals = set()
            for old_job in history.filter(completed_at__isnull=False):
                if any(detail.get("provider_call_happened") and not detail.get("usage")
                       for detail in old_job.diagnostics.get("enrichment", []) if isinstance(detail, dict)):
                    raise CommandError("Previous paid outcome is unknown; reconcile before another call")
                old_proposals.update(old_job.diagnostics.get("proposal_ids", []))
                if not old_job.diagnostics.get("proposal_ids"):
                    old_proposals.update(TenderSourceItem.objects.filter(
                        tender=tender, source_type="document_proposal", is_active=False,
                        created_at__gte=old_job.created_at, created_at__lte=old_job.completed_at,
                    ).values_list("pk", flat=True))
            job = TenderComputeJob.objects.create(tender=tender, version=version, trigger="operator_document_pilot", status=TenderComputeJob.Status.PREPARING_INPUT)
        enricher = GatewayDocumentEnricher(max_cost_rub=remaining)
        enricher.DOCUMENT_OUTPUT_TOKEN_LIMIT = options["max_output_tokens"]
        try:
            source_items = ingest_source_items(tender)
            quality = assess_quality(tender, source_items)
            result = enrich_suspicious_tender(tender, quality, enricher)
            state = result["state"]
            job.status = TenderComputeJob.Status.NEEDS_REVIEW if result["created"] else TenderComputeJob.Status.READY if state in {"no_data", "no_change"} else TenderComputeJob.Status.PARTIAL
            job.diagnostics = {"source_item_count": len(source_items), "document_proposal_count": len(result["created"]),
                               "enrichment_state": state, "enrichment": result["diagnostics"], "documents_only": True,
                               "proposal_ids": [item.pk for item in result["created"]], "pilot_limit_rub": str(budget), "spent_before_rub": str(spent)}
        except Exception as exc:
            job.status = TenderComputeJob.Status.PARTIAL
            job.error = str(exc)[:1000]
            job.diagnostics = {"enrichment": [enricher.diagnostics], "documents_only": True, "exception_type": type(exc).__name__}
        job.total_cost = Decimal(str(enricher.cost_rub or 0))
        job.completed_at = timezone.now()
        with transaction.atomic():
            replacement_ids = job.diagnostics.get("proposal_ids", [])
            superseded = TenderSourceItem.objects.filter(pk__in=old_proposals - set(replacement_ids),
                                                         tender=tender, source_type="document_proposal", is_active=False)
            if replacement_ids:
                job.diagnostics["superseded_pending_proposals"] = json.loads(json.dumps(list(superseded.values()), default=str))
            job.save(update_fields=["status", "diagnostics", "error", "total_cost", "completed_at", "updated_at"])
            if replacement_ids:
                superseded.delete()
        from tenders.document_enrichment import characteristic_display, effective_item_requirements, notification_quote_source
        from django.template.loader import render_to_string
        specification_checks = []
        for item in TenderSourceItem.objects.filter(pk__in=job.diagnostics.get("proposal_ids", [])).select_related("parent"):
            requirements = effective_item_requirements(item, strict=True)
            rows = [characteristic_display(row) for row in requirements.get("characteristics", [])]
            html = render_to_string("tender_selection/_tz.html", {"rows": rows})
            specification_checks.append({"name": item.original_text, "facts": len(rows),
                "original_black_rows": sum(not row["name_added"] for row in rows),
                "added_or_changed_blue_rows": sum(row["name_added"] for row in rows),
                "specification_sections": html.count('class="ts-item-tz"'),
                "compiled_reconciliation": bool(requirements.get("compiled_reconciliation")),
                "same_item_quote_eligible": notification_quote_source(item) is not None})
        considered = (enricher.diagnostics.get("documents") or {}).get("considered", [])
        self.stdout.write(json.dumps({"status": job.status, "proposal_count": job.diagnostics.get("document_proposal_count", 0),
                                     "reading_statuses": [doc.get("reading_status") for doc in considered],
                                     "outcome": enricher.diagnostics.get("outcome"), "model": enricher.model,
                                     "extraction": enricher.diagnostics.get("extraction"),
                                     "failure_reason": enricher.diagnostics.get("final_failure_reason"),
                                     "cost_rub": str(job.total_cost) if enricher.usage or not enricher.diagnostics.get("provider_call_happened") else None,
                                     "usage": enricher.usage, "specification_checks": specification_checks,
                                     "exception_type": job.diagnostics.get("exception_type"),
                                     "cumulative_cost_rub": str(spent + job.total_cost) if enricher.usage or not enricher.diagnostics.get("provider_call_happened") else None,
                                     "pending_proposals": [{"name": item.original_text, "quantity": item.quantity, "unit": item.unit,
                                          "notification_position": (item.parent.metadata or {}).get("notification_index", -1) + 1 if item.parent else None,
                                          "relationship": item.metadata.get("relationship"), "quantity_per_parent": item.metadata.get("quantity_per_parent")}
                                         for item in TenderSourceItem.objects.filter(pk__in=job.diagnostics.get("proposal_ids", [])).select_related("parent")]}, ensure_ascii=False, default=str))

    def verify_full_refresh(self, tender, budget, *, route_budget=None, items_only=False):
        """Operator acceptance uses the exact UI/assistant executor, never a second pipeline."""
        import os
        import time
        from contextlib import nullcontext
        from unittest.mock import patch
        from django.contrib.auth import get_user_model
        from tender_selection.services import refresh_document_analysis, tender_refresh_status_for
        from tenders.calculation_v2_pipeline import source_route_snapshots
        from tenders.models import ProcessDefinition

        user = get_user_model().objects.filter(is_superuser=True, is_active=True).order_by('pk').first()
        if not user:
            raise CommandError('No active administrator; nothing was called')
        if route_budget is not None and (not route_budget.is_finite() or not Decimal('0') < route_budget < budget or route_budget > Decimal('2')):
            raise CommandError('Route allocation must be positive, below total budget and at most 2 RUB')
        doc_limit = budget if items_only else min(Decimal('10'), budget - route_budget if route_budget is not None else budget * Decimal('0.8'))
        route_limit = min(Decimal('2'), budget - doc_limit)
        config = {'PSADMIN_ITEM_COLLECTION_ONLY': '1' if items_only else '0', 'CALCULATION_V2_INTAKE_MAX_COST_RUB': str(budget),
                  'CALCULATION_V2_DOCUMENT_MANUAL_MAX_COST_RUB': str(doc_limit),
                  'CALCULATION_V2_ROUTE_MAX_COST_RUB': str(route_limit)}
        first_routes = None
        with patch.dict(os.environ, config):
            for attempt in range(2):
                # The repeat may read caches only: a miss fails verification without billing.
                guard = patch('tenders.services._ai_gateway_json', side_effect=RuntimeError('Cache verification attempted another model call')) if attempt else nullcontext()
                with guard:
                    started = refresh_document_analysis(user, tender.pk)
                    deadline = time.monotonic() + 900
                    while True:
                        job = TenderComputeJob.objects.get(pk=started['job_id'])
                        if job.completed_at:
                            break
                        if time.monotonic() >= deadline:
                            raise CommandError('Refresh did not finish; no repeat was started')
                        time.sleep(1)
                status = tender_refresh_status_for(user, tender.pk)
                routes = source_route_snapshots(tender)
                route_ids = {key: (row['plan_id'], [step['id'] for step in row['steps']]) for key, row in routes.items()}
                report = {'full_refresh': True, 'cache_repeat': bool(attempt), 'job_id': job.pk,
                    'status': job.status, 'error': job.error, 'cost': status.get('cost'),
                    'steps': {name: {key: row.get(key) for key in ('state', 'model', 'usage', 'duration_ms', 'cost_rub', 'actual_cost_rub', 'billed_cache_read_tokens', 'billed_cache_write_tokens', 'reused_from', 'billing_request_id')} for name, row in job.diagnostics.get('stages', {}).items()},
                    'progress': status['progress'], 'document_reused': job.diagnostics.get('document_analysis_reused'),
                    'analysis_gaps': [{'stage': gap.get('stage'), 'reason': gap.get('reason')} for gap in job.diagnostics.get('analysis_gaps', [])],
                    'active_stages': ProcessDefinition.objects.filter(is_active=True).count(),
                    'routes': {key: {'state': row['state'], 'step_count': len(row['steps']),
                                    'has_question': bool(row.get('question'))} for key, row in routes.items()}}
                self.stdout.write(json.dumps(report, ensure_ascii=False, default=str))
                complete = all(job.diagnostics.get('stages', {}).get(name, {}).get('state') == 'complete'
                    and job.diagnostics['stages'][name].get('outcome') != 'source_only'
                    for name in (('documents', 'source_reading', 'source_binding', 'tz') if items_only else ('documents', 'structure', 'national_regime', 'tz', 'routing')))
                gaps = [gap for gap in job.diagnostics.get('analysis_gaps', []) if not items_only or gap.get('stage') != 'source_binding']
                if not complete or gaps or job.status not in {'ready', 'needs_review'} or (not items_only and (not routes or any(row['state'] not in {'ready', 'needs_review'} for row in routes.values()))):
                    raise CommandError('Full refresh failed; no paid repeat was started')
                if attempt and (job.total_cost or (not items_only and route_ids != first_routes)):
                    raise CommandError('Cached repeat changed routes or incurred model cost')
                first_routes = route_ids
