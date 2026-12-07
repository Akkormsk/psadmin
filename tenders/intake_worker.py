"""Budgeted consumer for the existing durable intake jobs; no separate analyser."""
from decimal import Decimal
from copy import copy
from datetime import timedelta
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from tender_selection.models import FilterSettings
from .models import TenderComputeJob
from .calculation_v2 import claim_next_job

ACTIVE = {'running', 'preparing_input', 'routing', 'preparing'}


def intake_heartbeat_timeout():
    return timedelta(seconds=settings.CALCULATION_V2_INTAKE_HEARTBEAT_TIMEOUT_SECONDS)


def interrupted_job_snapshot(job, *, now=None):
    """Resolve a lost intake heartbeat without changing saved evidence during reads."""
    now = now or timezone.now()
    if (job is None or job.status not in ACTIVE or not job.diagnostics.get('intake_refresh')
            or job.updated_at >= now - intake_heartbeat_timeout()):
        return job
    snapshot = copy(job)
    stages = job.diagnostics.get('stages') or {}
    snapshot.diagnostics = {**job.diagnostics,
        'billing_uncertain': bool(job.diagnostics.get('billing_uncertain')) or any(
            stage.get('state') == 'running' and stage.get('provider_call_happened') is not False
            for stage in stages.values()),
        'refresh': {**job.diagnostics.get('refresh', {}), 'failed': True},
        'stages': {name: {**stage, 'state': 'failed', 'outcome': 'worker_interrupted'}
            if stage.get('state') == 'running' else stage for name, stage in stages.items()},
    }
    snapshot.status, snapshot.completed_at = 'partial', job.updated_at
    snapshot.error = {'class': 'WorkerInterrupted',
        'message': 'Обновление прервано: нет подтверждения работы. Полученные результаты сохранены. Повторный запуск — только по вашему решению.',
        'retryable': True}
    return snapshot


def save_interrupted_job(job, *, now=None):
    snapshot = interrupted_job_snapshot(job, now=now)
    if snapshot is job:
        return False
    from .analysis_presentation import _job_analysis_cost
    job.status, job.error, job.diagnostics = snapshot.status, snapshot.error, snapshot.diagnostics
    job.total_cost = Decimal(str(_job_analysis_cost(snapshot).get('known_rub') or job.total_cost or 0))
    job.completed_at = now or timezone.now()
    job.save(update_fields=['status', 'error', 'diagnostics', 'total_cost', 'completed_at', 'updated_at'])
    return True


def _held_cost(rows):
    total = Decimal('0')
    for row in rows:
        actual = Decimal(str(row['total_cost'] or 0))
        reserved = Decimal(str(row.get('diagnostics__auto_reservation_rub') or row.get('diagnostics__max_total_cost_rub') or 0))
        total += max(actual, reserved) if row['status'] in ACTIVE or row.get('diagnostics__billing_uncertain') else actual
    return total


def _spending(queryset):
    return _held_cost(queryset.values('total_cost', 'status', 'diagnostics__auto_reservation_rub', 'diagnostics__max_total_cost_rub', 'diagnostics__billing_uncertain'))


def _flow_jobs(root):
    return TenderComputeJob.objects.filter(Q(pk=root) | Q(diagnostics__refresh_root_id=root))


@transaction.atomic
def claim_budgeted_job(daily_budget):
    daily_budget = Decimal(str(daily_budget))
    if not daily_budget.is_finite() or daily_budget <= 0:
        return None
    FilterSettings.load()
    FilterSettings.objects.select_for_update().get(pk=1)
    job = TenderComputeJob.objects.select_for_update(skip_locked=True).filter(status='queued', diagnostics__intake_refresh=True).order_by('created_at','pk').first()
    if not job:
        return None
    root = job.diagnostics.get('refresh_root_id') or job.pk
    from .gateway_budget import optional_cost_limit, remaining_cost_limit, minimum_cost_limit
    flow_limit = optional_cost_limit(job.diagnostics.get('refresh_flow_limit_rub'))
    available_flow = remaining_cost_limit(flow_limit, _spending(_flow_jobs(root)))
    if available_flow is not None and available_flow <= 0:
        job.status, job.error = 'partial', {'class': 'BudgetLimit', 'message': 'Исчерпан лимит обновления; полученные данные сохранены.', 'retryable': False}
        job.completed_at = timezone.now()
        job.save(update_fields=['status','error','completed_at','updated_at'])
        return None
    today = str(timezone.localdate())
    available_day = daily_budget - _spending(TenderComputeJob.objects.filter(diagnostics__auto_budget_date=today))
    cap = minimum_cost_limit(available_flow, max(Decimal('0'), available_day))
    if cap <= 0:
        return None
    claimed = claim_next_job(job_id=job.pk)
    if not claimed or claimed.pk != job.pk:
        raise RuntimeError('Intake claim changed under the budget lock')
    claimed.diagnostics.update(refresh_root_id=root, refresh_flow_limit_rub=str(flow_limit) if flow_limit is not None else None,
        auto_budget_date=today, auto_reservation_rub=str(cap), max_total_cost_rub=str(cap),
        refresh_started_at=claimed.diagnostics.get('refresh_started_at') or claimed.created_at.isoformat())
    claimed.save(update_fields=['diagnostics','updated_at'])
    return claimed


