"""Transfer boards only to a private rehearsal or staged release database."""
import argparse
from datetime import date
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import sys

import django

sys.path.insert(0, os.getcwd())
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mysite.settings")
django.setup()

from django.contrib.auth import get_user_model
from django.db import connection, transaction

from orders.models import Order, OrderLine, OrderPreferences
from tender_selection.models import Tender
from tenders.models import (
    CalculationComponent, ComponentOperationStep, ComponentRoutePlan, ProcessDefinition, Task,
    TenderCommercialItem, WorkBoard, WorkBoardCard, WorkBoardColumn, WorkCheckpoint, WorkCheckpointEvent,
)
from tenders.workboards import create_tender_card

User = get_user_model()
MODELS = (
    WorkBoard, WorkBoardColumn, Task, WorkBoardCard, TenderCommercialItem, CalculationComponent,
    ComponentRoutePlan, ComponentOperationStep, WorkCheckpoint, WorkCheckpointEvent, OrderPreferences,
)


def json_value(value):
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(type(value).__name__)


def stable(value):
    return json.loads(json.dumps(value, default=json_value, ensure_ascii=False))


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=json_value).encode()).hexdigest()


class BoardGraphError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise BoardGraphError(message)


def unique(rows, subject):
    rows = list(rows[:2])
    require(len(rows) == 1, f"Expected one matching {subject}.")
    return rows[0]


def order_key(order):
    estimates = list(order.estimates.order_by("owner__username", "order_number", "pk").values_list(
        "owner__username", "order_number", "summary_snapshot",
    ))
    require(estimates, "Board order has no saved estimate.")
    return digest(estimates)


def line_key(line):
    estimate = line.estimate
    return digest([estimate.owner.username, estimate.order_number, estimate.summary_snapshot, line.sort_order,
                   line.name, line.quantity, line.nmck_unit, line.material_unit, line.application_unit, line.logistics_unit])


class ExternalLinks:
    def __init__(self):
        self.orders = {}
        self.lines = {}
        self.source_keys = {}

    def key(self, model, pk):
        token = (model, pk)
        if token not in self.source_keys:
            obj = model.objects.get(pk=pk)
            if model is User:
                value = obj.get_username()
            elif model is Tender:
                value = [obj.law, obj.purchase_number]
            elif model is ProcessDefinition:
                value = [obj.name, obj.role]
            elif model is Order:
                value = order_key(obj)
            elif model is OrderLine:
                value = [order_key(obj.estimate.order), line_key(obj)]
            else:
                raise BoardGraphError(f"Unsupported external reference to {model._meta.label}.")
            self.source_keys[token] = value
        return self.source_keys[token]

    def match(self, model, key):
        if model is User:
            return unique(User.objects.filter(**{User.USERNAME_FIELD: key}), "user")
        if model is Tender:
            return unique(Tender.objects.filter(law=key[0], purchase_number=key[1]), "tender")
        if model is ProcessDefinition:
            return unique(ProcessDefinition.objects.filter(name=key[0], role=key[1]), "process")
        if model is Order:
            if key not in self.orders:
                orders = [order for order in Order.objects.all() if order.estimates.exists() and order_key(order) == key]
                self.orders[key] = unique(orders, "order")
            return self.orders[key]
        if model is OrderLine:
            order = self.match(Order, key[0])
            token = tuple(key)
            if token not in self.lines:
                self.lines[token] = unique(
                    [line for line in OrderLine.objects.select_related("estimate__owner").filter(estimate__order=order)
                     if line_key(line) == key[1]], "order line",
                )
            return self.lines[token]
        raise BoardGraphError(f"Unsupported external reference to {model._meta.label}.")


def fields(model):
    return [field for field in model._meta.concrete_fields if not field.primary_key]


def board_graph(*, ignore_card=None):
    cards = WorkBoardCard.objects.exclude(pk=ignore_card) if ignore_card is not None else WorkBoardCard.objects.all()
    task_ids = cards.exclude(task_id=None).values("task_id")
    order_ids = cards.exclude(order_id=None).values("order_id")
    from django.db.models import Q
    items = TenderCommercialItem.objects.filter(Q(task_id__in=task_ids) | Q(order_id__in=order_ids))
    require(not items.filter(source_items__isnull=False).exists(), "Board work has unexpected links to tender sources.")
    plans = ComponentRoutePlan.objects.filter(commercial_item__in=items)
    steps = ComponentOperationStep.objects.filter(route_plan__in=plans)
    checkpoints = WorkCheckpoint.objects.filter(step__in=steps)
    queries = {
        WorkBoard: WorkBoard.objects.all(), WorkBoardColumn: WorkBoardColumn.objects.all(),
        Task: Task.objects.filter(pk__in=task_ids), WorkBoardCard: cards,
        TenderCommercialItem: items, CalculationComponent: CalculationComponent.objects.filter(commercial_item__in=items),
        ComponentRoutePlan: plans, ComponentOperationStep: steps, WorkCheckpoint: checkpoints,
        WorkCheckpointEvent: WorkCheckpointEvent.objects.filter(checkpoint__in=checkpoints),
        OrderPreferences: OrderPreferences.objects.exclude(default_board_id=None).order_by("user__username"),
    }
    raw = {
        model: list(query.order_by("pk").values()) if model is not OrderPreferences else list(query.values())
        for model, query in queries.items()
    }
    indices = {model: {row["id"]: i for i, row in enumerate(rows)} for model, rows in raw.items()}
    links = ExternalLinks()
    result = {}
    for model, rows in raw.items():
        exported = []
        for record in rows:
            row = {}
            for field in fields(model):
                value = record[field.attname]
                if field.is_relation and value is not None:
                    related = field.related_model
                    if related in indices:
                        require(value in indices[related], f"Board graph has an unresolved {field.name} reference.")
                        value = indices[related][value]
                    else:
                        value = links.key(related, value)
                row[field.attname] = value
            if model is TenderCommercialItem and record["order_line_id"] and row["source_key"] == f'order-line:{record["order_line_id"]}':
                row["source_key"] = {"linked_order_line": True}
            exported.append(row)
        result[model._meta.label_lower] = exported
    return stable(result)


