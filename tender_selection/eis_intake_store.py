"""Direct EIS compact index and working-card admission.
Preserves existing cards/manual decisions; no network/AI calls.
"""
from decimal import Decimal, InvalidOperation
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from .models import Tender, TenderHistory, EisIntakeSettings
from .eis_intake_rules import LocalFilter, default_rules, eis_selected
from .notification import parse_notification, _dt
from .eis_source import _object

INDEX_PARSER_VERSION=2

REASONS={
    "minus_words":"Совпало минус-слово",
    "no_plus_match":"Нет совпадения с плюс-словами",
    "expired":"Срок подачи истёк",
    "deadline_unknown":"Срок подачи не подтверждён",
    "price":"НМЦК вне диапазона",
    "price_unknown":"НМЦК не подтверждена",
    "okpd2":"ОКПД2 не совпадает",
}

def notice_facts(node, region):
    source=_object(node)
    common=source.get("commonInfo") or {}
    number=str(common.get("purchaseNumber") or source.get("purchaseNumber") or "")
    if not number or len(number)>40:
        raise ValueError("notice without valid purchase number")
    date=common.get("publishDTInEIS") or common.get("publishDate") or source.get("publishDate") or ""
    if not _dt(date):
        raise ValueError("notice without valid publication timestamp")
    payload={"doc_type":node.tag.rsplit("}",1)[-1],"published_at":date,"source":source}
    card=parse_notification(payload)
    try:
        revision=int(source.get("versionNumber") or common.get("versionNumber") or source.get("version") or 0)
    except (ValueError,TypeError):
        revision=0
    items=card.get("items") or []
    price=(card.get("money") or {}).get("max_price")
    try:
        price=Decimal(str(price)) if price not in ("",None) else None
        if price is not None and (not price.is_finite() or price<0 or price>=Decimal("100000000000000")):
            price=None
    except (InvalidOperation,ValueError):
        price=None
    facts={"number":number,"title":str(card.get("title") or ""),"item_names":[str(it["name"]) for it in items if it.get("name")],
           "okpd2":sorted({str(code) for it in items for code in (it.get("okpd2_codes") or ([it["code"]] if it.get("code") else []))}),"price":str(price) if price is not None else None,
           "deadline":(card.get("dates") or {}).get("collect_end"),"published":_dt(date),"revision":revision,"region":int(region),
           "purchase_type":payload["doc_type"],"customer_inn":str((card.get("customer") or {}).get("inn") or ""),
           "url":str(card.get("eis_href") or "")}
    return facts,payload

def compact(facts):
    return {"item_names":facts["item_names"],"revision":facts["revision"],"published":facts["published"].isoformat(),"parser_version":INDEX_PARSER_VERSION}

def without_items(index):
    # Keep version/publication metadata: an old duplicate cannot resurrect
    # a closed notice; a newer notice restores the index in observe().
    return {key:value for key,value in index.items() if key != "item_names"}

def expired_unadmitted(now):
    return TenderHistory.objects.filter(
        source=Tender.EIS, tender__isnull=True, decision_source="auto",
        own_funnel=False, was_opened=False, filtered_out=True,
        eis_observed_at__isnull=False, collecting_finished_at__lte=now,
        eis_index__has_key="item_names",
    ).filter(outcome_status="")

def prune_expired_index(now=None):
    """Trim only expired, automatically excluded, never-worked records.
    Recheck under the same history lock as observe/replay to protect extensions.
    Unknown deadlines retain their index; no arbitrary retention period.
    """
    now = now or timezone.now()
    removed = 0
    for pk in expired_unadmitted(now).values_list("pk",flat=True).iterator(chunk_size=200):
        with transaction.atomic():
            history = expired_unadmitted(now).select_for_update().filter(pk=pk).first()
            if history is None:
                continue
            history.eis_index = without_items(history.eis_index)
            history.save(update_fields=["eis_index"])
            removed += 1
    return removed

