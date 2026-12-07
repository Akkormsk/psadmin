# Goal
Универсальный MCP для PSADMIN и минимальная интеграция готовых внешних агентов. Утверждённое решение: [общий ассистент](../protocols/assistant.md). Не строить второй агент, legacy сохранять только временно до cutover.

# Completed
Синхронизация ветки с TEST `2928f46bde2bfca0a1993ed40762391f78785ca0`. Независимый клиент и MCP READ bridge; 11/11 offline тестов и strict coverage PASS на `b571325795c1bfe97c4374a6e9e47dd476b321df` ([MCP](https://github.com/Akkormsk/psadmin/actions/runs/47756030803), [coverage](https://github.com/Akkormsk/psadmin/actions/runs/47756030757)). Hermes health на временном runner PASS, VDS-пилот приостановлен. План удаления legacy уточнён владельцем.

# M1
Подготовлен защищённый Streamable HTTP factory, без публичного адреса. CI TCP loopback и strict coverage PASS (14/14). Подготовлена одноразовая проверка HTTPS на VDS без Caddy/деплоя/рабочей БД; результат не подтверждён до завершения Actions.

# Current State
CODE_ONLY. Нет публичного HTTP MCP, ACTION, реального внешнего агента, ключа или платных вызовов. Старый M3 и PROD/TEST не изменены.

# Next Step
Подготовить стандартный защищённый MCP HTTP для TEST (только READ и обезличенная выборка). Проверить транспорт, авторизацию, отзыв ключа, область доступа и отсутствие записей с независимым клиентом. Затем ACTION preview и существующее подтверждение, без переноса старого агентского цикла. Codex подключить при необходимости ответственной интеграции прав/записи; простые проверки выполнить без него. После готовности MCP — сравнить готовые агенты на одинаковых сценариях и выбрать. Не подключать реальные данные или deploy без предусмотренного разрешения.

# M2
Добавлены общий owner discovery READ/ACTION, независимый preview/receipt через существующую кнопку и SQL-рейтинг сохранённых архивных снимков. Проверки запущены; публичный адрес и боевой scope не открыты. VDS HTTPS предыдущего SHA: 4/4 PASS, 152.8 MiB observed, без OOM. После CI — проверить полноту схем/ссылок/побочных эффектов, затем отдельное согласование публикации защищённого TEST.

# M3 security/public pilot
Подготовлены изолированный fixture service, TEST-only proxy/Compose profile и activation gate (CODE_ONLY). Рабочая TEST БД не открывается. Последний штатный TEST deploy 47773414343 failure двух проверок монитора ЕИС; не обходить, не менять PROD/Caddy. До публичного подключения нужны успешный TEST release содержащий proxy и отдельный secret PSADMIN_MCP_TEST_TOKEN, явный target SHA. Проверка CI ещё выполняется.

CI 0db90db PASS: SQLite 43/1 SKIP, PostgreSQL 29, SDK through WSGI/Unix socket, coverage. Activation intentionally skipped (no target/credential). Latest TEST hotfix integrated; fix two monitor test environments, verify limits, rerun CI. No actual publication.
