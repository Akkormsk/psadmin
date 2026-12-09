# Hermes и бизнес-операции PSADMIN

[Главный индекс](../psadmin_protocol.md). Статус: CODE_ONLY; эта ветка не доставлена на TEST. Исторические эксперименты и старые агентские протоколы сохранены отдельно в legacy_agent/archive и Git.

## Архитектура

Hermes — штатный агент Nous Research. Нативные Responses API, session cursor, memory, skills, tool search и конфигурация принадлежат Hermes. PSADMIN не воспроизводит цикл агента. Бизнес-операции, валидация, права, ID, расчёты, подтверждения и квитанции принадлежат PSADMIN. Web и будущие каналы используют один бизнес-исполнитель.

- SOUL.md задаёт роль и бизнес-границы; предметные навыки оформляются штатным SKILL.md только при доказанной необходимости. Не импортировать Legacy rules, планировщик, историю, старые схемы Function Calling или исходники. Не подключать репозиторий к профилю.
- MCP использует официальный SDK, стандартные schemas, list_tools и call_tool. Нейтральные business_registry, business_read, business_capabilities и business_action_requests — единый серверный контракт; mcp_bridge адаптирует его без модельного цикла. Используются существующие доменные сервисы UI, не дубликаты.
- Hermes контейнеру монтируется только отдельный профиль, не приложение, Git, Legacy или Docker socket. Используется private loopback MCP, отдельный ключ, серверная привязка единственного активного запуска к владельцу; запрещено менять пользователя или вызывать операции вне запуска.
- READ использует ORM validator, разрешённые поля и связи, стабильные ID и общие представления экрана; расчёты и агрегаты выполняет backend. Не угадывать ID, не расширять ранее выбранный набор при уточнении.
- ACTION подготавливает проверенное предложение, не выполняет запись. Подтверждает только владелец кнопкой; повтор, stale и отмена безопасны. Специализированный платный анализ объявляет effect и бюджет до подтверждения; MCP prepare не вызывает модель. Статус запуска фоновой работы не равен завершению.
- Две операции обновления — список входящих и конкретный тендер — используют штатные pull_tenders_now и refresh_document_analysis. Не создавать отдельный сборщик/анализатор. Все опубликованные и доступные владельцу операции должны быть видны в фактическом private MCP; явные исключения технических, внутренних или массовых платных операций проверяются отдельно.
- Прежние URL и ID бизнес-операций, таблицы БД, подтверждения и история сохраняются. Legacy engine живёт только в legacy_agent и не импортируется MCP. Не использовать его документы как контекст Hermes.

## Выбор агента

PSADMIN_AGENT_MODE задаёт оператор в окружении TEST: hermes (по умолчанию), legacy, auto. В auto только новая беседа выбирает Hermes по readiness и короткому /health; иначе Legacy. Никакого перехода при неопределённом или уже начатом запросе, никакого повтора действия другим агентом. В hermes сбой означает ошибку, не Legacy. В legacy Hermes не допускается к private MCP. Старые пустые engine_key считаются Legacy. Не менять PROD до отдельного разрешения.

## Проверки перед активацией

Сначала статические границы, полный аудит операций и фактического native MCP catalogue, offline регрессии обеих кнопок и confirmation, проверка изоляции профиля. Не включать Hermes или запускать платные тесты до приёмки. Доступность модели и реальные расходы проверяются по журналу фактического обращения, а не только конфигурации.

Haiku ID anthropic/claude-haiku-5-5 предусмотрен конфигурацией. Историческое измерение #388: приветствие 8.706 s (4.005 s до провайдера), финансовый READ 31.862 s, 8 успешных model requests, 3 tool_search + describe до первого READ, фактическая работа инструментов около 0.358 s. Legacy #385 greeting 2.138 s. Это не одинаковые модели/условия; причина требует сравнения. #389 — Legacy, не Hermes. Не уменьшать защитный RAM reserve и не менять ресурсы без измерений. Сравнить новые беседы одной модели, latency до провайдера/в провайдере, MCP, повторные вызовы, токены, cache, CPU/RAM. Не запускать платный автодиагноз.

## Документация производителя

