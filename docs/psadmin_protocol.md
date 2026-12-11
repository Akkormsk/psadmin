# PSADMIN — технические протоколы

[Правила разработки](../AGENTS.md)

## Общесистемные направления
| Направление | Протокол |
|---|---|
| Архитектура и данные | [architecture](protocols/architecture/protocol.md) |
| Окружения и выпуск | [operations](protocols/operations/protocol.md) |
| Общий интерфейс | [interface](protocols/interface/protocol.md) |
| Интеграции и учёт внешних расходов | [integrations](protocols/integrations/protocol.md) |

## Функциональные направления
| Направление | Протокол |
|---|---|
| Ассистент и знания | [assistant](protocols/assistant/protocol.md) |
| Документы и распознавание | [documents](protocols/documents/protocol.md) |

## Незавершённый переход документации
Действующие прежние контракты ещё требуют смысловой сверки перед объединением в protocol.md направления. Не создавать новые документы в старой плоской структуре. Утверждённые условия не отменяются переименованием. Новые направления открываются по согласованию; пустые папки заранее не создаются.

| Направление | Прежние контракты |
|---|---|
| Тендеры | [Данные](protocols/tender-data.md), [Карточка](protocols/tender-ui.md), [Входящие](protocols/incoming.md), [Сбор](protocols/intake.md), [ЕИС](protocols/eis.md), [ЕАТ](protocols/eat.md), [История](protocols/tender_history.md) |
| Производство, расчёты и контрагенты | [Производство](protocols/production.md), [Расчёт](protocols/calculation_v2.md), [Каталоги](protocols/catalog_cascade.md) |
| Заказы и исполнение | [Заказы](protocols/orders.md), [Доски](protocols/workboards.md) |
| Окружения | [Переход выпуска](protocols/production-release.md) |

Незавершённые задачи: [архитектурная приёмка](protocols/architecture/work.md), [переход документации и выпуска](protocols/operations/work.md).

Активная работа: [ручная цена этапа (действующий переходный протокол)](protocols/production.md); [унаследованная работа ассистента](protocols/assistant/work.md). Задача цены остаётся CODE_ONLY; приёмка и слияние отдельно.

Старые временные документы до сверки: [document-route-reliability.md](handoffs/feature/document-route-reliability.md), [release-followup.md](handoffs/feature/release-followup.md), [workboards.md](handoffs/feature/workboards.md), [test-server.md](handoffs/test-server.md).

История до перехода — [зафиксированная ревизия](https://github.com/Akkormsk/psadmin/blob/1d35d85ee756e662d584a3c8583ff754fb1eb8a6/docs/psadmin_protocol.md).
