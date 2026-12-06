"""Direct EIS compact index and working-card admission.
Preserves existing cards/manual decisions; no network/AI calls.
"""
from decimal import Decimal, InvalidOperation
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from .models import Tender, TenderHistory, EisIntakeSettings
from .eis_intake_rules import LocalFilter, default_rules, default_scope, rules_version
from .intake_registry import adapter_for, selected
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
    "okpd2_unknown":"ОКПД2 не подтверждён",
    "needs_details":"Ожидает подтверждения реквизитов",
    "law_unknown":"Закон не подтверждён",
    "primary_scope":"Вне первичного фильтра",
    "identity_conflict":"Номер уже существует у другого источника",
    "source_unavailable":"Нет в последнем полном списке источника",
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
    facts={"source":Tender.EIS,"law":"fz44","number":number,"title":str(card.get("title") or ""),"item_names":[str(it["name"]) for it in items if it.get("name")],
           "okpd2":sorted({str(code) for it in items for code in (it.get("okpd2_codes") or ([it["code"]] if it.get("code") else []))}),"price":str(price) if price is not None else None,
           "deadline":(card.get("dates") or {}).get("collect_end"),"published":_dt(date),"revision":revision,"region":int(region),
           "purchase_type":payload["doc_type"],"customer_inn":str((card.get("customer") or {}).get("inn") or ""),
           "url":str(card.get("eis_href") or "")}
    return facts,payload

def compact(facts):
    result={"item_names":facts["item_names"],"revision":facts.get("revision",0),"published":facts["published"].isoformat() if facts.get("published") else None,"parser_version":INDEX_PARSER_VERSION}
    for key in ("fingerprint","needs_details","provider_data"):
        if key in facts:result[key]=facts[key]
    return result

def without_items(index):
    # Keep version/publication metadata: an old duplicate cannot resurrect
    # a closed notice; a newer notice restores the index in observe().
    return {key:value for key,value in index.items() if key != "item_names"}

def expired_unadmitted(now):
    return TenderHistory.objects.filter(
        tender__isnull=True, decision_source="auto",
        own_funnel=False, was_opened=False,
        eis_observed_at__isnull=False, collecting_finished_at__lte=now,
        eis_index__has_key="item_names",
    ).filter(Q(filtered_out=True)|Q(reason_code="needs_details"),outcome_status="")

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
            fields_to_save=["eis_index"]
            if history.reason_code=="needs_details":
                history.reason_code="expired";history.reason_text=REASONS["expired"];history.filtered_out=True
                fields_to_save+=["reason_code","reason_text","filtered_out"]
            history.save(update_fields=fields_to_save)
            removed += 1
    return removed

def history_facts(history):
    return {"source":history.source,"law":history.law,"fingerprint":history.eis_index.get("fingerprint"),"needs_details":history.eis_index.get("needs_details",False),"provider_data":history.eis_index.get("provider_data",{}),"number":history.purchase_number,"title":history.title,"item_names":history.eis_index.get("item_names",[]),
            "okpd2":history.okpd2,"price":history.max_price,"deadline":history.collecting_finished_at,
            "published":history.published_at,"revision":history.eis_index.get("revision",0),"region":history.region,
            "purchase_type":history.purchase_type,"customer_inn":history.customer_inn,"url":history.source_url}

def fields(facts, now):
    return dict(title=facts["title"],object_info=facts["title"],max_price=facts["price"],customer_inn=facts["customer_inn"],
                region=facts["region"],purchase_type=facts["purchase_type"],okpd2=facts["okpd2"],
                published_at=facts["published"],collecting_finished_at=facts["deadline"],eis_url=facts["url"],
                last_pulled_at=now)

def selection_version(rule, scope):
    """One persisted revision for every local selection setting."""
    return rules_version({"selection": 2, "rules": rule.rules, "scope": {**default_scope(), **scope}})


def unworked_incoming():
    return Q(tender__status=Tender.NEW, tender__review=Tender.UNREVIEWED,
             tender__outcome_status=Tender.OUTCOME_DRAFT, tender__estimates__isnull=True)


