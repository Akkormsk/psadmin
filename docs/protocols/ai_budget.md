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

## 07.12.2026 — решение владельца, CODE_ONLY

Запрещены неявные денежные потолки и резервы в рабочих сценариях. Отсутствие заданного лимита означает отсутствие денежного ограничения, а не 10/30/2/3 ₽. При обнаружении новых искусственных ограничений удалять их, не заменять другим числом. Сохранять фактический учёт расходов, явные операторские бюджеты (включая отдельный допуск фонового worker), ограничения провайдера, проверку достоверности ответа и защиту от неопределённого списания. Лимиты из исторических пилотов не переносить в рабочий код. Не запускать платные проверки без разрешения.

Проверка выпуска: при расширении набора регрессий старые ошибки сравнивать с неизменённым main; новые падения блокируют выпуск. Существующие ошибки не считать устранёнными. Проверки офлайн, без платных вызовов.


Hermes manual chat pilot: store native response usage (input/output/cache/reasoning/API call count only if supplied), tool output count, elapsed time and start/end timestamps on each visible assistant event. GPT-6 Luna public ordinary rate 14/68 RUB per million input/output tokens verified 07.12.2026 (https://timeweb.cloud/services/ai-gateway); estimate without cache adjustments only, not actual billing. Missing usage/rate/count is unknown, never zero. Shared export includes per-turn metadata and total only when all turns have estimates. Actual Timeweb charges and actual provider request counts reconcile using the dedicated key request logs (https://timeweb.cloud/docs/ai-gateway/logs); no confirmed direct billing API or actual reconciliation in this change. Provider key cap remains mandatory.

Hermes performance observability: use native observer hooks (provider attempts, errors, auxiliary calls, tools and compaction), existing private log and native session statistics. Request field byte sizes are not token attribution; native usage counts are not an invoice. Do not invent cache rates or sum duplicate events. No arbitrary thresholds, self-optimizing paid analyzer, or separate planner; measure real user turns first. Actual charges require provider log reconciliation. Retain authorized provider budget and resource safety gates.

386 observer: provider reported prompt_tokens 8077, input_tokens 3, cache_write_tokens 8074, cache_read_tokens 0, reasoning_tokens 24, output_tokens 36. Do not add prompt_tokens to the cache breakdown; normalized totals and provider tariff may differ. Real billing remains unknown. Avoid eager tool listing using the native bare bridge, not arbitrary size thresholds.

387 native observer confirmed listing-off cut greeting prompt from 8077 to 4639 tokens, but initial system prompt 14598 bytes and irrelevant skill_view response 19237 bytes inflated capability question. Native cache reused 4636 of 4679 first follow-up prompt tokens; actual Timeweb charge remains unverified. Specialize the native profile; do not weaken reasoning or resource safety limits without evidence.

Haiku TEST pilot: existing ordinary rates 13.5/67.5 RUB per million input/output vs Luna 14/68; account-verified Haiku cache read 1.35 and write 16.875 per million in shared intake estimator. Dedicated key GET /models confirmed both IDs; no inference. Per-model prompt_caching:true uses Hermes native cache markers; TTL left native. Cache hit rate, actual billed total and any upstream fallback require real user receipts. Ordinary estimates are not actual charges. Disable unsolicited background review; no automated paid test requests.