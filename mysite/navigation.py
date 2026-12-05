"""Structural navigation shared by every PSADMIN page.

No referrer, browser history, or database lookup determines a parent.
The URL coverage test requires every first-party endpoint to be classified.
"""
from urllib.parse import urlencode

from django.urls import reverse


# (display name, default parent route). Dynamic relationships below use
# objects already loaded and authorized by the page's view.
PAGES = {
    "index": ("Главная", None),
    "data": ("Данные", "index"),
    "account": ("Мой аккаунт", "index"),
    "calculator_home": ("Калькулятор", "index"),
    "calculator_estimate": ("Расчёт", "calculator_home"),
    "calculator_estimate_create": ("Расчёт", "calculator_home"),
    "calculator_estimate_save": ("Расчёт", "calculator_home"),
    "cash_home": ("Финансы", "index"),
    "transaction_create": ("Новая операция", "cash_home"),
    "transaction_update": ("Операция", "cash_home"),
    "reconcile": ("Сверка остатков", "cash_home"),
    "audit_log": ("История изменений", "cash_home"),
    "finance:calculation": ("Зарплата", "index"),
    "finance:manager_settings": ("Настройки сотрудников", "finance:calculation"),
    "finance:expenses": ("Постоянные расходы", "payroll:index"),
    "payroll:index": ("Финансовый учёт", "index"),
    "tender_selection:list": ("Тендеры", "index"),
    "tender_selection:settings": ("Настройки подбора", "tender_selection:list"),
    "tender_selection:evaluation_settings": ("Настройки аналитики", "tender_selection:list"),
    "tender_selection:word_audit": ("Аудит слов", "tender_selection:settings"),
    "tender_selection:archive": ("Архив", "tender_selection:list"),
    "tender_selection:detail": ("Тендер", "tender_selection:list"),
    "workboard_list": ("Доски", "index"),
    "workboard_task_detail": ("Задача", "workboard_list"),
    "tender_home": ("Расчёты", "index"),
    "tender_estimate": ("Расчёт заказа", "tender_home"),
    "tender_pipeline_home": ("Расчёт тендера", "tender_selection:list"),
    "tender_pipeline_estimate": ("Расчёт тендера", "tender_selection:detail"),
    "tender_worklist_estimate": ("Расчёт тендера", "tender_home"),
    "cascade_lab": ("Лаборатория каскада", "tender_home"),
    "provider_list": ("База подрядчиков", "data"),
    "provider_create": ("Добавить подрядчика", "provider_list"),
    "provider_detail": ("Контрагент", "data"),
    "provider_knowledge_review": ("Проверка информации", "provider_detail"),
    "provider_calculator": ("Калькулятор контрагента", "provider_detail"),
    "tender_tree_debug": ("Диагностика дерева", "tender_selection:detail"),
}

# JSON, file/fragment responses, redirects and write-only actions are not pages.
NON_PAGES = frozenset("""
account_avatar account_background user_avatar
calculator_estimate_duplicate calculator_estimate_delete calculator_estimates_bulk
transaction_delete bank_sync_now bank_webhook bank_payment_toggle
finance:dashboard finance:orders_create finance:orders_update finance:orders_delete
workboard_create workboard_column_create workboard_task_create workboard_tender_add
workboard_task_edit workboard_task_import workboard_card_move workboard_card_delete
assistant_console assistant_conversations assistant_conversations_clear assistant_conversation_new
assistant_conversation_detail assistant_conversation_link assistant_conversation_export
assistant_conversation_debug assistant_conversation_message assistant_conversation_attachment assistant_conversation_action_confirm
cascade_lab_execute cascade_lab_preset_save cascade_lab_activate
tender_knowledge_sync tender_catalog_sync gifts_import_test gifts_raw_sample oasis_import_test
tender_import_preview tender_ai_import_preview tender_document_inspect tender_document_preview
tender_requirements_preview tender_production_route_preview tender_production_route_status
tender_reopen_production_hypothesis tender_revise_production_hypothesis tender_confirm_proposed_stage
tender_select_catalog_product tender_add_calculation_source tender_confirm_production_type
tender_drop_requirement_skip_rule tender_production_base provider_workspace
tender_production_counterparty_draft tender_production_counterparty_confirm
tender_production_feedback_draft tender_production_feedback_confirm
tender_drop_lesson tender_drop_route_knowledge tender_calculator_knowledge_proposal
tender_estimate_create tender_estimate_save tender_estimate_duplicate tender_estimate_delete order_estimate_status tender_estimate_legacy
tender_pipeline_estimate_create tender_pipeline_estimate_save tender_pipeline_estimate_duplicate
tender_pipeline_estimate_delete tender_pipeline_estimate_status tender_worklist_estimate_save
tender_selection:preview_tender_economy tender_selection:save_tender_economy tender_selection:save_manual_step
tender_selection:save_products tender_selection:item_route tender_selection:analysis_status tender_selection:import_by_number
tender_selection:word_audit_run tender_selection:word_audit_apply tender_selection:profile_triage_run tender_selection:pull
tender_selection:owner_interaction_answer tender_selection:all_document_proposals_action tender_selection:document_proposal_action
tender_selection:refresh_analysis tender_selection:risk_status tender_selection:doc_preview tender_selection:doc_upload
tender_selection:doc_zip_entry tender_selection:eis_diag tender_selection:review tender_selection:push tender_selection:dismiss
tender_selection:restore tender_selection:save_result_comment tender_selection:complete_tender_result tender_selection:toggle_forecast
tender_selection:enter_outcome tender_selection:save_bid tender_selection:dismiss_estimate tender_selection:restore_estimate
""".split())


