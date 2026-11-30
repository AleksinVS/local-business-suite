# Развертывание и проверка системы памяти

## Назначение

Этот документ описывает, как включить и проверить memory service после обновления проекта. Общий production deploy описан в `docs/deployment/DEPLOYMENT.md`; здесь перечислены дополнительные шаги для памяти.

## Что добавляется

Код (после ADR-0030 packets 01-08):

- Django app `apps.memory` (канон + reconciler + единая очередь + ревью через git + словарь рёбер + заглушки data store) и `apps.filehub` (замороженное автоупорядочивание файлов, вынесено из `apps.memory`);
- контракты `contracts/ai/memory_sources.json`, `memory_profiles.json`, `memory_routing.json`, `memory_trust_policy.json`, `memory_claims_policy.json`, `memory_retrieval_budget.json`, `memory_ingestion_profiles.json`, `memory_file_organization_profiles.json`, `memory_graph_schema.json` (контролируемый словарь типов рёбер для `relations:`, не LLM-схема);
- схемы `contracts/schemas/memory_*.schema.json`;
- AI tool `memory.search` — параметры `query`/`limit`/`sensitivity`/`corpus` и необязательный `bundle_id` для Wiki (ADR-0030 решение 6); `search_mode`/`ranking_profile`/`include_source_data` отклоняются явной ошибкой;
- pull-reconciler `memory_reconcile` (`--dry-run`, `--force`, `--wiki-bundle <id>`) и сверка `memory_verify_knowledge_files`;
- management commands `memory_sync_source`, `memory_reindex`, `memory_eval`, `memory_export_knowledge_files`, `memory_migrate_legacy_knowledge`;
- фоновые команды над единой очередью `memory_queue_worker`, `knowledge_reflection_worker` (регенерация `index.md`/`log.md`, предложение кандидатов), `memory_file_backed_e2e`, `memory_file_content_search_e2e`;
- external connector commands `memory_external_enqueue`, `memory_external_worker`, `memory_external_queue_status`, `memory_external_cleanup` (та же таблица-очередь `MemoryExternalConnectorJob`, что и у остальных фоновых задач памяти);
- e2e acceptance-набор блока `memory_alignment_acceptance_e2e` (`apps/memory/management/commands/`).
- file source auto organization commands `memory_file_organization_baseline`, `memory_file_incoming_worker`, `memory_file_structure_stats`, `memory_file_move_worker`, `memory_file_auto_organization_e2e` — теперь в `apps.filehub.management.commands`, функционально не изменились, но приложение заморожено.

Выведенные команды (не существуют в коде после ADR-0030): `memory_graph_extract`, `memory_graph_schema_discover` (заменены словарем типов + валидатором `relations:` + `memory_reconcile`), `knowledge_writer_worker`, `knowledge_index_worker` (заменены синхронной записью `memory.remember` + `memory_reconcile`), `memory_reflect_chats` (обработка очереди ушла в прямую запись; ночная рефлексия — `knowledge_reflection_worker`).

Runtime data:

- `data/contracts/ai/` — runtime copies only for documents whose registry
  `active_backend` is still `legacy_file`; `git_static` documents (claims,
  analytics and integration registry) are read from Git through the
  ConfigDocumentRepository and are not copied;
- `data/knowledge_repo/` — runtime Git-репозиторий принятых знаний — **канон** (см. «Резервное копирование `data/knowledge_repo/`» ниже);
- основная PostgreSQL database — данные AI-чатов, metadata памяти (пересобираемая проекция канона), управляющие модели аналитики, единая очередь `MemoryExternalConnectorJob` и таблица рёбер `MemoryKnowledgeEdge`;
- PostgreSQL full-text таблица `MemoryFullTextIndex` — production индекс поиска по памяти;
- `data/db/*.sqlite3` — legacy/dev источники миграции, не production target основного репозитория;
- `data/indexes/` — generated dev/legacy SQLite FTS и vector indexes;
- `data/processing/` — временные raw/safe/extraction зоны;
- `data/memory/safe_corpus/` — legacy compatible safe text для старого ingestion слоя;
- `data/memory/manifests/` — manifests;
- `data/memory/external_api/` — normalized landing zone for external information system connectors;
- `data/memory/queues/` — dev/legacy standalone external connector queue backend;
- `data/memory/reconcile_state.json` — состояние сверки исторического корпуса (Git HEAD, наблюдавшийся в начале последнего записанного прохода, и время прохода);
- `data/memory/eval/` — eval reports.

Эти runtime data не коммитятся в основной репозиторий кода, но `data/knowledge_repo/` — это отдельный git-репозиторий сам по себе (см. backup ниже).
Основной web-образ поэтому обязан содержать исполняемый файл `git`; без него
`memory.remember`, reconcile после восстановления и сквозная проверка памяти
завершаются до записи канонического файла.

