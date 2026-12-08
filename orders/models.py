from decimal import Decimal

from django.conf import settings
from django.db import models
from django.core.serializers.json import DjangoJSONEncoder

from .pricing import DEFAULT_VAT


class Order(models.Model):
    assistant_read_hidden_fields = {"status"}

    name = models.CharField("Название", max_length=300)
    status = models.CharField("Статус", max_length=16, default="draft", editable=False)
    archived_at = models.DateTimeField("В архиве с", null=True, blank=True)
    created_at = models.DateTimeField("Создан", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлён", auto_now=True)

    class Meta:
        db_table = "tenders_order"
        ordering = ["-updated_at"]
        verbose_name = "Заказ"
        verbose_name_plural = "Заказы"

    def __str__(self):
        return self.name


class OrderEstimate(models.Model):
    assistant_read_hidden_fields = {
        "legacy_calculation_id", "reduction_percent", "document_analysis", "original_calculation", "request_key",
    }

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="order_estimates", verbose_name="Ответственный")
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="estimates", verbose_name="Заказ", null=True, blank=True)
    legacy_calculation_id = models.PositiveBigIntegerField(
        "Старый ID расчёта", null=True, blank=True, unique=True,
    )
    order_number = models.CharField("Номер расчёта", max_length=100)
    name = models.CharField("Название / комментарий", max_length=300)
    reduction_percent = models.DecimalField("Снижение цены, %", max_digits=5, decimal_places=2, default=Decimal("30.00"))
    russia_delivery = models.DecimalField("Доставка по РФ", max_digits=14, decimal_places=2, default=Decimal("0.00"))
    vat_rate_snapshot = models.DecimalField("НДС, %", max_digits=5, decimal_places=2, default=DEFAULT_VAT)
    request_key = models.UUIDField("Ключ сохранения", null=True, unique=True, editable=False)
    coefficient = models.DecimalField("Коэффициент", max_digits=10, decimal_places=4, default=Decimal("1"))
    extra_expenses = models.DecimalField("Дополнительные расходы", max_digits=14, decimal_places=2, default=Decimal("0"))
    legacy_pricing = models.BooleanField("Исторические цены", default=True, editable=False)
    original_calculation = models.JSONField("Снимок прежнего расчёта", default=dict, blank=True, editable=False, encoder=DjangoJSONEncoder)
    summary_snapshot = models.JSONField("Итоги расчёта", default=dict, blank=True)
    document_analysis = models.JSONField("Анализ документов", default=dict, blank=True)
    notes = models.TextField("Комментарий", blank=True)
    created_at = models.DateTimeField("Создан", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлён", auto_now=True)

    class Meta:
        db_table = "tenders_orderestimate"
        ordering = ["-updated_at"]
        verbose_name = "Расчёт заказа"
        verbose_name_plural = "Расчёты заказов"

    def __str__(self):
        return f"{self.order_number} — {self.name}"


class OrderLine(models.Model):
    assistant_read_hidden_fields = {
        "nmck_unit", "material_unit", "application_unit", "logistics_unit", "requirements", "group_key", "group_name",
    }

    estimate = models.ForeignKey(OrderEstimate, verbose_name="Расчёт заказа", on_delete=models.CASCADE, related_name="lines")
    name = models.CharField("Наименование", max_length=500)
    quantity = models.DecimalField("Количество", max_digits=14, decimal_places=2, null=True, blank=True)
    nmck_unit = models.DecimalField("Цена за единицу", max_digits=14, decimal_places=2, default=Decimal("0"), editable=False)
    material_unit = models.DecimalField("Материал", max_digits=14, decimal_places=2, default=Decimal("0.00"))
    application_unit = models.DecimalField("Нанесение", max_digits=14, decimal_places=2, default=Decimal("0.00"))
    logistics_unit = models.DecimalField("Логистика", max_digits=14, decimal_places=2, default=Decimal("0.00"))
    product_url = models.URLField("Ссылка", max_length=1000, blank=True)
    comment = models.CharField("Комментарий", max_length=500, blank=True)
    requirements = models.JSONField("Требования", default=dict, blank=True)
    group_key = models.CharField("Идентификатор группы позиций", max_length=80, blank=True, help_text="Объединяет позиции только внутри этого расчёта.")
    group_name = models.CharField("Название группы позиций", max_length=120, blank=True)
    unit_cost = models.DecimalField("Себестоимость за единицу", max_digits=14, decimal_places=2, null=True, blank=True)
    sale_unit = models.DecimalField("Цена продажи за единицу", max_digits=14, decimal_places=2, null=True, blank=True)
    manual_price = models.BooleanField("Ручная цена", default=False)
    sort_order = models.PositiveIntegerField("Порядок", default=0)
    is_active = models.BooleanField("Включена в расчёт", default=True)

    class Meta:
        db_table = "tenders_orderline"
        ordering = ["sort_order", "pk"]
        verbose_name = "Позиция расчёта заказа"
        verbose_name_plural = "Позиции расчётов заказов"

    def __str__(self):
        return self.name


class OrderPreferences(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, verbose_name="Пользователь")
    default_board = models.ForeignKey(
        "tenders.WorkBoard", on_delete=models.SET_NULL, null=True, blank=True, verbose_name="Доска по умолчанию",
    )

    class Meta:
        verbose_name = "Настройки заказов"
        verbose_name_plural = "Настройки заказов"
