"""Published calculator capabilities backed by existing calculator services."""
from tenders.business_registry import AssistantResource, AssistantTool, AssistantToolError, register_resource, register_tool
from .actions import CalculatorActionError, bulk_estimates, calculate_estimate, delete_estimate, duplicate_estimate, save_estimate
from .models import PriceItem


register_resource(AssistantResource(
    "calculator.estimates", "Сохранённые расчёты",
    "Расчёты листовой печати и плоттера, сохранённые в калькуляторе.",
    "calculator.Estimate", ("calculator",),
))
register_resource(AssistantResource(
    "calculator.estimate_lines", "Строки сохранённых расчётов",
    "Постоянные ID строк и их состояние; исключённые строки не входят в текущую сумму.",
    "calculator.EstimateLine", ("calculator",),
))
register_resource(AssistantResource(
    "calculator.price_items", "Цены и материалы калькулятора",
    "Справочник материалов, работ и цен, используемый калькулятором.",
    "calculator.PriceItem", ("calculator",),
))
register_resource(AssistantResource(
    "calculator.production_rules", "Правила производственного расчёта",
    "Правила расхода материалов и технологических коэффициентов калькулятора.",
    "calculator.ProductionRule", ("calculator",),
))
register_resource(AssistantResource(
    "calculator.settings", "Настройки калькулятора",
    "Ставки, коэффициенты, скидки и НДС листового калькулятора.",
    "calculator.CalculatorSettings", ("calculator",),
))
register_resource(AssistantResource(
    "calculator.estimate_groups", "Группы расчётов",
    "Группы, в которые организованы сохранённые расчёты.",
    "calculator.EstimateGroup", ("calculator",),
))


def calculate(user, payload):
    try:
        calculator_type, product_quantity, _work_hours, _lines, _settings, summary = calculate_estimate(payload)
        return {"calculator_type": calculator_type, "product_quantity": product_quantity, "summary": {key: str(value) for key, value in summary.items()}}
    except CalculatorActionError as exc:
        raise AssistantToolError(str(exc)) from exc


def duplicate(user, payload):
    try:
        return duplicate_estimate(user, payload.get("estimate_id"))
    except CalculatorActionError as exc:
        raise AssistantToolError(str(exc)) from exc


def delete(user, payload):
    try:
        return delete_estimate(user, payload.get("estimate_id"))
    except CalculatorActionError as exc:
        raise AssistantToolError(str(exc)) from exc


def save(user, payload):
    try:
        return save_estimate(user, payload, payload.get("estimate_id"))
    except CalculatorActionError as exc:
        raise AssistantToolError(str(exc)) from exc


def bulk(user, payload):
    try:
        return bulk_estimates(user, payload)
    except CalculatorActionError as exc:
        raise AssistantToolError(str(exc)) from exc


# The shared registry describes the actual input of calculator.actions.calculate_estimate.
# Catalog prices are resolved by the existing executor, not by the agent.

CALCULATION_LINE = {
    "type": "object",
    "properties": {
        "category": {"type": "string", "enum": [code for code, _ in PriceItem.CATEGORY_CHOICES],
                     "description": "Код категории выбранной позиции прайса, без перевода."},
        "item_id": {"type": "integer", "required": False,
                    "description": "ID из read_calculator_price_items. Обязателен для обычной позиции прайса."},
        "quantity": {"type": "number", "minimum": 0,
                     "description": "Количество в unit_name выбранной позиции: листы, отпечатки, метры и т. д., не тираж готовых изделий."},
        "custom": {"type": "boolean", "required": False,
                   "description": "По умолчанию false. true только для явно заданной пользователем позиции вне прайса."},
        "name": {"type": "string", "required": False, "description": "Название только для custom=true."},
        "unit_price": {"type": "number", "required": False, "minimum": 0,
                       "description": "Цена за единицу только для custom=true; для каталога цену подставляет сервер."},
        "id": {"type": "integer", "required": False, "description": "ID существующей строки, если передаётся строка сохранённого расчёта."},
        "creation_key": {"type": "string", "required": False, "description": "Ключ строки сохранённого расчёта; для нового расчёта не нужен."},
    },
}

