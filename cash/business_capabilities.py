"""Published descriptions of existing cash actions."""
from tenders.business_registry import AssistantResource, AssistantTool, AssistantToolError, register_capability_exclusion, register_resource, register_tool
from . import actions


register_capability_exclusion("cash.modulbank.upsert_operation", "Signed bank webhook ingestion is an external system operation.")


def _call(method, *keys):
    def execute(user, payload):
        try:
            values = [payload.get(key) for key in keys]
            return method(user, *values) if keys else method(user, payload)
        except actions.CashActionError as exc:
            raise AssistantToolError(str(exc)) from exc
    return execute


register_resource(AssistantResource(
    "cash.transactions", "Операции по кассе",
    "Поступления, расходы и движения по наличным и карте. Для текущих остатков и оборотов фильтруй is_active=true.",
    "cash.CashTransaction", ("cash",),
))
register_resource(AssistantResource(
    "cash.bank_payments", "Банковские платежи",
    "Платежи из банка, включая историю отключённых счетов. Для текущей кассы фильтруй is_in_scope=true.",
    "cash.BankPayment", ("cash",),
))
register_resource(AssistantResource(
    "cash.reconciliations", "Сверки остатков",
    "Сохранённые сверки наличных и банковских остатков.",
    "cash.CashReconciliation", ("cash",),
))

_TRANSACTION_FIELDS = {
    "operation_date": {"type": "string", "required": True, "description": "Дата операции в формате ГГГГ-ММ-ДД"},
    "account": {"type": "string", "enum": ["cash", "card"], "required": True, "description": "Счёт: cash — наличные, card — карта"},
    "direction": {"type": "string", "enum": ["income", "expense"], "required": True, "description": "Вид движения: income — поступление, expense — расход"},
    "amount": {"type": "number", "required": True, "description": "Сумма операции"},
    "reason": {"type": "string", "required": True, "source_from_user": True, "description": "Основание операции или номер заказа из сообщения пользователя"},
}

register_tool(AssistantTool("cash.transaction_create", "Создать операцию кассы", "Создаёт поступление или расход по кассе. Перед вызовом собери дату, счёт, вид движения, сумму и основание обычными человеческими вопросами.", _TRANSACTION_FIELDS, False, True, True, _call(actions.create_transaction), ui={"model": "cash.CashTransaction"}, source="cash.actions.create_transaction"))
def update_transaction(user, payload):
    try:
        return actions.update_transaction(user, payload.get("transaction_id"), payload)
    except actions.CashActionError as exc:
        raise AssistantToolError(str(exc)) from exc


register_tool(AssistantTool("cash.transaction_update", "Изменить операцию кассы", "Изменяет существующую операцию кассы с аудитом. Перед вызовом уточни, какую операцию нужно изменить, обычным языком.", {'transaction_id': {'type': 'integer', 'description': 'Идентификатор выбранной операции', 'label': 'Операция кассы', 'reference': {'model': 'cash.CashTransaction', 'label': ['operation_date', 'reason', 'amount']}}, 'operation_date': {'type': 'string', 'required': True, 'description': 'Дата операции в формате ГГГГ-ММ-ДД'}, 'account': {'type': 'string', 'enum': ['cash', 'card'], 'required': True, 'description': 'Счёт: cash — наличные, card — карта'}, 'direction': {'type': 'string', 'enum': ['income', 'expense'], 'required': True, 'description': 'Вид движения: income — поступление, expense — расход'}, 'amount': {'type': 'number', 'required': True, 'description': 'Сумма операции'}, 'reason': {'type': 'string', 'required': True, 'source_from_user': True, 'description': 'Основание операции или номер заказа из сообщения пользователя'}}, False, True, True, update_transaction, ui={"model": "cash.CashTransaction"}, source="cash.actions.update_transaction"))
register_tool(AssistantTool("cash.transaction_delete", "Удалить операцию кассы", "Исключает операцию из остатка, сохраняя ID, сумму и связанную историю аудита.", {'transaction_id': {'type': 'integer', 'required': True, 'label': 'Операция кассы', 'reference': {'model': 'cash.CashTransaction', 'label': ['operation_date', 'reason', 'amount']}}}, False, True, True, _call(actions.delete_transaction, "transaction_id"), source="cash.actions.delete_transaction"))
register_tool(AssistantTool("cash.reconciliation_save", "Сохранить сверку кассы", "Действие формы сверки кассы.", {"effective_date": "YYYY-MM-DD", "cash_balance": "number", "card_balance": "number", "note": "string?"}, False, True, True, _call(actions.save_reconciliation), ui={"model": "cash.CashReconciliation"}, source="cash.actions.save_reconciliation"))
register_tool(AssistantTool("cash.bank_payment_visibility_toggle", "Изменить видимость банковского платежа", "Действие страницы банковских платежей.", {'bank_payment_id': {'type': 'integer', 'required': True, 'label': 'Банковский платёж', 'reference': {'model': 'cash.BankPayment', 'label': ['counterparty_name', 'payment_purpose', 'amount']}}}, False, True, True, _call(actions.toggle_bank_payment_visibility, "bank_payment_id"), source="cash.actions.toggle_bank_payment_visibility"))