- https://hermes-agent.nousresearch.com/docs/user-guide/features/mcp
- https://hermes-agent.nousresearch.com/docs/guides/use-mcp-with-hermes
- https://hermes-agent.nousresearch.com/docs/user-guide/features/tool-search
- https://hermes-agent.nousresearch.com/docs/user-guide/configuration
- https://hermes-agent.nousresearch.com/docs/user-guide/docker
- https://hermes-agent.nousresearch.com/docs/user-guide/features/api-server

Сравнивать рекомендации с фактически закреплённым Docker image digest, не предполагать совместимость новых настроек. Изменять только подтверждённые параметры нативного профиля.

## Аудит разделения — 08.12.2026

На коммите fe7d67bb полный статический аудит: 127 обнаруженных серверных операций записи, 111 опубликованы, 16 явных исключений, пропусков нет; фактический каталог private MCP — 121 инструмент. Сверка восьми app-owned библиотек с ff926227 не выявила исчезнувших идентификаторов; добавлен tender.pull_incoming. Платные предметные действия публикуются только как предложения с подтверждением. Проверяется отдельно закрытый RunBoundBridge, а не только общий MCPReadBridge.

Исключения: загрузка аватара/фона и бинарных документов через браузер, подписанный webhook банка, внутренняя лаборатория, старые маршруты разбора документов и редактор старых позиций (заменены предметными операциями), массовая проверка профиля. Последняя требует отдельной предметной проверки: при Calculation V2 её старый launcher не запускает работу; не добавлять в MCP фиктивный запуск. Аудит покрывает обнаруженные серверные операции записи и опубликованные READ-ресурсы, а не произвольный перебор всех кнопок браузера.

Тесты кода и PostgreSQL не означают доставку на TEST. Предыдущий isolated VDS HTTPS probe остановился до запуска по защите RAM (529 MiB при требовании 640 MiB). Порог не менять ради прохождения. Hermes/Haiku и платные сравнительные запуски не активировать на стадии разделения.


## Переключатель режима в чате

На TEST существующий доступ администратора к чату является единственным пользовательским разрешением. Выбор Hermes / Legacy / Auto сохраняется на сервере (ChatEngineControl), не в localStorage и не только в текущей вкладке. PSADMIN_AGENT_MODE задаёт стартовое значение до первого явного выбора; PROD без изменений. Смена режима атомарно создаёт новую беседу, история остаётся с исходным engine_key. Старые пустые engine_key отображаются как Legacy. Существующая беседа другого режима доступна для чтения. Во время HTTP-операции или неизвестного запуска Hermes смена блокируется. Защитный busy_token освобождается после завершения запроса; после аварийного завершения процесса оператор обязан сверить фактическое состояние перед очисткой token, автоматического сброса нет. Переключение не запускает контейнер, не меняет модель, не вызывает провайдера; Auto проверяет готовность только перед созданием беседы. Модель показывается по реальной телеметрии, а не по предположению.

08.12.2026 — CODE_ONLY: интеграция поверх TEST 374a4b38, без изменения сервера. Сохранены новые предметные обработчики постоянных ID и их миграции; ChatEngineControl перенесён на 0073, дублирующая миграция меток ЕИС не добавлена. Не считать TEST_VERIFIED до завершения проверок общего коммита и фактического релиза. Предыдущая выкладка ID 48026991218 завершилась ошибкой двух серверных тестов; её исправление остаётся у владельца задачи ID. Не запускать повторный деплой поверх незавершённого исправления.

08.12.2026 — TEST release 54d25651: web healthy, migration 0073 applied, deployment acceptance failed on three regressions (two inherited, one test fixture assumed Legacy). The next candidate explicitly tests Legacy deletion and Hermes archive/unknown-run protection under TEST mode, checks independent reading vs effective assignment without changing ID writers, and uses a real DB-backed card fixture. Activation additionally inspects actual container mounts, security, environment and private MCP catalogue parity while blocking Legacy imports. No paid inference is part of automatic activation. Do not mark TEST_VERIFIED before actual activation and checks.

08.12.2026 — reverse import boundary: shared dispatch errors and receipt presentation are neutral; Legacy confirmation no longer imports Hermes transport. Test blocks imports of Hermes runtime while loading Legacy and resolving its tools. Cross-engine attachment POST rejected; native session/cursor, memory and chat history do not transfer.