register_tool(AssistantTool(
    "calculator.sheet_calculate", "Рассчитать общий калькулятор",
    "Рассчитывает себестоимость, стандартную, льготные и срочную цены штатным калькулятором без сохранения. "
    "Сначала найди действующие позиции материалов и операций через read_calculator_price_items "
    "(поля id, category, name, unit_name; фильтр is_active=true). "
    "Передай category, item_id и quantity для каждой позиции, тираж готовых изделий и рабочие часы. "
    "Не передавай цены для каталожных позиций: сервер сам берёт актуальные цены и коэффициенты. "
    "Не подменяй итоговый расчёт ручной арифметикой. Если нужная позиция или количество неизвестны, уточни их.",
    {
        "calculator_type": {"type": "string", "enum": ["sheet", "wide"], "required": False,
                            "description": "sheet — листовая печать (по умолчанию), wide — плоттер Canon."},
        "product_quantity": {"type": "integer", "minimum": 1, "required": True,
                             "description": "Тираж готовых изделий в штуках."},
        "work_hours": {"type": "number", "minimum": 0, "required": False,
                       "description": "Рабочее время в часах, шаг 0.5. По умолчанию 0."},
        "lines": {"type": "array", "item": CALCULATION_LINE, "required": True,
                  "description": "Отдельная строка для каждого материала и каждой операции; для чисто трудового расчёта допустим пустой список."},
    }, True, False, True, calculate, source="calculator.actions.calculate_estimate", mcp_direct_read=True,
))
register_tool(AssistantTool("calculator.estimate_save", "Сохранить расчёт", "Сохраняет полный состав тем же исполнителем, что и страница калькулятора. При изменении обязательны точная редакция и ID существующих строк; исключение только по явным ID.", {'estimate_id': {'type': 'integer', 'required': False, 'reference': {'model': 'calculator.Estimate', 'label': ['name']}}, 'name': 'string', 'comment': 'string?', 'calculator_type': 'sheet|wide?', 'product_quantity': 'integer', 'work_hours': 'number?', 'revision': {'type': 'string', 'required': False, 'label': 'Точный updated_at существующего расчёта'}, 'request_key': 'string?', 'removed_line_ids': {'type': 'integer[]', 'required': False, 'label': 'Явно исключаемые строки', 'reference': {'model': 'calculator.EstimateLine', 'label': ['name_snapshot']}}, 'lines': {'type': 'array', 'required': True, 'label': 'Все действующие строки: id существующей или creation_key UUID новой'}}, False, True, True, save, ui={'model': 'calculator.Estimate'}, source="calculator.actions.save_estimate"))
register_tool(AssistantTool("calculator.estimate_duplicate", "Копировать сохранённый расчёт", "Существующее действие интерфейса калькулятора.", {'estimate_id': {'type': 'integer', 'required': True, 'reference': {'model': 'calculator.Estimate', 'label': ['name']}}}, False, True, True, duplicate, source="calculator.actions.duplicate_estimate"))
register_tool(AssistantTool("calculator.estimate_delete", "Удалить сохранённый расчёт", "Существующее действие интерфейса калькулятора.", {'estimate_id': {'type': 'integer', 'required': True, 'reference': {'model': 'calculator.Estimate', 'label': ['name']}}}, False, True, True, delete, source="calculator.actions.delete_estimate"))
register_tool(AssistantTool("calculator.estimate_bulk", "Сгруппировать, разгруппировать или удалить сохранённые расчёты", "Одно массовое действие страницы расчётов; применяет его только к доступным пользователю расчётам.", {'action': {'type': 'group|ungroup|delete', 'required': True, 'label': 'Операция с расчётами', 'choices': (('group', 'Сгруппировать'), ('ungroup', 'Разгруппировать'), ('delete', 'Удалить'))}, 'estimate_ids': {'type': 'integer[]', 'required': True, 'reference': {'model': 'calculator.Estimate', 'label': ['name']}}, 'name': {'type': 'string', 'required': False, 'label': 'Название группы'}}, False, True, True, bulk, source="calculator.actions.bulk_estimates"))
