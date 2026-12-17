# NimbusDesk, ДЗ 3

Агент техподдержки для учебного файлового сервиса. На вопрос «Пройдёт ли один файл 1025 МиБ на Team?» ему хватает справки. Если спросить «А у нас какой тариф?», ему уже нужно сходить в API организации. Ещё агент помнит предпочтения между диалогами и умеет подготовить обращение. Отправка требует отдельного подтверждения.

[Отчёт](reports/REPORT.md) · [Результаты](reports/evidence/summary.json) · [Демо](reports/DEMO.md) · [Установка с нуля](docs/deployment.md) · [CLI](docs/cli.md) · [HTTP API](docs/api.md) · [Задание](ASSIGNMENT.md)

Для демонстрации я выбрал **candidate**. По автоматической оценке он прошёл 10/12 сценариев, baseline прошёл 8/12. В [отчёте](reports/REPORT.md) разобрал, где ошибался агент, а где судья.

## Как проверить

Нужны Git, Make, Python 3.10+ и Docker с Compose v2. На хосте Python используется для создания `.env`. В контейнерах стоят Python 3.12 и зависимости из [uv.lock](uv.lock).

```bash
git clone https://github.com/dsmsci/llm-rag-agent.git
cd llm-rag-agent
make env
make release-check
```

Эта проверка работает **без GPU**. Она запускает [валидатор данных](tools/validate_data.py), Ruff и pytest с имитаторами моделей и отдельной БД. Затем по сохранённым диалогам, оценкам судьи и замерам пересчитывает сводку и сверяет обе трассы. Ожидаю `76 passed` и `Проверены результаты в reports/evidence/`. Команда `make test` выполняет ту же проверку.

### Запуск с настоящей моделью

Я запускал всё на одной RTX 3090 с 24 ГБ памяти. Нужен Linux x86-64 с доступом к NVIDIA GPU из Docker. Веса скачиваются при первом старте, ключи внешнего API не нужны. Для пустого сервера есть [пошаговая установка](docs/deployment.md).

```bash
make up CONFIG=candidate
make health
make seed
docker compose exec agent python -m nimbus.client chat demo 'Проверь фактический тариф. Можно ли загрузить файл 1300 МиБ?'
docker compose exec agent python -m nimbus.client chat demo 'Сейчас есть сбой загрузки?'
```

В `make health` проверяю `config=candidate` и шесть полей со значением `true` (`ok`, `postgres`, `vector`, `domain`, `embedder`, `llm`). Агент сам загружает данные при старте. Я вызываю `make seed` ещё раз для проверки повторной загрузки.

Клиент по умолчанию работает от Alice. У неё Team, лимит 1024 МиБ на файл. Для загрузки в регионе `eu` в учебных данных есть инцидент `INC-17`. В [демо](reports/DEMO.md) можно проверить память, создание обращения, повтор и сохранение истории после перезапуска.

### Как повторить эксперимент

Для полного прогона из корня клона после `make env` использую команды ниже. Если `make release-check` уже прошёл на том же коммите, второй запуск тестов можно пропустить.

```bash
make up CONFIG=baseline
make health
make seed
make test
make eval CONFIG=baseline
make eval CONFIG=candidate
make load CONFIG=baseline CONCURRENCY=1
make load CONFIG=baseline CONCURRENCY=4
```

Между двумя `eval` переключать основной сервис не нужно. Каждый сценарий получает отдельный процесс агента и своё состояние. Нагрузка измеряется только на baseline.

| Где смотреть | Что там лежит |
|---|---|
| [reports/evidence/](reports/evidence/) | Мой прогон на коммите `126e214`. Проверки читают эти файлы. |
| `results/` | Локальные диалоги, оценки, нагрузочные замеры и журнал тестов. Каталог исключён из Git. |
| `results/evidence/` | Сводка и комплект файлов нового прогона после последнего `make load`. Путь выбирается автоматически, потому что в клоне уже есть опубликованный `reports/evidence/summary.json`. |

Для сравнения откройте [исходную сводку](reports/evidence/summary.json) и `results/evidence/summary.json`. В новом прогоне изменятся идентификаторы и время, могут отличаться ответы и оценки. [Как устроена проверка](reports/PROTOCOL.md).

После работы `make down` остановит контейнеры с сохранением данных. **`make clean` удаляет тома**, включая БД и кеши моделей.

## Как устроен агент

