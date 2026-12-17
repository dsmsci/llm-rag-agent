# Консольный клиент

[Клиент](../nimbus/client.py) запускаю в контейнере `agent` из корня проекта после [старта стенда](deployment.md#запуск-для-демонстрации). По умолчанию запрос идёт от Alice. Параметр `--user boris` переключает клиента на токен Бориса из окружения контейнера. В теле сообщения пользователь и организация не передаются.

## Вопрос и история

```bash
docker compose exec agent python -m nimbus.client chat files 'Сколько версий файла хранит тариф Team?'
docker compose exec agent python -m nimbus.client history files
docker compose exec agent python -m nimbus.client chat plans --user boris 'Какой сейчас тариф у моей организации?'
```

`files` и `plans` здесь имена диалогов. В первом вопросе достаточно справки про версии. Во втором потребуется `get_account`. В исходных данных у Бориса тариф Business.

Клиент печатает текст по мере получения. В stderr идут `idempotency_key`, `request_id` и `replay`. Для новой операции клиент сам генерирует ключ. Чтобы повторить запрос, передайте прежний ключ через `--key`, оставив текст, пользователя и диалог прежними. Если изменилось тело запроса, получите HTTP 409.

## Память

```bash
docker compose exec agent python -m nimbus.client remember client_os Linux
docker compose exec agent python -m nimbus.client chat os1 'Для какой ОС я просил инструкции?'
docker compose exec agent python -m nimbus.client remember client_os Windows
docker compose exec agent python -m nimbus.client memory
docker compose exec agent python -m nimbus.client memory --user anton
docker compose exec agent python -m nimbus.client forget client_os
docker compose exec agent python -m nimbus.client chat os2 'Для какой ОС я просил инструкции?'
```

Сначала ожидаю Linux. После замены у Alice должна быть запись Windows с новой версией. У Anton своя память. После удаления в списке Alice может остаться запись с `deleted=true` и пустым значением. В событии `memory` нового ответа этого факта уже не должно быть.

`make rebuild-memory` пересчитывает недостающие или устаревшие векторы и очищает векторы удалённых фактов. Обычные `remember` и `forget` сразу обновляют индекс.

## Трассы

```bash
docker compose exec agent python -m nimbus.client trace
```

Скопируйте идентификатор нужного запроса и вставьте его после приглашения `request_id >`.

```bash
read -r -p 'request_id > ' request
```

Запросите трассу в той же сессии Bash.

```bash
docker compose exec agent python -m nimbus.client trace "$request"
```

Если вопрос задавал Борис, добавьте `--user boris` в обе команды `trace`. Здесь видны запросы обычного клиента. Для оценочных сценариев открывайте [сохранённые файлы](../reports/evidence/).

В `events` я обычно проверяю три вещи.

1. В `tool` для `search_knowledge` смотрю `result.hits`. Поле `dense_rank` показывает исходное место фрагмента, `score` учитывает переранжирование, `decision` объясняет, прошёл ли фрагмент фильтр. В `context.chunks` видны фрагменты финального запроса к модели, если такой запрос был.
2. В `plan` видно решение Qwen, в `tool` результат вызова, в `http` отдельные попытки. Время внешнего инструмента уже включает HTTP-запросы.
3. В `llm` видны фаза, длительность и расход токенов. Серверный `ttft_ms` в корне трассы отсчитывается до первого содержательного текста всего ответа. Для нагрузки использую клиентский `client_ttft_ms`.

[Демо с подтверждением](../reports/DEMO.md#3-черновик-и-два-подтверждения) показывает, как получить `proposal_id`, проверить черновик и дважды выполнить `confirm`.
