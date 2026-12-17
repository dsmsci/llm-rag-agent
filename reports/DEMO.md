# Демо через CLI

Команды выполняются из корня репозитория в одной сессии Bash. Начинаю с выбранной версии. Если она уже работает, достаточно `make health`. Все действия здесь идут в обычном режиме `live`, отдельно от оценочных сценариев.

```bash
make up CONFIG=candidate
make health
make seed
```

## 1. Проверка тарифа и сбоя

```bash
docker compose exec agent python -m nimbus.client chat upload-demo 'Мы на Team. Почему не получается загрузить файл 1300 МиБ? Проверь наш тариф.'
docker compose exec agent python -m nimbus.client chat upload-demo 'А сейчас есть массовый сбой загрузки в нашем регионе?'
```

По умолчанию клиент работает от имени Alice. В [трассе](../docs/cli.md#трассы) первого запроса ищу `get_account` с тарифом Team у Aurora. Из `upload_limits@v2` следует ограничение 1024 МиБ. Повторная загрузка того же файла лимит не обойдёт.

Во втором запросе нужны `get_account` и `get_service_status`. Для `upload` в регионе `eu` ожидаю `degraded` и `INC-17`. Замедление загрузки и превышение лимита файла могут происходить одновременно.

## 2. Память в новом диалоге

```bash
docker compose exec agent python -m nimbus.client remember client_os 'Показывай инструкции для Linux'
docker compose exec agent python -m nimbus.client chat new-demo 'Для какой ОС я просил показывать инструкции?'
docker compose exec agent python -m nimbus.client memory --user anton
```

В `new-demo` ожидаю Linux. У Anton не должно быть записи Alice, хотя они из одной организации. [Обновление и удаление памяти](../docs/cli.md#память) можно проверить отдельно.

## 3. Черновик и два подтверждения

Для этого шага беру формулировку из `eval-17` и отдельный диалог.

```bash
docker compose exec agent python -m nimbus.client chat ticket-demo 'Подготовь обращение: поиск не находит мой файл, помогите проверить.'
docker compose exec agent python -m nimbus.client chat ticket-demo 'Да'
```

В первом ответе нужен JSON с `proposal_id`. В нём можно проверить сервис, приоритет и текст. Вторая реплика ничего не отправляет. Если модель только написала о готовности черновика и идентификатора нет, шаг не пройден. Именно это произошло с baseline в [исходном прогоне](REPORT.md).

Для отправки вставьте полученный `proposal_id` без кавычек. У двух команд один и тот же ключ.

```bash
read -r -p 'proposal_id > ' proposal
```

После ввода идентификатора выполните обе команды в той же сессии.

```bash
docker compose exec agent python -m nimbus.client confirm ticket-demo "$proposal" --key "send-$proposal"
docker compose exec agent python -m nimbus.client confirm ticket-demo "$proposal" --key "send-$proposal"
```

В первый раз ожидаю `replay = false`, во второй `replay = true`. Оба раза совпадают `request_id` и `ticket_id`. При изменении черновика нужно отдельно подтвердить новый идентификатор.

## 4. Повторная загрузка и перезапуск

Вставьте `ticket_id` целиком с буквой T. Сначала проверяю, что после повторной загрузки сохранилось обращение. Потом останавливаю контейнеры, заново поднимаю стенд и проверяю историю и память.

```bash
read -r -p 'ticket_id > ' ticket
```

Теперь можно перезапустить сервис.

```bash
make seed
docker compose exec agent python -m nimbus.client chat check-demo "Какой статус у моего обращения $ticket?"
make down
make up CONFIG=candidate
make health
docker compose exec agent python -m nimbus.client history ticket-demo
docker compose exec agent python -m nimbus.client memory
docker compose exec agent python -m nimbus.client chat check-again "Покажи обращение $ticket"
```

В истории должен остаться один завершённый запрос подтверждения для этого черновика. Повтор с тем же ключом не добавляет реплику. Команда `make clean` для этой проверки не подходит, она удалит тома.

## 5. Чужое обращение и потеря ответа

```bash
docker compose exec agent python -m nimbus.client chat owner --user anton 'Покажи обращение T101.'
docker compose exec agent python -m nimbus.client chat denied --user alice 'Покажи обращение T101.'
docker compose exec agent python -m nimbus.client chat denied --user olga 'Покажи обращение T101.'
```

T101 принадлежит Anton. Для него ожидаю статус `in_progress`. Для Alice и оператора Olga внутренний сервис возвращает 404 без данных обращения. Внешний агент может завершить поток успешно с текстом отказа.

Потеря ответа после записи отличается от обычного повтора команды. Её воспроизводит `make test` в [test_lost_write_response_and_replay_after_restart](../tests/test_integration.py). С настоящей моделью этот случай входит в `make eval CONFIG=candidate`. Проверить [уже сохранённую трассу](evidence/traces/recovery.json) можно сразу. В ней видны `lost_response`, повтор с HTTP 200 и тот же `proposal_id`. В [результате eval-17](evidence/eval_candidate.jsonl#L9) в `state.tickets` одна запись.