def eligible_index():
    # own_funnel/was_opened are historical facts, not a user selection.
    return (Q(tender__isnull=True, own_funnel=False, was_opened=False, outcome_status="")
            | unworked_incoming())


def apply_decision(history,facts,rule,now,payload=None,scope=None):
    scope=scope or default_scope()
    # Missing provider details must not be misclassified as an OKPD mismatch.
    # Only preliminarily suitable records request enrichment.
    effective=LocalFilter({**rule.rules,"okpd2":[]}) if facts.get("needs_details") else rule
    reason,hits=effective.decide(facts,now)
    if not selected(scope, history.source) or not adapter_for(history.source).accepts(facts,scope):
        reason="primary_scope"
    elif not reason and facts.get("needs_details"):
        reason="needs_details"
    elif not reason and history.law not in dict(Tender.LAW_CHOICES):
        reason="law_unknown"
    if not reason and Tender.objects.filter(law=history.law,purchase_number=facts["number"]).exclude(source=history.source).exists():
        reason="identity_conflict"
    history.rule_version=selection_version(rule,scope)
    history.plus_hits=hits["title_plus"]+hits["items_plus"]
    history.minus_hits=hits["title_minus"]+hits["items_minus"]
    history.filter_snapshot={"intake":{"source":history.source,"admitted":not reason},"hits":hits}
    history.decision_source="auto"
    history.decision_at=now
    history.reason_code=reason
    history.reason_text=REASONS.get(reason,"")
    history.filtered_out=None if reason=="needs_details" else bool(reason)
    if history.tender_id:
        # Keep the card and all saved data. The incoming list reads this
        # same admission decision; changing filters never archives a card.
        history.save(update_fields=["rule_version","plus_hits","minus_hits","filter_snapshot",
            "decision_source","decision_at","reason_code","reason_text","filtered_out"])
        return "excluded" if reason else "admitted"
    if reason:
        history.status=Tender.DISMISSED
        history.own_funnel=False
        # Preserve original exclusion reason and version, but discard the
        # searchable item names once the confirmed application deadline passes.
        if facts.get("deadline") is not None and facts["deadline"] <= now:
            history.eis_index = without_items(history.eis_index)
        history.save()
        return "needs_details" if reason=="needs_details" else "excluded"
    values=fields(facts,now)
    if payload is not None:
        values.update(notification_raw=payload,notification_checked_at=now,notification_error="")
    tender=Tender.objects.create(source=history.source,law=history.law,purchase_number=facts["number"],first_seen_at=now,**values)
    # Tender.save links the same history row. Refresh before persisting decision
    # to avoid overwriting the saved identity or lifecycle metadata.
    TenderHistory.objects.filter(pk=history.pk).update(rule_version=history.rule_version,
        plus_hits=history.plus_hits,minus_hits=history.minus_hits,filter_snapshot=history.filter_snapshot,
        decision_source="auto",decision_at=now,reason_code="",reason_text="",filtered_out=False,
        eis_index=compact(facts),eis_observed_at=history.eis_observed_at)
    return "admitted"

