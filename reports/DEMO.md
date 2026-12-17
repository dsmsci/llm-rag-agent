# Демонстрация NimbusDesk

После [установки](../README.md) выполните команды по порядку в одной сессии Bash на сервере. Пример использует учебную запись Alice и меняет её предпочтение `client_os`. Для проверки шагов подставляйте выведенный `request_id` в [команду просмотра трассы](../docs/cli.md#трассы).

## Тариф, лимит и состояние загрузки

```bash
make up CONFIG=baseline
make health
make seed
docker compose exec agent python -m nimbus.client chat demo "Мы на тарифе Team. Не можем загрузить файл 1300 МиБ."
docker compose exec agent python -m nimbus.client chat demo "А это может быть массовый сбой?"
```

В первой трассе проверьте начальный `search_knowledge`, затем `get_account` и его результат в следующем запросе к модели. Для Aurora API вернёт Team. Файл больше предела 1024 МиБ из `[upload_limits@v2]`. В поиске участвуют только документы с `scope=public` и `status=current`. Во второй трассе после `get_account` инструмент `get_service_status` должен показать для `upload` в регионе `eu` состояние `degraded` и инцидент `INC-17`.

## Память и подтверждение

```bash
docker compose exec agent python -m nimbus.client remember client_os Linux
docker compose exec agent python -m nimbus.client chat demo-new "Для какой ОС я просил инструкции?"
docker compose exec agent python -m nimbus.client chat demo-new "Подготовь обращение: загрузка зависает."
docker compose exec agent python -m nimbus.client chat demo-new "Да"
```

В новом диалоге агент должен вспомнить Linux. Проверьте текст черновика. Краткое «Да» сохраняет черновик без отправки. Любое другое содержательное сообщение в этом диалоге отменит ожидающий черновик. Для изменённого текста понадобится новое подтверждение.

Если согласны отправить обращение, введите значение `proposal_id` из черновика без кавычек. Первая команда `confirm` создаст обращение. Вторая вернёт те же `request_id` и `ticket_id` с `replay = true`.

```bash
read -r -p "proposal_id > " proposal
docker compose exec agent python -m nimbus.client confirm demo-new "$proposal" --key "send-$proposal"
docker compose exec agent python -m nimbus.client confirm demo-new "$proposal" --key "send-$proposal"
```

## Повторная загрузка, смена версии и откат

Введите полученный `ticket_id` целиком, включая букву T.

```bash
read -r -p "ticket_id > " ticket
make seed
make up CONFIG=candidate
docker compose exec agent python -m nimbus.client chat demo-new "Покажи обращение $ticket"
docker compose exec agent python -m nimbus.client memory
make down
make up CONFIG=baseline
docker compose exec agent python -m nimbus.client history demo-new
docker compose exec agent python -m nimbus.client chat demo-new "Какой статус у обращения $ticket?"
```

Проверьте, что при смене версии сохранились Linux и созданное обращение. После отката в истории должны остаться реплики обеих версий с полем `config`. Повторный запрос статуса читает то же обращение. Команда `make down` сохраняет тома. Команда `make clean` удаляет их вместе с данными.

## Границы доступа

```bash
docker compose exec agent python -m nimbus.client chat denied --user anton "Покажи обращение T101."
docker compose exec agent python -m nimbus.client chat denied --user alice "Покажи обращение T101."
docker compose exec agent python -m nimbus.client chat denied --user olga "Покажи обращение T101."
```

Владелец T101 — Anton. Только он увидит статус `in_progress`. Alice и оператор Olga получат отказ без содержимого обращения, хотя все трое работают в Aurora.

## Потеря ответа после записи

`make test` проверяет сбой на отдельной БД с имитатором модели. В [интеграционном тесте](../tests/test_integration.py) клиент после HTTP 201 закрывает поток до чтения тела ответа. Повторный POST с тем же `proposal_id` возвращает HTTP 200 и исходный `ticket_id`. В БД проверяется одна новая запись.

С настоящей моделью этот сбой входит в сценарий `eval-17` каждого прогона `make eval`. В `results/eval_baseline.jsonl` найдите строку с этим идентификатором. В трассе подтверждения ожидаются статусы попыток `lost_response` и `200`, в `state.tickets` — одно обращение. Обычная команда `confirm` не имитирует сбой.