def history_facts(history):
    return {"number":history.purchase_number,"title":history.title,"item_names":history.eis_index.get("item_names",[]),
            "okpd2":history.okpd2,"price":history.max_price,"deadline":history.collecting_finished_at,
            "published":history.published_at,"revision":history.eis_index.get("revision",0),"region":history.region,
            "purchase_type":history.purchase_type,"customer_inn":history.customer_inn,"url":history.source_url}

def fields(facts, now):
    return dict(title=facts["title"],object_info=facts["title"],max_price=facts["price"],customer_inn=facts["customer_inn"],
                region=facts["region"],purchase_type=facts["purchase_type"],okpd2=facts["okpd2"],
                published_at=facts["published"],collecting_finished_at=facts["deadline"],eis_url=facts["url"],
                last_pulled_at=now)

def apply_decision(history,facts,rule,now,payload=None):
    reason,hits=rule.decide(facts,now)
    history.rule_version=rule.version
    history.plus_hits=hits["title_plus"]+hits["items_plus"]
    history.minus_hits=hits["title_minus"]+hits["items_minus"]
    history.filter_snapshot={"intake":{"source":"eis","admitted":not reason},"hits":hits}
    history.decision_source="auto"
    history.decision_at=now
    history.reason_code=reason
    history.reason_text=REASONS.get(reason,"")
    history.filtered_out=bool(reason)
    if reason:
        history.status=Tender.DISMISSED
        history.own_funnel=False
        # Preserve original exclusion reason and version, but discard the
        # searchable item names once the confirmed application deadline passes.
        if facts.get("deadline") is not None and facts["deadline"] <= now:
            history.eis_index = without_items(history.eis_index)
        history.save()
        return "excluded"
    values=fields(facts,now)
    if payload is not None:
        values.update(notification_raw=payload,notification_checked_at=now,notification_error="")
    tender=Tender.objects.create(source=Tender.EIS,law="fz44",purchase_number=facts["number"],first_seen_at=now,**values)
    # Tender.save links the same history row. Refresh before persisting decision
    # to avoid overwriting the saved identity or lifecycle metadata.
    TenderHistory.objects.filter(pk=history.pk).update(rule_version=rule.version,
        plus_hits=history.plus_hits,minus_hits=history.minus_hits,filter_snapshot=history.filter_snapshot,
        decision_source="auto",decision_at=now,reason_code="",reason_text="",filtered_out=False,
        eis_index=compact(facts),eis_observed_at=history.eis_observed_at)
    return "admitted"