def _coverage(job):
    from .calculation_v2_pipeline import closed_stage_records
    covered = set()
    covered.update(('source_reading', key) for key in job.diagnostics.get('source_reading', {}).get('records', {}))
    covered.update(('routing', key) for key in job.diagnostics.get('routing', {}).get('completed_component_ids', []))
    for name, stage in job.diagnostics.get('stages', {}).items():
        if stage.get('partial_window') and stage.get('state') in {'complete', 'pending_validation'}:
            covered.add(('source_window', stage.get('input_fingerprint') or name))
        phase = name.split(':', 1)[0]
        if phase not in {'structure','national_regime','tz'} or stage.get('outcome') == 'source_only':
            continue
        field, kind = ('source_id', int) if phase == 'structure' else ('key', str)
        rows = stage.get('result') if stage.get('state') in {'complete','pending_validation'} else closed_stage_records((stage.get('incomplete_response') or {}).get('content'))
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and type(row.get(field)) is kind:
                covered.add((phase, row[field]))
    return covered


@transaction.atomic
def queue_continuation(job, *, interrupted=False):
    if interrupted and job.trigger == 'manual_document_refresh':
        return None
    if job.attempt_count >= 3:
        return None
    stages = list(job.diagnostics.get('stages', {}).values()) + [job.diagnostics.get('routing', {})]
    budget_limited = any((stage.get('provider_call_happened') is False and stage.get('reserved_cost_rub') is not None)
        or (stage.get('incomplete_response') or {}).get('finish_reason') in {'length', 'max_tokens'} for stage in stages)
    parent_id = job.diagnostics.get('continuation_of')
    parent = TenderComputeJob.objects.filter(pk=parent_id).first() if parent_id else None
    if not interrupted and (not budget_limited or not _coverage(job) - (_coverage(parent) if parent else set())):
        return None
    from tender_selection.models import Tender
    tender = Tender.objects.select_for_update().get(pk=job.tender_id)
    if job.trigger != 'manual_document_refresh' and tender.status == Tender.DISMISSED:
        return None
    if TenderComputeJob.objects.filter(tender_id=job.tender_id, status__in=ACTIVE | {'queued'}).exclude(pk=job.pk).exists():
        return None
    root = job.diagnostics.get('refresh_root_id') or job.pk
    allowed = {key: job.diagnostics[key] for key in ('requested_by', 'routes_only','acceptance_run','refresh_flow_limit_rub','refresh_started_at') if key in job.diagnostics}
    return TenderComputeJob.objects.create(tender_id=job.tender_id, version=job.version, trigger=job.trigger,
        attempt_count=job.attempt_count, diagnostics={**allowed, 'intake_refresh': True,
            'refresh_root_id': root, 'continuation_of': job.pk, 'refresh_started_at': allowed.get('refresh_started_at') or job.created_at.isoformat(),
            'refresh': {'stage': 'queued', 'label': 'Продолжаем обновление…'}})


@transaction.atomic
def recover_interrupted_jobs(*, now=None):
    now = now or timezone.now()
    count = 0
    for job in TenderComputeJob.objects.select_for_update(skip_locked=True).filter(status__in=ACTIVE, diagnostics__intake_refresh=True, updated_at__lt=now-intake_heartbeat_timeout()):
        if save_interrupted_job(job, now=now):
            count += bool(queue_continuation(job, interrupted=True))
    return count


def run_budgeted_job(daily_budget):
    if Decimal(str(daily_budget)) <= 0:
        return None
    recover_interrupted_jobs()
    job = claim_budgeted_job(daily_budget)
    if not job:
        return None
    from tender_selection.services import _run_document_analysis
    _run_document_analysis(job.pk)
    job.refresh_from_db()
    queue_continuation(job)
    return job
