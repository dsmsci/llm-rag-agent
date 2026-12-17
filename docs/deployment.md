# Запуск и повтор эксперимента

Для проверки уже опубликованных результатов хватит Git, Make, Python 3.10+ и Docker с Compose v2. Для ответов настоящей модели нужен ещё доступ к NVIDIA GPU из Docker. Если всё установлено, можно перейти сразу к [клонированию](#клонирование).

На моём стенде была RTX 3090 с 24 ГБ памяти. Qwen3-4B-Instruct-2507 работает через vLLM на GPU, BGE-M3 через ONNX Runtime на CPU той же машины. Внешний ключ для моделей не нужен. При первом запуске скачиваются образы, пакеты и веса с Docker Hub, ghcr.io, PyPI и Hugging Face.

## Чистый сервер с Ubuntu 24.04

Ниже вариант для Linux x86-64 с systemd и установленным драйвером NVIDIA. Для такого стенда я бы закладывал 8 vCPU, 32 ГБ RAM и 80 ГБ свободного места. У провайдера должна быть возможность запустить свой Docker Engine. Внутри арендованного контейнера это часто ограничено.

Команды установки выполняются в Bash от root. Если есть только sudo, сначала `sudo -i`. На уже настроенной машине не нужно переустанавливать Docker и перезапускать чужие контейнеры.

```bash
cat /etc/os-release
cat /proc/1/comm
uname -m
nvidia-smi
df -h /
```

Для [образа vLLM](../compose.yaml) рекомендую драйвер с поддержкой CUDA 12.8 или новее. Библиотеки CUDA и Python-пакеты для модели уже есть в контейнере.

### Git, Python и uv

На хосте Python выполняет `make env`. [uv](https://docs.astral.sh/uv/getting-started/installation/) пригодится для проверки lock-файла. При сборке [Dockerfile](../Dockerfile) устанавливает зависимости через `uv sync --locked` внутри образа.

```bash
set -o pipefail
apt-get update
apt-get install -y ca-certificates curl gnupg git make python3
curl -fsSL https://astral.sh/uv/0.13.15/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
git --version
python3 --version
uv --version
```

### Docker Engine и Compose

На пустой Ubuntu можно поставить Docker из [официального репозитория](https://docs.docker.com/engine/install/ubuntu/). Нужен Compose с поддержкой `up --wait` и `--wait-timeout`.

```bash
install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
. /etc/os-release
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $VERSION_CODENAME stable" > /etc/apt/sources.list.d/docker.list
apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
systemctl enable --now docker
docker compose version
```

### Доступ к GPU

Для GPU нужен [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html). Последняя команда должна показать видеокарту внутри контейнера. Если проверяете только тесты и опубликованную сводку, этот раздел можно пропустить.

```bash
set -o pipefail
curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | gpg --dearmor --yes -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#' > /etc/apt/sources.list.d/nvidia-container-toolkit.list
apt-get update
apt-get install -y nvidia-container-toolkit
nvidia-ctk runtime configure --runtime=docker
systemctl restart docker
docker run --rm --gpus all ubuntu:24.04 nvidia-smi
```

## Клонирование

```bash
git clone https://github.com/dsmsci/llm-rag-agent.git
cd llm-rag-agent
git rev-parse --short HEAD
make env
```

Если установлен uv и есть Python 3.12, дополнительно можно выполнить `uv lock --check`. Системное окружение хоста для запуска клиента не используется.

`make env` создаёт `.env` со случайными секретами, сохраняет их при повторном вызове и создаёт каталог `results/`. Если база уже запускалась, сохраните её `.env`. В существующем томе останется прежний пароль PostgreSQL.

## Проверка без GPU

```bash
make release-check
```

[Makefile](../Makefile) поднимает временный PostgreSQL в отдельном проекте `nimbusdesk-contract`. Тесты работают с настоящей БД и имитаторами моделей. Затем одноразовый контейнер `agent` без зависимых сервисов сверяет [опубликованные данные](../reports/evidence/). Загрузки весов здесь нет. Нужен доступ к образам и пакетам при первой сборке.

В конце ожидаю `76 passed` и `Проверены результаты в reports/evidence/`. Текущий журнал пишется в `results/tests.txt`. [Журнал исходного запуска](../reports/evidence/tests.txt) сохраняется.

## Запуск для демонстрации

```bash
make up CONFIG=candidate
make health
make seed
```

После сборки Compose ждёт готовности до 30 минут. У `make health` должны быть истинны `ok`, `postgres`, `vector`, `domain`, `embedder` и `llm`. В HTTP-ответе `llm` вынесен отдельно, так что одного `ok` для диалога мало. В поле `config` должна быть версия `candidate`. С ней можно пройти [демонстрацию](../reports/DEMO.md).

В свежем `.env` по умолчанию выбран baseline. Для смены версии явно задайте `CONFIG` в `make up`. Модели и БД используются повторно. При смене коммита перезапустите `make up` с нужной конфигурацией, чтобы в метаданных агента и журнале тестов была одна ревизия.

## Повторный прогон

Для воспроизведения использую текущий клон, один коммит и неизменные настройки на протяжении всего запуска. Первый блок ниже можно выполнять и после демо. У каждой попытки своя область в БД.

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

Если `make release-check` уже прошёл на этом коммите, он заменяет `make test`. Для `eval` и `load` достаточно работающего стенда. Эти команды сами создают отдельный процесс агента с указанной конфигурацией.

После последней команды смотрю оба комплекта.

```bash
cat reports/evidence/summary.json
cat results/evidence/summary.json
ls -lh results/evidence/ results/evidence/traces/
```

| Каталог | Содержимое |
|---|---|
| `reports/evidence/` | Опубликованный прогон. `make test` и `make release-check` проверяют именно его. |
| `results/` | Текущие `eval_*.jsonl`, `judge_*.json`, `load_*.json` и `tests.txt`. |
| `results/evidence/` | Собранная копия нового прогона, включая `summary.json`, `configs.json` и `traces/`. |

[Сборщик](../nimbus/bench/report.py) проверяет наличие `reports/evidence/summary.json`. В этом репозитории сводка уже есть, поэтому новые файлы идут в `results/evidence/`. Если запускать проект без опубликованной сводки, первый полный комплект попадёт в `reports/evidence/`. Лог тестов копируется, только если в нём указан коммит измерений.

Сравнивать удобно поля `stats`, `by_case` внутри каждой версии, `load` и `candidate_meets_rule`. В моём [отчёте](../reports/REPORT.md) разобраны расхождения с судьёй. В новом клоне поле `commit` может отличаться из-за коммитов с результатами и документацией. Проверка опубликованной сводки берёт ревизию из сохранённой попытки и пересчитывает хеши кода, конфигураций, промптов и данных.

## Если что-то пошло не так

- При ошибке старта проверьте `docker compose ps -a` и `docker compose logs --tail=80 agent llm embedder domain db`. Не публикуйте `.env` и вывод Compose с подставленными секретами.
- Если диалоги уже записаны, а судья прервался, повторите тот же `make eval CONFIG=...` на той же ревизии без удаления `results/`. Продолжатся недостающие оценки. После полностью успешного запуска следующая команда для этой версии начнёт новый эксперимент.
- Если свежей сводки нет, посмотрите вывод последнего `make load`. Обе оценки должны завершиться до обоих замеров. Если ни в одной версии не удалось получить ответ с источником или восстановить запись в `eval-17`, сборщик не сможет выбрать две трассы. Исходные диалоги при этом лежат в `results/`. Папка `results/evidence/` может ещё содержать предыдущий прогон.

Для остановки используйте `make down`. PostgreSQL и веса в томах сохранятся. `make clean` удалит тома. Для повторной проверки это не требуется.