@transaction.atomic
def observe(facts,payload,rule):
    now=timezone.now()
    identity=dict(source=Tender.EIS,law="fz44",purchase_number=facts["number"])
    # Per-record row locking and unique identity make retries idempotent.
    history,_=TenderHistory.objects.select_for_update().get_or_create(**identity,defaults={"own_funnel":False})
    existing=Tender.objects.filter(**identity).first()
    if history.eis_index:
        previous=(int(history.eis_index.get("revision",0)),_dt(history.eis_index.get("published")))
        current=(facts["revision"],facts["published"])
        if previous[1] is not None and current<=previous:
            # A corrected parser can repair the same provider revision, but
            # never overwrite a newer revision or resurrect a pruned index.
            old=history.eis_index
            repair=(current==previous and old.get("parser_version",1)<INDEX_PARSER_VERSION
                    and "item_names" in old
                    and (not old["item_names"] or not history.title
                         or (history.collecting_finished_at is None and facts["deadline"] is not None))
                    and bool(facts["item_names"]) and bool(facts["title"])
                    and (history.collecting_finished_at is None or facts["deadline"] is not None))
            if not repair:
                return "duplicate"
    elif existing and existing.notification_raw:
        old=existing.notification_raw.get("source") or {}
        common=old.get("commonInfo") or {}
        try:
            revision=int(old.get("versionNumber") or common.get("versionNumber") or old.get("version") or 0)
        except (TypeError,ValueError):
            revision=0
        old_date=_dt(existing.notification_raw.get("published_at")) or existing.published_at
        if old_date and (facts["revision"],facts["published"])<(revision,old_date):
            return "duplicate"
    if history.eis_observed_at is None:
        history.eis_observed_at=now
    history.eis_index=compact(facts)
    history.last_seen_at=now
    if history.first_seen_at is None:
        history.first_seen_at=now
    history.save(update_fields=["eis_index","eis_observed_at","last_seen_at","first_seen_at"])
    if existing:
        # Refresh authoritative notice facts without changing status, review,
        # manual decisions, calculations, outcomes or history of prior work.
        for key,value in fields(facts,now).items():
            if value not in (None,"",[]):
                setattr(existing,key,value)
        existing.notification_raw=payload
        existing.notification_checked_at=now
        existing.notification_error=""
        existing.save()
        return "updated"
    # A previously manually processed/dismissed detached history is protected.
    if history.decision_source=="manual" or history.was_opened or history.outcome_status or history.own_funnel:
        return "protected"
    for key,value in {"title":facts["title"],"max_price":facts["price"],"okpd2":facts["okpd2"],
                      "customer_inn":facts["customer_inn"],"region":facts["region"],"purchase_type":facts["purchase_type"],
                      "source_url":facts["url"],"published_at":facts["published"],"collecting_finished_at":facts["deadline"]}.items():
        setattr(history,key,value)
    history.save()
    # Serialize admission with settings saves so an in-flight old rule cannot
    # admit a card after a user closes the faucet.
    config=EisIntakeSettings.objects.select_for_update().get(pk=1)
    if not config.enabled or not eis_selected(config.scope):
        # Persisted index is replayed later, not admitted while paused.
        history.rule_version=""
        history.decision_source="auto"
        history.filtered_out=True
        history.reason_code="collection_paused"
        history.reason_text="Приём приостановлен"
        if facts.get("deadline") is not None and facts["deadline"] <= now:
            history.eis_index=without_items(history.eis_index)
        history.save()
        return "excluded"
    current=LocalFilter({**default_rules(),**config.rules})
    return apply_decision(history,facts,current,now,payload)

def replay_one(pk,rule):
    with transaction.atomic():
        history=TenderHistory.objects.select_for_update().get(pk=pk)
        if (history.tender_id or history.decision_source!="auto" or history.was_opened
                or history.own_funnel or history.outcome_status or history.rule_version==rule.version
                or "item_names" not in history.eis_index
                or (history.collecting_finished_at is not None and history.collecting_finished_at <= timezone.now())):
            return "protected"
        config=EisIntakeSettings.objects.select_for_update().get(pk=1)
        if not config.enabled or not eis_selected(config.scope):
            return "paused"
        current=LocalFilter({**default_rules(),**config.rules})
        if history.rule_version==current.version:
            return "protected"
        return apply_decision(history,history_facts(history),current,timezone.now())

def replay(rule,scope):
    if not eis_selected(scope):
        return
    # Initial backfill depth is not an expiry date for already collected notices.
    query=TenderHistory.objects.filter(source=Tender.EIS,law="fz44",tender__isnull=True,
        decision_source="auto",own_funnel=False,was_opened=False,outcome_status="",
        eis_observed_at__isnull=False,eis_index__has_key="item_names"
    ).filter(Q(collecting_finished_at__gt=timezone.now())|Q(collecting_finished_at__isnull=True)).exclude(rule_version=rule.version)
    if scope["regions"]:
        query=query.filter(region__in=[int(x) for x in scope["regions"]])
    query=query.filter(purchase_type__in=scope["methods"])
    for pk in query.values_list("pk",flat=True).iterator(chunk_size=200):
        if not EisIntakeSettings.objects.filter(pk=1,enabled=True).exists():
            break
        replay_one(pk,rule)
