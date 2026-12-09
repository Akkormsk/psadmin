"""Published read resource for the payroll application."""
from tenders.business_registry import AssistantResource, register_resource


register_resource(AssistantResource(
    "payroll.order_records", "Заказы и макеты для зарплаты",
    "Закрытые заказы и макеты. Для расчёта прибыли менеджеров фильтруй is_active=true; исключённые записи сохраняются в истории.",
    "payroll.OrderRecord", ("payroll",),
))