def target(route, *, kwargs=None, query=None, label=None, remember=(), scope=None):
    """Build a local target from a named route and explicit context only."""
    path = reverse(route, kwargs=kwargs)
    query = {key: str(value) for key, value in (query or {}).items() if value is not None}
    url = path + ("?" + urlencode(query) if query else "")
    return {
        "url": url,
        "label": label or PAGES[route][0],
        "scope": scope or (path if remember else ""),
        "remember": " ".join(remember),
    }


def tender_list(view):
    incoming = view == "list"
    return target("tender_selection:list", query={"view": "list" if incoming else "kanban"},
                  label="Входящие" if incoming else "Торги",
                  remember=("q", "sort", "law", "source", "all", "page"),
                  scope="tenders:incoming" if incoming else "tenders:board")


def archive_target(origin):
    incoming = origin == "incoming"
    return target("tender_selection:archive", query={"return_to": "incoming" if incoming else "board"},
                  remember=("q", "sort", "law", "stage", "page"),
                  scope="tenders:archive:incoming" if incoming else "tenders:archive:board")


def board_target(board=None):
    return target("workboard_list", query={"board": board.pk} if board else {},
                  label=board.name if board else "Доски",
                  remember=("board",), scope=f"workboard:{board.pk}" if board else "workboards")


def collection(route, context, request):
    """Context identity is separate from the URL filter values."""
    if route == "tender_selection:list":
        return tender_list(request.GET.get("view") or request.session.get("ts_last_view", "kanban"))
    if route == "tender_selection:archive":
        return archive_target(archive_origin(request))
    if route == "workboard_list":
        return board_target(context.get("selected_board"))
    if route == "data":
        return target(route, query={"tab": context.get("tab", "counterparties")},
                      remember=("tab",), scope="data:" + context.get("tab", "counterparties"))
    fields = {
        "calculator_home": ("calculator",),
        "cash_home": ("date",),
        "finance:calculation": ("period",),
        "payroll:index": ("period",),
        "tender_home": ("kind", "worklist", "q", "page"),
        "tender_selection:settings": ("tab",),
        "provider_list": ("q", "page"),
    }.get(route)
    return target(route, remember=fields) if fields else None


def archive_origin(request):
    origin = request.GET.get("return_to")
    return origin if origin in ("incoming", "board") else (
        "incoming" if request.GET.get("stage") == "incoming" else "board"
    )


def navigation_for(request, context):
    route = getattr(getattr(request, "resolver_match", None), "view_name", "")
    if route not in PAGES:
        # Safety fallback for framework pages or an unclassified route.
        # First-party omissions fail the release test, not the user's page.
        return {"parent": target("index"), "current": None}
    default = PAGES[route][1]
    parent = target(default) if default and default not in ("provider_detail", "tender_selection:detail") else None
    current = collection(route, context, request)
    kwargs = request.resolver_match.kwargs

    if route == "tender_selection:settings":
        parent = tender_list("list")
    elif route in ("tender_selection:evaluation_settings", "tender_pipeline_home"):
        parent = tender_list("kanban") if request.user.is_superuser else target("tender_home", remember=("kind", "worklist", "q", "page"))
    elif route == "tender_selection:word_audit":
        parent = target("tender_selection:settings", query={"tab": "filters"})
    elif route == "tender_selection:archive":
        parent = tender_list("list" if archive_origin(request) == "incoming" else "kanban")
    elif route == "tender_selection:detail":
        tender = context.get("tender")
        if context.get("back_to_archive"):
            parent = archive_target(archive_origin(request))
        elif request.GET.get("return_to") in ("incoming", "board"):
            parent = tender_list("list" if request.GET["return_to"] == "incoming" else "kanban")
        else:
            parent = tender_list("list" if tender and tender.review == tender.UNREVIEWED else "kanban")
    elif route == "workboard_task_detail":
        card = context.get("card")
        parent = board_target(card.board if card else None)
    elif route in ("provider_detail", "provider_list"):
        parent = target("data", query={"tab": "counterparties"}, remember=("tab",), scope="data:counterparties")
    elif route == "provider_create":
        parent = target("provider_list", remember=("q", "page"))
    elif route in ("provider_knowledge_review", "provider_calculator"):
        obj = context.get("version") if route == "provider_knowledge_review" else context.get("binding")
        provider_id = obj.counterparty_id if route == "provider_knowledge_review" and obj else obj.link.counterparty_id if obj else None
        parent = target("provider_detail", kwargs={"provider_id": provider_id}) if provider_id else target("data")
    elif route in ("tender_pipeline_estimate", "tender_tree_debug"):
        source = context.get("source_tender") if route == "tender_pipeline_estimate" else context.get("tender")
        if source and request.user.is_superuser:
            query = {"from": "archive", "return_to": archive_origin(request)} if context.get("return_to_archive") else {}
            parent = target("tender_selection:detail", kwargs={"pk": source.pk}, query=query)
        else:
            parent = target("tender_home", remember=("kind", "worklist", "q", "page"))
    elif route in ("tender_estimate", "tender_worklist_estimate", "cascade_lab"):
        parent = target("tender_home", remember=("kind", "worklist", "q", "page"))
    elif route in ("calculator_estimate", "calculator_estimate_create", "calculator_estimate_save"):
        parent = target("calculator_home", query={"calculator": context.get("calculator_type")}, remember=("calculator",))
    elif route in ("transaction_create", "transaction_update", "reconcile", "audit_log"):
        date = context.get("selected_date")
        parent = target("cash_home", query={"date": date.isoformat()} if date else {}, remember=("date",))
    elif route in ("finance:expenses", "finance:manager_settings"):
        period = context.get("period")
        parent = target(default, query={"period": period.code} if period else {}, remember=("period",))

    return {"parent": parent, "current": current}