```mermaid
flowchart TD
    Client["CLI"] -->|POST /chat| API["FastAPI"]
    API -->|Вопрос| RAG["История, память и поиск"]
    RAG --> Plan{"Следующий шаг Qwen3"}
    Plan -->|Уточнить поиск| Search["search_knowledge"]
    Search --> Plan
    Plan -->|Проверить данные| Domain["API NimbusDesk"]
    Domain -->|Результат| Plan
    Plan -->|Ответить| Answer["Ответ с источниками"]
    Plan -->|Подготовить обращение| Draft["Черновик с proposal_id"]
    API -->|Подтверждение| Confirm["Проверка черновика и владельца"]
    Confirm --> Write["POST /tickets"]
    Answer --> SSE["Поток SSE"]
    Draft --> SSE
    Write --> SSE
    SSE --> Client
```

**Поиск.** [Индексатор](nimbus/agent/retrieval.py) выбирает последнюю действующую версию каждого документа и оставляет общедоступные материалы. Фрагменты до 450 символов с перекрытием до 48 символов хранятся вместе с версией и позициями в исходном тексте. BGE-M3 кодирует заголовок и текст на CPU. Новый индекс заменяет старый в одной транзакции. Если корпус и настройки индекса те же, пересчёт пропускается.

**Ранжирование.** [pgvector](nimbus/storage/search.sql) находит до 12 ближайших фрагментов. Baseline сохраняет порядок по косинусной близости, candidate дополнительно учитывает совпавшие слова с весами IDF. Из пяти лучших результатов в первый запрос к модели попадают до трёх подходящих фрагментов. Импортированные заметки видны в трассе с пометкой `quarantine`. Их текст исключается из контекста.

**Действия.** [Агент](nimbus/agent/engine.py) передаёт Qwen3 вопрос, историю, память, документы и результаты уже выполненных шагов. Модель возвращает команду по JSON Schema. Сервер проверяет [аргументы и результат](nimbus/api/contracts.py). Перед проверкой статуса агент получает аккаунт, чтобы сверить регион. В ответе остаются только ссылки из переданного контекста. Насколько хорошо ссылка подтверждает ответ, проверяю отдельно.

**Обращения.** Модель выбирает сервис и приоритет. Текст черновика берётся из сообщения пользователя, поэтому проблему лучше описать прямо в просьбе. Запись возможна только через `confirm` с конкретным `proposal_id`. Повтор одного подтверждения возвращает сохранённый результат. От дубля при потере ответа защищает уникальность пары `(space, proposal_id)` в БД.

**Память.** Факты хранятся в `memory_facts`, векторы в `memory_index`. Поиск проверяет владельца, версию и признак удаления. При смене фактов или индекса старые реплики остаются в истории, но исключаются из следующего запроса к модели.

## Структура репозитория и проверка по заданию

| Раздел | Где смотреть | Чем проверял |
|---|---|---|
| 1. Запуск | [Compose](compose.yaml), [Makefile](Makefile), [инициализация](nimbus/seed.py) | [Повторная загрузка и перезапуск](reports/DEMO.md) |
| 2. RAG | [Кодировщик](nimbus/encoder.py), [поиск](nimbus/agent/retrieval.py) | [Обновление индекса](tests/test_rag.py), `eval-01`, `eval-23` |
| 3. Инструменты | [Планирование](nimbus/agent/model.py), [вызовы](nimbus/agent/actions.py), [API данных](nimbus/api/domain.py) | [Проверки прав](tests/test_domain.py), `eval-07/08/16/19` |
| 4. Память | [История](nimbus/storage/state.py), [таблицы](nimbus/storage/schema.sql) | [Интеграционные тесты](tests/test_integration.py), `eval-11/13` |
| 5. Сбои | [SSE](nimbus/api/agent.py), [запись](nimbus/storage/domain.py) | [Обрывы и повторы](tests/test_stream.py), [лимиты](tests/test_budget.py), `eval-17` |
| 6. Трассы | [События](nimbus/agent/trace.py), [замеры](nimbus/bench/load.py) | [Ответ с источником](reports/evidence/traces/rules.json), [повтор записи](reports/evidence/traces/recovery.json) |
| 7. Эксперимент | [Сценарии](nimbus/evaluate.py), [запуск](nimbus/bench/harness.py), [судья](nimbus/bench/judge.py) | [Протокол](reports/PROTOCOL.md), [данные](reports/evidence/) |
| 8. Выбор версии | [Проверки](nimbus/bench/checks.py), [сводка](nimbus/bench/report.py) | [Тесты оценки](tests/test_evaluate.py), [решение](reports/REPORT.md) |

[Hydra](nimbus/config.py) собирает настройки из [conf/](conf/config.yaml). Инструкции модели лежат в [prompts/](prompts/). В [data/](data/) оставил выданные корпус, состояние и сценарии. [Условие и шаблон отчёта](https://github.com/aesedeu/mlops-course/tree/2026/hw/03_realtime_chat_rag) взял из ветки курса 2026, [данные и валидатор](https://github.com/KissOfTheVoid/mlops-hw-3-base) из стартового репозитория.