## 08.12.2026 — retire local runtime; provider-neutral TEST external READ

Owner decided to remove local Hermes and retain historical conversations for comparison. The shared business registry and MCP bridge remain the single contract. No automatic Hermes activation on TEST release. The retirement script must verify TEST identity, refuse running/unknown turns, retain TEST DB history and compact native history, remove only the dedicated container/image/profile; never prune shared storage or touch PROD. Explicit future reactivation requires a new operator decision.

The first external acceptance route is `https://test.admin.psodin.ru/mcp/business`, using the same SDK and bridge as local MCP, separate from the isolated fixture `/mcp`. It is closed unless `PSADMIN_EXTERNAL_MCP_ENABLED=1` and `PSADMIN_EXTERNAL_MCP_GRANTS` is explicitly configured on TEST. Each grant is keyed by SHA-256 of its high entropy bearer; value has owner_id, expires_at (Unix seconds), tools (explicit read_* names). No wildcard or action grant. Use distinct short-lived credentials, keep them out of chat and repository; issue/revoke by updating protected TEST environment and recreating TEST web. No model calls. Per-worker rate/concurrency bounds. This is owner READ acceptance, not authorization for customer/sales roles or remote actions. Action proposals through a separate bound conversation with existing owner confirmation need independent acceptance before enabling. No agent-specific domain handlers. Compact schemas expose short choice lists, responses retain canonical values and sparse presentation. Measure real OpenClaw tool selection and latency before further optimisation. Never mark deployed or connected based only on code.

## 08.12.2026 — OpenClaw chat integration candidate (CODE_ONLY)

Native Gateway Chat Completions API, not a second agent loop. Existing admin chat selector exposes OpenClaw and Legacy only when the retired local runtime, external READ pilot and explicit OpenClaw flags are all present on TEST. Requires `PSADMIN_OPENCLAW_ENABLED=1`, `PSADMIN_OPENCLAW_OWNER_ID` equal to the external MCP grant owner, `PSADMIN_OPENCLAW_API_URL` (a loopback-only private forward to `/v1/chat/completions`) and a separate `PSADMIN_OPENCLAW_API_TOKEN`. No public Gateway ingress, no tokens in source or logs. The native Gateway must remain continuously available, and the MCP grant must be unexpired. Deploy infrastructure and actual Gateway compatibility with the installed OpenClaw version remain unverified. The mode is disabled by default. The pilot accepts text only; no attachments or ACTION. Native session key is unique per conversation, only the new user message is sent, existing history is retained, and unknown turns are not automatically replayed. Per-turn elapsed time and available usage are displayed; missing usage stays unknown. Existing Legacy and historical Hermes dispatch remain independent. No PROD change. Offline regression and actual TEST connectivity must pass before activation. Official API: https://docs.openclaw.ai/gateway/openai-http-api.

## 09.12.2026 — managed external READ grants (CODE_ONLY)
Data / Integrations uses the existing administrator role and registry READ resource names. New credentials are generated once in the authenticated browser response, stored only as SHA-256, with explicit tool names and 1/7/30 day expiry; revocation is effective on the next request without restart. Existing environment grants remain isolated compatibility for operator pilots; they are not represented as UI-managed credentials. Existing TEST host/HTTPS/enable flags and active superuser check remain authoritative. No assistant credential tools, no ACTION, no PROD activation. Data requires superuser for direct access. Tests and deployment verification required.

09.12.2026 — owner requested optional unlimited lifetime and select all currently published READ tools. Managed grants use NULL expiry only for an explicit unlimited selection; legacy environment grants still require expiry. All selection stores explicit tool names, not a wildcard; future resources do not expand existing grants. Revocation remains immediate on subsequent requests. Migration preserves existing finite expirations. CODE_ONLY pending tests and deployment.

09.12.2026 — integration browser POST returned CSRF 403. The page's no-referrer policy conflicts with HTTPS CSRF referer fallback when no Origin is sent. Use same-origin referrer policy, preserving cross-origin privacy, no-store, and CSRF enforcement. Add regression with enforce_csrf_checks=True, same-origin referer, missing and foreign referer rejection, issue and revoke. Exact production browser failure reason not independently logged; CODE_ONLY until TEST verification.
