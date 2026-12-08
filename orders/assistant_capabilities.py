from tenders.assistant_tools import AssistantResource, register_capability_exclusion, register_resource

register_resource(AssistantResource(
    "orders.orders", "Заказы", "Самостоятельные заказы.", "orders.Order", ("orders",),
))
register_resource(AssistantResource(
    "orders.estimates", "Расчёты заказов", "Сохранённые цены и итоги заказов.", "orders.OrderEstimate", ("orders",),
))
register_resource(AssistantResource(
    "orders.lines", "Товары заказов", "Цены, себестоимость и порядок товаров; для текущего состава фильтруй is_active=true.", "orders.OrderLine", ("orders",),
))

register_capability_exclusion(
    "orders.actions.price_payload", "Transient preview tied to unsaved fields in the editor.",
)
for source in ("orders.actions.save_order", "orders.actions.duplicate_order", "orders.actions.delete_order",
               "tenders.workboards.send_order_to_board"):
    register_capability_exclusion(
        source, "The owner deferred assistant order writes. The explicit order page remains the only editor.",
    )

register_capability_exclusion(
    "tenders.workboards.set_default_order_board",
    "Personal order destination setting; changed explicitly by the signed-in user on the board page.",
)