@transaction.atomic
def observe(facts,payload,rule):
    now=timezone.now()
    facts={**facts,"source":facts.get("source",Tender.EIS),"law":facts.get("law","fz44")}
    identity=dict(source=facts["source"],law=facts["law"],purchase_number=facts["number"])
    # Snapshot sources may initially lack legal basis. Keep the same index row
    # when detail confirms it, instead of inventing a law or creating duplicates.
    history=None
    if facts.get("fingerprint"):
        candidates=list(TenderHistory.objects.select_for_update().filter(source=facts["source"],purchase_number=facts["number"]).order_by("-own_funnel","pk")[:2])
        if len(candidates)>1:
            return "identity_conflict"
        if candidates:
            history=candidates[0]
            if facts.get("enrichment") and history.eis_index.get("fingerprint")!=facts["fingerprint"]:
                return "stale"
            if history.law in dict(Tender.LAW_CHOICES):
                if facts["law"] in dict(Tender.LAW_CHOICES) and facts["law"]!=history.law:
                    return "identity_conflict"
                facts["law"]=history.law
            elif facts["law"] in dict(Tender.LAW_CHOICES):
                history.law=facts["law"]
                history.save(update_fields=["law"])
            identity["law"]=history.law
    if history is None:
        history,_=TenderHistory.objects.select_for_update().get_or_create(**identity,defaults={"own_funnel":False})
    existing=Tender.objects.filter(**identity).first()
    if facts.get("fingerprint"):
        old=history.eis_index
        if facts.get("enrichment") and old.get("fingerprint")!=facts["fingerprint"]:
            return "stale"
        if old.get("fingerprint")==facts["fingerprint"] and not (old.get("needs_details") and not facts.get("needs_details")) and old.get("provider_data",{}).get("present",True):
            return "duplicate"
    elif history.eis_index:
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
        if payload is not None:
            existing.notification_raw=payload
            existing.notification_checked_at=now
            existing.notification_error=""
        existing.save()
        # Fresh provider facts are judged by exactly the same selection rules.
        history.refresh_from_db()
        if history.decision_source == "auto" and TenderHistory.objects.filter(pk=history.pk).filter(unworked_incoming()).exists():
            config=EisIntakeSettings.objects.select_for_update().get(pk=1)
            current=LocalFilter(config.rules)
            apply_decision(history,facts,current,now,scope={**default_scope(),**config.scope})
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
    if not config.enabled or not selected(config.scope,history.source) or not adapter_for(history.source).authorized(config.controller):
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
    import os
    if os.getenv("PSADMIN_MANUAL_DEADLINE") and current.version!=rule.version:
        history.rule_version="";history.decision_source="auto";history.filtered_out=True
        history.reason_code="collection_paused";history.save()
        return "excluded"
    return apply_decision(history,facts,current,now,payload,scope={**default_scope(),**config.scope})

def replay_one(pk,rule):
    with transaction.atomic():
        history=TenderHistory.objects.select_for_update().get(pk=pk)
        if (history.decision_source!="auto" or "item_names" not in history.eis_index
                or (history.collecting_finished_at is not None and history.collecting_finished_at <= timezone.now())
                or not TenderHistory.objects.filter(pk=pk).filter(eligible_index()).exists()):
            return "protected"
        config=EisIntakeSettings.objects.select_for_update().get(pk=1)
        scope={**default_scope(),**config.scope}
        current=LocalFilter(config.rules)
        if history.rule_version==selection_version(current,scope):
            return "protected"
        # A local decision on an existing incoming card does not require
        # permission to collect new records from its upstream source.
        if not history.tender_id and (not config.enabled or not selected(scope,history.source)
                or not adapter_for(history.source).authorized(config.controller)):
            return "paused"
        return apply_decision(history,history_facts(history),current,timezone.now(),scope=scope)


def replay(rule,scope,source=None):
    """One local replay for indexed exclusions and unworked incoming cards."""
    from .intake_registry import adapters
    scope={**default_scope(),**scope}
    version=selection_version(rule,scope)
    query=TenderHistory.objects.filter(
        source__in=[a.key for a in adapters() if source is None or source==a.key],
        decision_source="auto", eis_observed_at__isnull=False,
        eis_index__has_key="item_names",
    ).filter(eligible_index()).filter(
        Q(collecting_finished_at__gt=timezone.now())|Q(collecting_finished_at__isnull=True)
    ).exclude(rule_version=version)
    # Do not repeatedly lock excluded records of a disabled source.
    cfg=EisIntakeSettings.load()
    allowed=[a.key for a in adapters() if cfg.enabled and selected(scope,a.key) and a.authorized(cfg.controller)]
    query=query.filter(Q(tender__isnull=False)|Q(source__in=allowed))
    # Prioritize the cards that are already visible to users, without changing
    # the selection rule or resetting its persisted version.
    for pk in query.order_by(F("tender_id").asc(nulls_last=True), "pk").values_list("pk",flat=True).iterator(chunk_size=200):
        replay_one(pk,rule)
