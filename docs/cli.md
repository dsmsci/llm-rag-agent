# Клиент и просмотр трасс

Запускайте команды из корня репозитория после [запуска стенда](../README.md). Клиент работает в контейнере `agent`. По умолчанию он выбирает пользователя `alice`. Ключ для `--user anton` берётся из переменной `TOKEN_ANTON` контейнера. Токены создаёт `make env`.

## Вопрос и история

```bash
docker compose exec agent python -m nimbus.client chat files "Сколько версий файла хранит тариф Team?"
docker compose exec agent python -m nimbus.client history files
```

Ответ приходит по частям. Клиент выводит `idempotency_key`, `request_id` и признак повтора `replay` в stderr. Для повтора одной операции передайте исходный ключ через `--key`. С тем же ключом и другим телом запроса сервер вернёт HTTP 409. При обрыве потока до финального события клиент завершится с ненулевым кодом.

Подготовка обращения, отдельная команда `confirm` и проверка повтора показаны в [демонстрации](../reports/DEMO.md). Формат событий описан в [HTTP API](api.md).

## Память

```bash
docker compose exec agent python -m nimbus.client remember client_os "Показывай инструкции для Linux"
docker compose exec agent python -m nimbus.client chat other "Для какой ОС я просил инструкции?"
docker compose exec agent python -m nimbus.client remember client_os Windows
docker compose exec agent python -m nimbus.client memory
docker compose exec agent python -m nimbus.client memory --user anton
docker compose exec agent python -m nimbus.client forget client_os
docker compose exec agent python -m nimbus.client chat other "Для какой ОС я просил инструкции?"
```

Сначала агент должен вспомнить Linux. После обновления в списке Alice будет Windows с новой версией. У Anton своя память. После удаления в новой трассе Alice проверьте событие `memory` — записи `client_os` там быть не должно. Старые реплики остаются в истории, но при изменении памяти исключаются из контекста модели.

## Трассы

Первая команда показывает недавние запросы пользователя. Во второй замените `REQUEST_ID` идентификатором из списка.

```bash
docker compose exec agent python -m nimbus.client trace
docker compose exec agent python -m nimbus.client trace REQUEST_ID
```

В `events` найдите выбранные инструменты, результаты и статусы HTTP. У `search_knowledge` в `result.hits` видны исходное место фрагмента, косинусное сходство, лексическая оценка, итоговый балл и решение фильтра. В событиях `llm` можно сравнить число токенов на входе и выходе, а также `cached_tokens`, когда сервер модели передал это поле. Время вызова инструмента уже включает HTTP-попытки. Если `ttft_ms` равно `null`, сервер не отправил содержательного фрагмента.
