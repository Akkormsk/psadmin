# Расходы и бюджеты ИИ

[Главный индекс](../assistant_protocol.md)

Исторические суммы, лимиты и результаты конкретных V2-запусков сохранены в [Calculation V2](calculation_v2.md). Они не дают нового разрешения на платный запуск.

## 6. Расход и баланс

Разработка и тесты — только на моках, отдельная тестовая БД, сеть
заблокирована (`tenders.test_cascade*`). Рабочий кэш, production и баланс
изменениями не трогать. После каждого живого прогона нужно знать реальный
расход Timeweb — токены фиктивного ответа мока расходом не являются. Живой
платный замер — отдельный явный запуск, после успешного `preflight`.

`tenders/gateway_budget.py`: `account_balance()` (баланс Timeweb Cloud,
`manage.py gateway_balance`), `spend_rub(usage, model)` (оценка стоимости
вызова из точных токенов ответа), `RATES_RUB_PER_M` (тарифы моделей, ₽ за 1M
токенов — обновлять из дашборда AI Gateway при появлении новых моделей).

Hermes manual chat pilot: store native response usage (input/output/cache/reasoning/API call count only if supplied), tool output count, elapsed time and start/end timestamps on each visible assistant event. GPT-6 Luna public ordinary rate 14/68 RUB per million input/output tokens verified 07.12.2026 (https://timeweb.cloud/services/ai-gateway); estimate without cache adjustments only, not actual billing. Missing usage/rate/count is unknown, never zero. Shared export includes per-turn metadata and total only when all turns have estimates. Actual Timeweb charges and actual provider request counts reconcile using the dedicated key request logs (https://timeweb.cloud/docs/ai-gateway/logs); no confirmed direct billing API or actual reconciliation in this change. Provider key cap remains mandatory.

Hermes performance pilot: reported Responses token counters are not an invoice; ordinary tariff excludes cache discount and any unreported native auxiliary calls. Numeric MCP timings and sizes are not model-call counts. No unsupported cache price assumptions or paid diagnostics. Provider log reconciliation still required. Native compression may incur an auxiliary model call during the user's authorized turn; deterministic pruning does not.