## Перед деплоем

На staging или локально:

```bash
python manage.py makemigrations --check --dry-run
python manage.py check
python manage.py validate_architecture_contracts
python manage.py test apps.core.tests apps.memory.tests apps.ai.tests apps.analytics.tests
```

Ожидаемо:

- миграции не требуют генерации новых файлов;
- architecture contracts valid;
- тесты проходят.

## Production deploy

Обычный Docker deploy:

```bash
./deploy.sh
```

Production entrypoint выполняет:

```bash
python manage.py migrate --noinput
python manage.py collectstatic --noinput
python manage.py seed_roles
```

После деплоя обязательно проверить, что миграции применились до запуска memory commands. Если деплой не использует стандартный entrypoint, выполнить вручную:

```bash
python manage.py migrate --noinput
```

После первого обновления на раздельные базы выполнить перенос legacy-данных:

```bash
python manage.py migrate_legacy_chat_db --dry-run
python manage.py migrate_legacy_chat_db
python manage.py migrate_legacy_analytics_control_db --dry-run
python manage.py migrate_legacy_analytics_control_db
python manage.py memory_migrate_legacy_knowledge --dry-run
python manage.py memory_migrate_legacy_knowledge
python manage.py memory_verify_knowledge_files --strict
```

## Runtime contracts

Явная команда `bootstrap_runtime` создаёт каталоги, но не копирует документы
`git_static` или `database_override` из `contracts/` в `data/contracts/`.
Существующие legacy runtime-копии не удаляются и не перезаписываются: они
сохраняются как переходный backup до отдельного migration/cutover окна.

После обновления с добавлением `memory.search` и memory contracts проверить:

```bash
python manage.py validate_architecture_contracts
```

Если команда показывает ошибку для memory-документа, проверить его operation
snapshot, Git-дефолт и состояние PostgreSQL. Для временно оставшегося legacy
backend отсутствие канонической рабочей копии безопасно означает проверенный
Git-default; отсутствующий явный env override остаётся fail-closed.
`bootstrap_runtime` новые database/static копии не создаёт.
`analytics`, integration registry и claims policy — `git_static`: их runtime-
копии не нужны.
Изменение DB-документа с `requires_reindex` создаёт durable outbox-задание в
той же транзакции; worker начинает тяжёлую переиндексацию только после commit.

```bash
python manage.py bootstrap_runtime --dry-run
python manage.py validate_architecture_contracts
```

Перед миграцией или включением DB-ready документа сохранить backup runtime
contract, если он редактировался через UI или вручную. Для такого документа
сначала проверить allowlist и рабочую ревизию в PostgreSQL; после явного
переключения effective value берётся из `RuntimeSettingDocument`, а не из
legacy-файла. Это операционная проверка, а не автоматический production
cutover.

## Резервное копирование `data/knowledge_repo/` (канон)

`data/knowledge_repo/` — не обычные runtime data: это единственный источник истины для текста и метаданных знания (ADR-0030 решение 1). Потеря этого репозитория без резервной копии means потерю знания безвозвратно, даже если PostgreSQL-проекция (`MemoryKnowledgeItem`, FTS, `MemoryKnowledgeEdge`) цела — проекция без канона не пересобирается.

Обязательная политика (выбрать один вариант или оба):

1. **Удаленный git-репозиторий (предпочтительно).** `data/knowledge_repo/` — обычный git-репозиторий; добавить `remote` (приватный Git-хост или bare-репозиторий на резервном хранилище) и push после записи:

   ```bash
   git -C data/knowledge_repo remote add backup <url-приватного-репозитория>
   git -C data/knowledge_repo push backup --all
   ```

   Периодичность — не реже, чем допустимое окно потери данных для организации (RPO); минимум раз в сутки, для активно используемых порталов — после каждого крупного батча записи или по таймеру каждые 5-15 минут.

2. **Файловый backup.** Если удаленный git недоступен (изолированная сеть), делать снимок каталога целиком (включая `.git/`) на резервное хранилище стандартными средствами бэкапа хоста (тот же механизм, что и для `data/db/`, media и прочих runtime data). Файловый backup обязан включать `.git/`, иначе история и возможность `git filter-repo` (см. `docs/guides/MEMORY_USER_GUIDE.md`, «Мягкое удаление») будут потеряны вместе с рабочими файлами.

При восстановлении текущей установки развернуть согласованные резервные копии Git-канона и БД, содержащей карточки и настройки доступа. Затем выполнить `python manage.py memory_reconcile --dry-run` и `python manage.py memory_reconcile --force`. Для исторических страниц команда читает файлы рабочего дерева по путям уже зарегистрированных **активных** карточек. Флаг `--force` обходит проверку хеша/метаданных для этих карточек. Он не создаёт карточки неизвестных файлов и не гасит карточки отсутствующих файлов. Отметка `last_commit` сохраняется для диагностики, а не заменяет опись раздела. При пустой БД восстановление исторических карточек требует бэкапа БД. Зарегистрированные разделы OKF отдельно поддерживают полную пересборку из Git при восстановленных пользователях, настройках доступа и источниках.

