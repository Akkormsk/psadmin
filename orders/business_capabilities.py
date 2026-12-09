"""Order capabilities use the same services as the order editor and boards."""
from uuid import uuid4

from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError

from tenders.business_registry import AssistantResource, AssistantTool, AssistantToolError, register_resource, register_tool
from tenders.models import WorkBoard
from tenders.workboards import send_order_to_board, set_default_order_board
from .actions import delete_order, duplicate_order, price_payload, save_order, visible_estimates


register_resource(AssistantResource(
    "orders.orders", "Заказы", "Самостоятельные заказы.", "orders.Order", ("orders",),
))
register_resource(AssistantResource(
    "orders.estimates", "Расчёты заказов", "Сохранённые цены и итоги заказов.", "orders.OrderEstimate", ("orders",),
))
register_resource(AssistantResource(
    "orders.lines", "Товары заказов", "Цены, себестоимость и порядок товаров; для текущего состава фильтруй is_active=true.", "orders.OrderLine", ("orders",),
))
register_resource(AssistantResource(
    "orders.preferences", "Настройки заказов", "Доска исполнения по умолчанию.", "orders.OrderPreferences", ("orders",),
))

ESTIMATE = {"type": "integer", "required": True, "reference": {"model": "orders.OrderEstimate", "label": ["order_number", "name"]}}
PRICE = {
    "coefficient": "number|string", "vat": "number|string", "delivery": "number|string",
    "extra_expenses": "number|string",
    "lines": {"type": "array", "required": True, "item": {"type": "object", "properties": {
        "id": "integer?", "name": "string", "quantity": "number|string|null", "unit_cost": "number|string|null",
        "sale_unit": "number|string|null", "manual": "boolean",
    }}},
}
ORDER_FIELDS = {**PRICE, "name": "string", "notes": "string?", "send_to_board": "boolean?"}


def _result(estimate):
    return {"estimate_id": estimate.pk, "order_id": estimate.order_id,
            "name": estimate.name, "summary": estimate.summary_snapshot,
            "revision": estimate.updated_at.isoformat(),
            "line_ids": list(estimate.lines.filter(is_active=True).order_by("sort_order", "pk").values_list("pk", flat=True))}


def _checked(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except (ObjectDoesNotExist, PermissionDenied) as exc:
        raise AssistantToolError("Заказ или доска недоступны.") from exc
    except ValidationError as exc:
        raise AssistantToolError(" ".join(exc.messages)) from exc


def _save(user, payload):
    data = dict(payload)
    estimate_id = data.pop("estimate_id", None)
    send = data.pop("send_to_board", False) is True
    if estimate_id is None:
        data["request_key"] = str(uuid4())
    return _result(_checked(save_order, user, data, estimate_id, send_to_board=send))


def _duplicate(user, payload):
    return _result(_checked(duplicate_order, user, payload["estimate_id"]))


def _delete(user, payload):
    _checked(delete_order, user, payload["estimate_id"])
    return {"estimate_id": payload["estimate_id"], "deleted": True}


def _transfer(user, payload):
    estimate = _checked(visible_estimates(user).get, pk=payload["estimate_id"])
    card = _checked(send_order_to_board, estimate, user)
    return {"estimate_id": estimate.pk, "card_id": card.pk, "board_id": card.board_id}


def _destination(user, payload):
    board = _checked(WorkBoard.objects.get, pk=payload["board_id"])
    _checked(set_default_order_board, user, board)
    return {"board_id": board.pk}


def _calculate(_user, payload):
    _, _, prices, summary = _checked(price_payload, payload)
    return {"prices": prices, "summary": summary}


register_tool(AssistantTool("orders.create", "Создать заказ", "Сохраняет новый заказ с товарами, ценами и расходами. Цены считает общий калькулятор заказа.", ORDER_FIELDS, False, True, True, _save, source="orders.actions.save_order", areas=("orders",)))
register_tool(AssistantTool("orders.update", "Изменить заказ", "Сохраняет полный состав существующего заказа; передай точную редакцию updated_at и ID всех сохраняемых строк. Исключение только явно по ID.", {**ORDER_FIELDS, "estimate_id": ESTIMATE, "revision": {"type": "string", "required": True}, "removed_line_ids": {"type": "array", "required": False, "item": "integer"}}, False, True, True, _save, source="orders.actions.save_order", areas=("orders",)))
register_tool(AssistantTool("orders.duplicate", "Копировать заказ", "Создаёт копию выбранного расчёта заказа.", {"estimate_id": ESTIMATE}, False, True, True, _duplicate, source="orders.actions.duplicate_order", areas=("orders",)))
register_tool(AssistantTool("orders.delete", "Удалить заказ", "Удаляет расчёт при отсутствии связанных работ, с теми же ограничениями, что сайт.", {"estimate_id": ESTIMATE}, False, True, True, _delete, source="orders.actions.delete_order", areas=("orders",)))
register_tool(AssistantTool("orders.send_to_board", "Передать заказ в работу", "Передаёт заказ на доску владельца; повтор использует существующую карточку.", {"estimate_id": ESTIMATE}, False, True, True, _transfer, source="tenders.workboards.send_order_to_board", areas=("orders",)))
register_tool(AssistantTool("orders.set_default_board", "Назначить доску заказов", "Меняет настройку текущего пользователя, не перемещает существующие карточки.", {"board_id": {"type": "integer", "required": True, "reference": {"model": "tenders.WorkBoard", "label": "name"}}}, False, True, True, _destination, source="tenders.workboards.set_default_order_board", areas=("orders",)))
register_tool(AssistantTool("orders.calculate", "Рассчитать цену заказа", "Предварительный расчёт без записи, общий калькулятор интерфейса.", PRICE, True, False, True, _calculate, source="orders.actions.price_payload", areas=("orders",), mcp_direct_read=True))