def rows_for(payload, model):
    rows = payload[model._meta.label_lower]
    require(isinstance(rows, list), "Invalid board graph.")
    return rows


def report(payload):
    return {
        **{model.__name__: len(rows_for(payload, model)) for model in MODELS},
        "archived_work_items": sum(row["status"] == "archived" for row in rows_for(payload, TenderCommercialItem)),
        "completed_checkpoints": sum(row["completed_at"] is not None for row in rows_for(payload, WorkCheckpoint)),
    }


def verify_graph(source, actual):
    for model in MODELS:
        expected_rows, actual_rows = rows_for(source, model), rows_for(actual, model)
        require(len(expected_rows) == len(actual_rows), f"{model.__name__}: row count differs.")
        for index, (expected, observed) in enumerate(zip(expected_rows, actual_rows), start=1):
            differences = sorted(key for key in expected if expected[key] != observed.get(key))
            require(not differences, f"{model.__name__} row {index}: differing fields {', '.join(differences)}.")


def insert_graph(payload):
    links = ExternalLinks()
    mapped = {model: [] for model in MODELS}
    deferred = []
    for model in MODELS:
        for row in rows_for(payload, model):
            values = {}
            self_refs = {}
            require(set(row) == {field.attname for field in fields(model)}, f"Unexpected fields for {model._meta.label}.")
            for field in fields(model):
                value = row[field.attname]
                if field.is_relation and value is not None:
                    related = field.related_model
                    if related is model:
                        self_refs[field.attname] = value
                        value = None
                    elif related in mapped:
                        value = mapped[related][value].pk
                    else:
                        value = links.match(related, value).pk
                elif not field.is_relation:
                    if model is TenderCommercialItem and field.name == "source_key" and value == {"linked_order_line": True}:
                        value = f'order-line:{values["order_line_id"]}'
                    else:
                        value = field.to_python(value)
                values[field.attname] = value
            obj = model(**values)
            if model is WorkBoardCard:
                obj.clean()
            # The trusted snapshot already contains timestamps and completion
            # marks. Replay the stored fields without recomputing "now".
            obj.save_base(raw=True, force_insert=True, using=connection.alias)
            mapped[model].append(obj)
            if self_refs:
                deferred.append((obj, self_refs))
    for obj, refs in deferred:
        model = type(obj)
        model.objects.filter(pk=obj.pk).update(**{key: mapped[model][value].pk for key, value in refs.items()})


def active_winner():
    return unique(Tender.objects.select_for_update().filter(
        outcome_status=Tender.OUTCOME_WON, archived_at__isnull=True,
    ).exclude(status=Tender.DISMISSED), "active winning tender")


@transaction.atomic
def apply(payload, execution_board):
    name = connection.settings_dict["NAME"]
    rehearsal = name in {"rehearsal", "rehearsal_candidate"}
    release_copy = (os.environ.get("PSADMIN_RELEASE_BOARD_IMPORT") == "1"
                    and re.fullmatch(r"psadmin_next_[a-z0-9]{8}", name))
    require(connection.vendor == "postgresql" and (rehearsal or release_copy),
            "Board import requires a private rehearsal or staged release database.")
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ["psadmin-board-release-rehearsal"])
    winner = active_winner()
    existing = WorkBoardCard.objects.filter(tender=winner).first()
    source_boards = rows_for(payload, WorkBoard)
    require(sum(board["name"] == execution_board for board in source_boards) == 1,
            "Specify the unique existing tender execution board.")
    if WorkBoard.objects.exists():
        verify_graph(payload, board_graph(ignore_card=existing.pk if existing else None))
        require(existing is not None and existing.board.name == execution_board,
                "Previous import has the wrong or missing tender link.")
        return {"result": "already_matches", **report(payload)}
    insert_graph(payload)
    verify_graph(payload, board_graph())
    board = unique(WorkBoard.objects.filter(name=execution_board), "execution board")
    create_tender_card(board, winner)
    return {"result": "imported", "winner": winner.pk, **report(payload)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("export", "apply"))
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--execution-board")
    args = parser.parse_args()
    if args.mode == "export":
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            payload = board_graph()
            require(payload[WorkBoard._meta.label_lower], "No source boards found.")
            print(json.dumps(payload, ensure_ascii=False))
    else:
        require(args.snapshot is not None and args.execution_board, "Specify the private snapshot and execution board.")
        payload = json.loads(args.snapshot.read_text())
        print(json.dumps(apply(payload, args.execution_board), ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # The snapshot contains operational data. Never print input records or
        # database exception details in the Actions log.
        if isinstance(error, BoardGraphError):
            print(str(error), file=sys.stderr)
        else:
            print(f"Board rehearsal failed: {type(error).__name__}.", file=sys.stderr)
        raise SystemExit(1)