## Подключение раздела OKF

**Версия формата.** Сейчас создание/редактура рассчитаны на OKF 0.2 и CROW 1.0.5. Целевой профиль 0.3 описан в [CROW-04a](../architecture/lbs-factory/12_CROW_IMPLEMENTATION_PLAN.md#crow-04a--переход-на-okf-v03); не меняйте okf_version на рабочем разделе вручную и не запускайте native rebuild для обновления. Для нового 0.3 раздела сначала нужна совместимая реализация reader/writer. CROW 1.0.5 при генерации корневого индекса может заменить весь frontmatter. Сохраняйте резервную Git-копию; нативные мутации 0.3 на каноне включаются только после проверки.

Регистрация по умолчанию пуста. Для первого стенда используйте новый тестовый раздел, синтетические материалы и отдельного технического пользователя Django для поля `created_by` у восстанавливаемых карточек. Присвоение пользователю этой роли не выдаёт ему прав на статьи и не свидетельствует об авторстве их содержания. Пример для нового технического пользователя с отключённым входом:

```bash
python manage.py migrate --noinput
python manage.py shell -c 'from django.contrib.auth import get_user_model; u, created = get_user_model().objects.get_or_create(username="wiki-projection", defaults={"is_active": False}); print(u.pk)'
```

В приватном env-файле хоста (`deployments/<host>/.env` в типовой Docker-установке) задайте переменные для web-процесса и запускаемых им команд. Ниже `42` — пример ID технического пользователя, `17` — пример ID существующего активного автора теста. Подставьте фактические значения. После изменения конфигурации пересоздайте процесс с новым окружением и повторите сверку.

```dotenv
LOCAL_BUSINESS_WIKI_BUNDLES='{"manuals":{"path":"org/crow/manuals","projection_user_id":42,"read_tokens":["user:17"],"write_tokens":["user:17"],"note_read_tokens":{},"sensitivity":"internal","model_context":true}}'
LOCAL_BUSINESS_WIKI_SEARCH=basic
```

Путь раздела относителен к runtime-репозиторию знаний, по умолчанию `data/knowledge_repo`. Если тестовый репозиторий новый, создайте его в предназначенном для стенда каталоге командой `git init <каталог>`. В существующем checkout убедитесь, что выбрали правильный Git-корень. Ниже пример для **нового** `org/crow/manuals` внутри подтверждённого репозитория. Используйте настроенную в этом репозитории Git identity оператора. Существующие файлы раздела сохраняйте.

```bash
repo="${LOCAL_BUSINESS_KNOWLEDGE_REPO_DIR:-${LOCAL_BUSINESS_DATA_DIR:-data}/knowledge_repo}"
git -C "$repo" rev-parse --show-toplevel
mkdir -p "$repo/org/crow/manuals"
test ! -e "$repo/org/crow/manuals/index.md" && printf '%s\n' '---' 'okf_version: "0.2"' '---' '' '# Notes' > "$repo/org/crow/manuals/index.md"
git -C "$repo" add -- org/crow/manuals/index.md
git -C "$repo" commit --only -m "Initialize manuals OKF bundle" -- org/crow/manuals/index.md
git -C "$repo" rev-parse HEAD

python manage.py memory_reconcile --wiki-bundle manuals --dry-run
python manage.py memory_reconcile --wiki-bundle manuals --force
python manage.py ai_skill_list
```

Стартовый `index.md` закрепляет существование пустого раздела в Git. Опись подтверждённого пустого дерева позволяет снять исчезнувшие Notes. Отсутствующий путь или недоступный Git-корень дают ошибку и сохраняют карточки. `--dry-run` показывает `created/updated/moved/deleted`, статус и SHA. `--force` перечитывает зафиксированную ревизию и пересобирает карточки. Успех обозначается `status: ready` с полным SHA. БД хранит состояние последнего прохода в `WikiBundleCheckpoint`. Если владелец получил `index_pending` после успешной правки, нужно повторить сверку и проверить возвращённый SHA. Повторной публикации Markdown не требуется.

**Движок и модель.** Для `basic` достаточно стандартного web-образа. Сборка с `LBS_WITH_CROW=1` включает CROW и зависимости локальных векторов: CPU PyTorch и `sentence-transformers` из `requirements-embeddings.txt`. Веса модели готовятся отдельно. Пример для штатного production Compose при заданном `LOCAL_BUSINESS_ENV_FILE`:

```bash
docker compose -f docker-compose.prod.yml build --build-arg LBS_WITH_CROW=1 web
```

Для этой сборки укажите `LOCAL_BUSINESS_WIKI_SEARCH=crow` в окружении web. Это значение по умолчанию для выбора движка; аргумент сборки по умолчанию равен `0`. В профиле `crow` выбран гибридный поиск BM25 + локальные векторы фрагментов. Настройка векторной модели отделена от модели классификатора:

```dotenv
LOCAL_BUSINESS_WIKI_SEARCH=crow
LOCAL_BUSINESS_WIKI_EMBEDDING_PROFILE=local_multilingual_v1
SENTENCE_TRANSFORMERS_HOME=/app/data/models/sentence-transformers
```

`local_multilingual_v1` — существующий профиль `BAAI/bge-m3` (1 024 измерения) в `memory_profiles.json`. `SENTENCE_TRANSFORMERS_HOME` в примере указывает на сохраняемый том Compose; каталог должен быть доступен пользователю web (UID 1000). Подготовьте веса отдельной операторской командой с разрешённым доступом к источнику модели, затем запустите web:

```bash
docker compose -f docker-compose.prod.yml run --rm --no-deps web python -c 'from sentence_transformers import SentenceTransformer; SentenceTransformer("BAAI/bge-m3", trust_remote_code=False)'
docker compose -f docker-compose.prod.yml up -d --no-deps web
```

Для установки без Docker в той же Python-среде, где работает Django:

```bash
python -m pip install 'torch==2.15.0+cpu' --index-url https://download.pytorch.org/whl/cpu
python -m pip install -r requirements.lock -r requirements-crow.txt -r requirements-embeddings.txt
python -m pip check
python -c 'from sentence_transformers import SentenceTransformer; SentenceTransformer("BAAI/bge-m3", trust_remote_code=False)'
```

Укажите общий для подготовки и web каталог `SENTENCE_TRANSFORMERS_HOME` вне Git. Это CPU-вариант; GPU-сборку PyTorch подбирают отдельно для хоста. Запишите ревизию весов при приёмке. При замене весов используйте новый неизменяемый локальный путь в embedding-профиле и перезапустите workers; не меняйте содержимое уже загруженной модели на месте.

Во время поиска модель загружается только из локальных файлов (`local_files_only=True`, `trust_remote_code=False`), без автоматического скачивания и внешнего embedding API. Ответ `knowledge.search` содержит `retrieval_mode=hybrid` и `degraded=false`. Если модель, зависимость, корректные векторы или бюджет обработки недоступны, возвращаются `retrieval_mode=bm25`, `degraded=true`, `degradation_reason=embedding_unavailable`; внутреннее исключение наружу не передаётся. Эти сведения также доступны в `memory.search.meta`. Наличие настройки само по себе не доказывает работу векторов.

Для намеренного режима BM25 задайте пустое `LOCAL_BUSINESS_WIKI_EMBEDDING_PROFILE`; зависимости векторов можно исключить из образа дополнительным `--build-arg LBS_WITH_WIKI_VECTORS=0` или установить только `requirements.lock` + `requirements-crow.txt`. Такой режим имеет `degraded=false`. `LOCAL_BUSINESS_WIKI_SEARCH=basic` сохраняет прежний путь без CROW. Пустой доступный корпус не загружает модель.

Векторные фрагменты охватывают всё тело статьи; производный кеш ограничен памятью worker, не содержит исходного текста и не требует отдельной БД или резервного копирования. Неизменившиеся входы модели переиспользуются; при следующем запросе пользователя/раздела устаревшие и недоступные записи исключаются. Если нужно немедленно удалить прежние производные данные из памяти всех workers, перезапустите соответствующие процессы. При запросе права и источники всё равно проверяются заново. [Контракт и ограничения](../architecture/lbs-factory/11_CROW_OKF_INTEGRATION.md#421-гибридный-поиск-lbs).

Установка CROW или embedding-модели не включает классификацию автоматически. Для `knowledge.compare` настройте совместимый локальный сервер, укажите `LOCAL_BUSINESS_WIKI_DECISION_PROVIDER=custom`, `LOCAL_BUSINESS_WIKI_DECISION_URL=http://127.0.0.1:<порт>/v1` и `LOCAL_BUSINESS_WIKI_DECISION_MODEL=<имя модели на сервере>`. Loopback относится к сетевому пространству web-процесса. Запросы к внешнему JEV через шлюз закрыты. При отсутствии классификатора поиск, чтение и запись сохраняются.

**Приёмка векторов.** Подтвердите фактический гибридный режим в ответе, затем проверьте известный факт за пределами первых 3 000 символов, семантический вопрос, точный код, отсутствие дублей и исключение закрытой статьи. Повторите вопросы при намеренно отключённых векторах; отдельно проверьте явный переход к BM25 без доступной модели. Русскоязычные вопросы и задержка оцениваются на подготовленной живой модели. Программные тесты с синтетическими векторами не являются подтверждением качества или развёртывания на этом хосте. [CROW-05c](../architecture/lbs-factory/12_CROW_IMPLEMENTATION_PLAN.md#crow-05c--гибридный-поиск-в-адаптере-lbs).

**Закреплённая версия.** `requirements-crow.txt` и проверка версии в `crow_provider.py` согласованно требуют CROW 1.0.5. Старый пакет 1.0.1 новый адаптер отклоняет; пакет и код устанавливаются вместе штатной сборкой. Результаты программных проверок приведены в [записи обновления](../architecture/lbs-factory/12_CROW_IMPLEMENTATION_PLAN.md#обновление-crow-105). Прогоны 1.0.1 и предварительный эксперимент 1.0.5 с заменой проверки версии в памяти остаются историческими. Приёмка установленной сборки на хосте и оценка живой модели учитываются отдельно; обновление не подключает нативный импорт, raw, архив или реструктуризацию.

**Проверка от лица автора.** Вызовите `knowledge.search` без аргументов, затем с `bundle_id=manuals`. `knowledge.source` выдаёт допустимый фрагмент зарегистрированного объекта и `source_ref` с полями `source_code`, `source_object_id`, `text_hash`. Внесите эту ссылку в `source_refs` создаваемой Note. `knowledge.edit` принимает `bundle_id`, полный SHA из последнего чтения в `expected_revision` и объект `files` с полным Markdown по относительным путям. После записи найдите слово из тела через `knowledge.search` или `memory.search` с `corpus=knowledge` и `bundle_id=manuals`, прочитайте статью через `knowledge.get`. Для `knowledge.compare` передайте `left_id` и либо `right_id`, либо `proposed_text` и проверенный `source_ref`.

**Границы первого контура.** Пустой `note_read_tokens` допускает однородный раздел. Ограничения отдельных ID сужают права чтения; для смешанного по ACL раздела шлюз закрывает запись. Источник должен разрешать текст самому пользователю, всей аудитории раздела и маршруту передачи данных. У `workorders` и `waiting_list` доступ проверяется динамическим адаптером: в пилоте проще использовать именованные `user:<id>`, для каждого проверяются действующие права. Широкий групповой раздел требует совместимого источника с подтверждённой областью доступа. Недоступное основание, несогласованный хеш, закрытый статус, неизвестная политика или локальный профиль `confidential` исключают материал из выдачи чат-агенту. Шлюз использует актуальное безопасное текстовое представление. Нативные `sources`/raw, архив, история, изменение статуса и ingest файла CROW в этом контуре не доступны. При отдельном использовании upstream защищённые `raw/.archive/.llmw2` требуют собственного режима хранения и восстановления.

## Запуск сверки при старте и по расписанию

После успешного `knowledge.edit` шлюз запускает сверку своего раздела; для `memory.remember` действует синхронная индексация исторических страниц. Для внешнего коммита сначала получите его по принятому процессу Git на хосте, затем запустите `python manage.py memory_reconcile --wiki-bundle manuals`. Сверка всегда берёт текущий локальный HEAD. Сама команда не выполняет pull и push.

В поставке нет установленного таймера или автоматического запуска `memory_reconcile` из production entrypoint. Оператор включает запуск после `migrate` при старте и повтор по расписанию под той же учётной записью и с тем же окружением, что у web. Для Docker это может быть cron хоста; пример для одного раздела, интервал 5 минут можно изменить:

```cron
*/5 * * * * cd /srv/lbs && LOCAL_BUSINESS_ENV_FILE=/srv/lbs/deployments/HOST/.env docker compose -f docker-compose.prod.yml exec -T web python manage.py memory_reconcile --wiki-bundle manuals
```

Укажите фактические пути и проверьте первый запуск и журнал ошибок. Вариант без `--wiki-bundle` обрабатывает исторические страницы и все зарегистрированные разделы. Только для исторического корпуса при этом регенерируются Git-артефакты навигации и журнала. Проектор OKF пишет производные данные в Django, сохраняя Git канона без изменений.

**Защита авторских статей.** Для обслуживания OKF явно указывайте `--wiki-bundle`. Этот режим не вызывает CROW или модель, не пишет статьи и не требует `raw`; `--force` относится к производной проекции. Счётчик `deleted` означает снятие карточки статьи, отсутствующей в полной описи Note выбранной Git-ревизии. Не заменяйте сверку вызовами CROW `rebuild`, `clear` или `purge`: они изменяют само хранилище и могут потерять авторские дополнения. Сохранённые статьи восстанавливайте из Git и резервной копии; нативные raw/архивы резервируйте отдельно. Проверку пересинтеза выполняйте только в отдельной копии с просмотром diff. [Границы и меры защиты](../architecture/lbs-factory/11_CROW_OKF_INTEGRATION.md#461-защита-авторских-статей-при-обслуживании).

## Необязательный аудит смысловых противоречий

После сверки разрешённого раздела можно отдельно запустить:

```bash
python manage.py memory_wiki_audit --wiki-bundle manuals --actor-id 42 --max-pairs 30
```

Подставьте фактический раздел и ID активной служебной учётной записи с правами чтения и допустимой передачей текста модели; команда не повышает полномочия. Нужен настроенный локальный классификатор CROW (custom loopback), как для `knowledge.compare`. Без него проверка не завершится, но чтение/запись и сверка продолжают работать. В расписании допустим отдельный таймер; отчёт содержит ID, ревизии и вероятности, храните его с правами соответствующей области. Для инкрементального запуска передайте `--since <предыдущий SHA>`; если `next_offset` не null, продолжите с `--offset` и возвращённым `--revision`, сохранив прежние параметры. При изменении HEAD или доступа начните проход заново. Курсор полного прохода хранит вызывающая автоматизация, автоматически он не продвигается. Модельные замечания передаются автору на проверку по источникам, никаких изменений канона или raw команда не делает.

## Откат этапа 1 (file canon authoritative)

Флаг `LOCAL_BUSINESS_MEMORY_FILE_CANON_AUTHORITATIVE` (по умолчанию `False`) переключает, какая сторона считается авторитетной на пути чтения:

- `False` (двойная работа) — проекция (`MemoryKnowledgeItem`) авторитетна, файл сверяется хэшем через `memory_verify_knowledge_files`;
- `True` — файл-канон авторитетен, проекция — пересобираемая производная.

Порядок включения (после чистой миграции):

1. Выполнить `python manage.py memory_verify_knowledge_files --strict` и убедиться, что расхождений нет.
2. Выполнить `python manage.py memory_reconcile` (без `--dry-run`), чтобы проекция была синхронизирована с последним состоянием канона.
3. Включить `LOCAL_BUSINESS_MEMORY_FILE_CANON_AUTHORITATIVE=true` в конфигурации окружения и перезапустить сервис.

Порядок отката (если после включения обнаружена проблема):

1. Выключить `LOCAL_BUSINESS_MEMORY_FILE_CANON_AUTHORITATIVE` обратно на `false` (вернуться к чтению из проекции) и перезапустить сервис — это единственный необходимый шаг для немедленного отката, поскольку код продолжает поддерживать оба режима чтения.
2. Если во время работы с `authoritative=true` были прямые правки канона, которые не попали в проекцию, выполнить `python manage.py memory_reconcile` перед откатом, чтобы не потерять эти изменения при возврате к чтению из БД.
3. Разобрать причину отката (обычно — расхождение, не пойманное `memory_verify_knowledge_files`) до повторного включения флага.

Флаг не меняет формат данных и не требует миграции схемы — откат не деструктивен.

## Windows/UNC ingestion

Ingestion-коннектор корпоративных документов проектируется для Windows Server в домене Active Directory. Подробные операторские правила: `docs/guides/MEMORY_INGESTION_OPERATIONS.md`.

Production checklist:

- подготовить отдельную read-only папку корпуса памяти;
- использовать UNC path вида `\\SERVER\Share\Folder`;
- не использовать mapped drives вроде `Z:\` для Windows services;
- запускать worker/Django service под учетной записью, которая реально имеет read-only доступ к UNC path;
- целевой вариант учетной записи - gMSA, допустимый стартовый вариант - обычный domain service account;
- не хранить SMB credentials, host-specific paths или service account secrets в default contracts и Git;
- оставить raw mode `reference_only`, пока отдельным решением не включен `quarantine_copy` или `immutable_raw_vault`;
- проверить, что encrypted/password-protected, partial и unsupported files создают review issues, а не пропадают молча.

Проверка доступа на Windows host под нужной учетной записью:

```powershell
whoami
Test-Path "\\SERVER\Share\Folder"
Get-ChildItem "\\SERVER\Share\Folder" -File | Select-Object -First 5
```

Если процесс работает как Windows service, проверку нужно выполнять в контексте той же service identity.

## Auto Organization Managed FS

До DB cutover режим автоупорядочивания файлового источника настраивается
отдельным legacy runtime-контрактом:

```text
data/contracts/ai/memory_file_organization_profiles.json
```

Каждый FileHub job захватывает один profile snapshot до физической операции;
после включения DB backend эффективным становится PostgreSQL-документ.
Постоянный FileHub e2e использует явно scoped test source snapshot; settings
holder не является источником production-конфигурации.

Production checklist:

- применить миграции `knowledge_meta`, иначе таблицы `MemoryFileObject`, `MemoryFileVirtualPlacement`, `MemoryFileMoveJob` будут отсутствовать;
- задать `managed_root` в runtime contract или приватном deployment repo, не в default contract;
- создать входной каталог `<source>/incoming/new`;
- закрывать прямую запись в старые рабочие папки организационно или правами доступа, когда входной каталог принят пользователями;
- проверить `memory_file_organization_baseline --dry-run` и только потом запускать без `--dry-run`;
- запускать `memory_file_move_worker` только после администраторского решения по предложению структуры;
- хранить move manifests и карантин внутри runtime `managed_root`, а не в репозитории;
- запускать purge только после backup/snapshot checkpoint:

```bash
python manage.py memory_file_move_worker --source-code <code> --purge --backup-checkpoint-ref <snapshot-id>
```

Smoke:

```bash
python manage.py memory_file_auto_organization_e2e
```

Команда создает синтетический corpus в `.local/e2e/`, проверяет baseline, incoming, proposal, managed_fs copy/verify, quarantine и блокировку purge без backup checkpoint.

## External System Connector MVP

External information system connectors use normalized runtime envelopes and a queue backend selected by deployment profile.

Runtime paths:

```text
data/memory/external_api/
data/memory/queues/external_connectors.sqlite3  # только dev/legacy sqlite backend
```

Environment overrides:

```bash
# production PostgreSQL profile
LOCAL_BUSINESS_EXTERNAL_CONNECTOR_QUEUE_BACKEND=database

# dev/legacy SQLite profile
LOCAL_BUSINESS_EXTERNAL_CONNECTOR_QUEUE_BACKEND=sqlite
LOCAL_BUSINESS_EXTERNAL_CONNECTOR_QUEUE_PATH=/path/to/data/memory/queues/external_connectors.sqlite3
```

В `DJANGO_ENV=production` SQLite-очередь запрещена без явного аварийного override
`LOCAL_BUSINESS_ALLOW_SQLITE_AUXILIARY_PRODUCTION=true`.

MVP commands:

```bash
python manage.py memory_external_enqueue --source-code <source> --envelope-file <path> --dry-run
python manage.py memory_external_enqueue --source-code <source> --envelope-file <path>
python manage.py memory_external_queue_status
python manage.py memory_external_queue_status --details --limit 20
python manage.py memory_external_worker --limit 10
python manage.py memory_external_cleanup --source-code <source> --dry-run
```

`short_lived_raw_quarantine` may store raw API responses only when source config explicitly enables it and the raw response passes the DLP/secret gate. If credential material is detected, the raw payload is skipped and an issue is written to the landing zone. Source-system permissions are mapped manually into portal `scope_tokens` during each source implementation.

## Первичная настройка памяти

Проверить команды:

```bash
python manage.py memory_sync_source --help
python manage.py memory_discover_source --help
python manage.py memory_ingest_source --help
python manage.py memory_prepare_bootstrap_package --help
python manage.py memory_reconcile --help
python manage.py knowledge_reflection_worker --help
python manage.py memory_verify_knowledge_files --help
python manage.py memory_file_backed_e2e --help
python manage.py memory_file_content_search_e2e --help
python manage.py memory_file_organization_baseline --help
python manage.py memory_file_incoming_worker --help
python manage.py memory_file_structure_stats --help
python manage.py memory_file_move_worker --help
python manage.py memory_file_auto_organization_e2e --help
python manage.py memory_reindex --help
python manage.py memory_eval --help
python manage.py memory_alignment_acceptance_e2e --help
```

Синхронизировать источники:

```bash
python manage.py memory_sync_source --dry-run
python manage.py memory_sync_source
```

Запустить smoke reindex:

```bash
# production PostgreSQL profile
LOCAL_BUSINESS_MEMORY_FULLTEXT_BACKEND=postgresql

# dev/legacy SQLite profile
LOCAL_BUSINESS_MEMORY_FULLTEXT_BACKEND=sqlite_fts

python manage.py memory_reindex --corpus all --backend fulltext --dry-run
python manage.py memory_reindex --corpus all --backend vector --dry-run
python manage.py memory_reindex --corpus all --backend all
```

В `DJANGO_ENV=production` SQLite FTS запрещен без явного аварийного override
`LOCAL_BUSINESS_ALLOW_SQLITE_AUXILIARY_PRODUCTION=true`.

Запустить synthetic eval:

```bash
python manage.py memory_eval --dry-run
python manage.py memory_eval --output-json
```

Ожидаемый результат `memory_eval --dry-run`:

```text
Memory eval checks: passed=6, failed=0
```

Для ingestion MVP после синхронизации sources выполнить dry-run discovery/ingestion на выбранном источнике:

```bash
python manage.py memory_discover_source --source-code <code> --dry-run
python manage.py memory_ingest_source --source-code <code> --dry-run
```

Для памяти из AI-чата проверить прямую запись "запомни" (ADR-0030 решение 2, синхронный путь — очереди со `status=queued`/`job_id` на пути записи больше нет):

```bash
python manage.py memory_reconcile --dry-run
python manage.py knowledge_reflection_worker --dry-run
python manage.py knowledge_reflection_worker
```

`memory.remember` пишет файл знания и делает git commit синхронно, индексирует инлайн и сразу возвращает `memory_id`, `knowledge_file_path`, `knowledge_file_commit`, `index_status`. Проверить, что после вызова создан файл в `data/knowledge_repo/`, а `memory.search` находит сохраненное знание без дополнительного шага. `knowledge_reflection_worker` — ночная рефлексия (регенерация `index.md`/`log.md`, предложение кандидатов personal -> organization через pending-страницы), не обработчик очереди записи.

После проверки доступа, issue queue и ожидаемого количества файлов можно запускать без `--dry-run`:

```bash
python manage.py memory_discover_source --source-code <code>
python manage.py memory_ingest_source --source-code <code>
```

## Проверка после деплоя

Базовые проверки приложения:

```bash
curl -I http://<host>/health/
curl -I http://<host>/accounts/login/
```

Ожидаемо:

- `/health/` возвращает `200`;
- `/accounts/login/` возвращает `200`;
- `/` редиректит на login или dashboard.

Проверки Django внутри контейнера/виртуального окружения:

```bash
python manage.py check
python manage.py validate_architecture_contracts
python manage.py memory_eval --dry-run
python manage.py memory_verify_knowledge_files --strict
python manage.py memory_file_backed_e2e
```

Проверки memory metadata:

```bash
python manage.py shell -c "from apps.memory.models import MemorySource, MemoryExternalConnectorJob, MemoryAccessAudit; print('sources', MemorySource.objects.count()); print('jobs', MemoryExternalConnectorJob.objects.count()); print('audits', MemoryAccessAudit.objects.count())"
```

Проверки AI tool registry:

```bash
python manage.py shell -c "from apps.ai.tool_definitions import get_tool_registry; print('memory.search' in get_tool_registry())"
```

Ожидаемо:

```text
True
```

## Проверка через UI

1. Войти staff/admin пользователем.
2. Открыть Django Admin.
3. Проверить наличие разделов `Memory sources`, `Memory search documents`, `Memory knowledge items`, `Memory index jobs`, `Memory access audits`.
4. Убедиться, что `MemorySearchDocument` показывает corpus, source, status и sensitivity, но не хранит и не раскрывает raw text.
5. Открыть AI-чат и выполнить запрос, который должен использовать память.
6. Проверить `MemoryAccessAudit`: после вызова `memory.search` появляется запись с `query_hash`, returned ids или denied reason.

Если поисковые документы еще не проиндексированы, AI-запрос может вернуть пустой результат. Это не ошибка деплоя, если audit запись создана и ошибок в логах нет.

## Troubleshooting

### `no such table: memory_memorysource`

Миграции не применены к runtime DB.

```bash
python manage.py migrate --noinput
```

### `validate_architecture_contracts` падает на `memory.search`

Для `git_static` документов runtime copy не используется: проверить текущий
Git-дефолт и revision snapshot через `validate_architecture_contracts`. Для
memory-документа на legacy backend проверить соответствующую копию в
`data/contracts/ai/` после backup.

### `memory.search` возвращает пусто

Проверить:

- есть ли `MemorySearchDocument` со статусом `ready`;
- есть ли файл знания и корректный `knowledge_file_path` для `knowledge`-результатов;
- имеет ли источник `trust_status=trusted` и `trusted_for_context=true`;
- совпадает ли scope пользователя с `scope_tokens`;
- не запрошен ли слишком строгий `sensitivity`;
- есть ли запись в `MemoryAccessAudit`.

### `memory_eval --output-json` пишет не туда

Команда принимает только имя файла и принудительно пишет под `data/memory/eval/`. Пути вне этой директории должны отклоняться.

### В admin видны sensitive paths

Проверить `MemorySearchDocumentAdmin.search_fields` и list displays. `raw_path`, `safe_path`, `text_path` не должны быть searchable/displayed casually.

### UNC path недоступен из service

Проверить:

- используется ли UNC path, а не mapped drive;
- имеет ли service account read-only доступ к share и NTFS folder;
- запущен ли Django/worker именно под этой учетной записью;
- не лежат ли host-specific параметры в Git вместо приватного deployment repo.

### Документы индексируются частично

Это допустимое MVP-поведение для больших или сложных файлов. Нужно проверить, что:

- создан issue `partial_indexed`;
- citations показывают partial status/provenance;
- документ не представлен пользователю как полностью покрытый.
