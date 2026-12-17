# Один GPU-сервер с Ubuntu 24.04

## Выбор сервера

Подойдёт VM с проброшенной видеокартой или физический сервер с Ubuntu 24.04 x86-64, root и systemd. Уточните у провайдера, что можно запустить собственный Docker Engine с доступом к GPU. Внутри арендованного контейнера это часто недоступно, даже если работает `nvidia-smi`.

Для четырёх одновременных запросов рекомендуются свободная RTX 3090 24 ГБ, 8 vCPU, 32 ГБ RAM и 80 ГБ свободного места под Docker, модели и данные. Для первой загрузки нужен доступ к репозиториям пакетов Ubuntu, Docker и NVIDIA, GitHub, Docker Hub, ghcr.io, PyPI, Hugging Face и хранилищу весов.

[vLLM](../compose.yaml) обслуживает [Qwen3-4B-Instruct-2507](https://huggingface.co/Qwen/Qwen3-4B-Instruct-2507/tree/cdbee75f17c01a7cc42f958dc650907174af0554) в BF16. Тензоры весов занимают около 7,5 ГиБ. Кэш для четырёх последовательностей по 8192 токена требует ещё до 4,5 ГиБ без учёта буферов движка. Доля памяти GPU для vLLM задана как 0,88. [BGE-M3](https://huggingface.co/Xenova/bge-m3/tree/4de13258303883538bd53b696b452bf8099f0858) работает на CPU того же сервера через ONNX Runtime. [Конфигурация поиска](../conf/retrieval/default.yaml) фиксирует SHA-256 весов и токенизатора.

## Проверка хоста

Все блоки выполняются в Bash на сервере. На чистом хосте с установленным драйвером войдите под root. При наличии только sudo сначала выполните `sudo -i`. Переходите к следующему блоку после успешного выполнения предыдущего.

```bash
cat /etc/os-release
cat /proc/1/comm
uname -m
nvidia-smi
df -h /
```

Ожидаются Ubuntu 24.04, systemd и x86_64. Для образа vLLM с CUDA 12.8.1 рекомендуется драйвер, для которого `nvidia-smi` показывает поддержку CUDA 12.8 или новее. CUDA Toolkit на хосте не требуется. Python 3.12 и uv уже есть на этапе сборки Docker-образов.

## Git, Python и uv

На хосте Python нужен для `make env`. Установка [uv](https://docs.astral.sh/uv/getting-started/installation/) позволяет проверить lock-файл из клона. Контейнеры ставят зависимости самостоятельно.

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

## Docker Engine и Compose

Для нового сервера используйте [репозиторий Docker для Ubuntu](https://docs.docker.com/engine/install/ubuntu/). Если Docker уже настроен, проверьте `docker version` и `docker compose version`. Нужен Compose с поддержкой `up --wait` и `--wait-timeout`. Конфигурация проверена с Compose v2.39.4.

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

## Доступ к GPU из Docker

Установите [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) и проверьте карту внутри контейнера. Перезапуск Docker затрагивает все контейнеры этого хоста.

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

Если внутри контейнера карта не видна, проверьте драйвер, права и разрешения виртуальной машины до скачивания моделей.

## Старт и измерения

Замените `OWNER/REPO` на путь репозитория. В его корне должны находиться `Makefile`, `compose.yaml`, `.env.example` и остальные файлы проекта. Используйте свежий клон и пустые тома при первом развёртывании. Для повторной загрузки и перезапуска сохраните том PostgreSQL и соответствующий ему `.env`. Если удалить `.env` при существующем томе, `make env` сгенерирует новый пароль, а сервер БД сохранит предыдущий.

```bash
git clone https://github.com/OWNER/REPO.git nimbusdesk
cd nimbusdesk
git rev-parse --short HEAD
uv lock --check
make env
make up CONFIG=baseline
make health
make seed
make test
```

Для первого запуска Compose ждёт готовности до 30 минут после сборки. Проверьте шесть полей со значением `true` по [README](../README.md) и успешное завершение тестов. При ошибке посмотрите состояние контейнеров и журнал на сервере.

```bash
docker compose ps -a
docker compose logs --tail=80 agent llm embedder domain db
```

При медленной загрузке образов или весов дождитесь её окончания. После устранения причины повторите `make up CONFIG=baseline`, затем проверку готовности, загрузку данных и тесты. Не публикуйте полный журнал, `.env` или вывод `docker compose config` с подставленными секретами.

Для проверки с клиентом следуйте [демонстрации](../reports/DEMO.md). Она включает повторную загрузку и перезапуск с сохранением данных. Оценочные сценарии выполняются в своих областях БД. На время измерений освободите GPU от других задач. Не меняйте ревизию, настройки и подсказки между командами.

```bash
make eval CONFIG=baseline
make eval CONFIG=candidate
make load CONFIG=baseline CONCURRENCY=1
make load CONFIG=baseline CONCURRENCY=4
```

## Публикация результатов

После обеих оценок и замеров на двух уровнях проверьте сводку, две трассы и журнал тестов.

```bash
cat reports/evidence/summary.json
ls -lh reports/evidence/ reports/evidence/traces/
tail -n 3 reports/evidence/tests.txt
make release-check
git status --short
```

При первом прогоне ожидаются 11 файлов, включая журнал успешного `make test` с той же ревизии. Проверьте, что в `summary.json` у обеих версий одна ревизия, по 12 записей в `by_case`, а в `load` сохранены уровни 1 и 4 по 10 запросов. Если в репозитории уже есть `reports/evidence/summary.json`, повторные результаты сохраняются в `results/evidence/`. Для проверки достаточно сравнить их с опубликованными. `make release-check` сверяет опубликованную сводку с первичными записями на той же версии кода и корпуса. Если в обеих папках сводки нет, проверьте вывод последнего `make load`. При отсутствии одной из обязательных трасс проверьте в `results/eval_*.jsonl` ответы с источниками и сценарий `eval-17`.

В свой репозиторий можно сначала отправить результаты, а затем отдельным коммитом добавить текст отчёта. Укажите своё имя и email для Git. Проверьте перечень файлов перед отправкой. При аутентификации GitHub по HTTPS вводите токен только по запросу пароля.

```bash
git config user.name "Имя автора"
git config user.email "Адрес автора из GitHub"
git add reports/evidence/
git diff --cached --stat
git status --short
git commit -m "Save evaluation, load measurements and request traces"
git push origin HEAD
```

## Отчёт

Отчёт заполняется вручную. В актуальном клоне скопируйте [шаблон](../reports/REPORT_TEMPLATE.md) один раз. Команда с `-n` сохраняет существующий файл.

```bash
cp -n reports/REPORT_TEMPLATE.md reports/REPORT.md
```

Впишите окружение, Git-коммит эксперимента из `summary.json`, настройки, гипотезу и список сценариев. По [протоколу](../reports/PROTOCOL.md) сопоставьте результаты двух версий с исходными диалогами и оценками судьи. Приведите примеры ошибок, обоснуйте решение по candidate, заполните таблицу нагрузки и объясните действия в обеих трассах. В рабочей копии отчёта оставьте строки для 1 и 4 согласно §7 задания. Исходный шаблон сохраните без изменений. Ссылайтесь на файлы в `evidence/` относительно отчёта.

После заполнения проверьте текст и отправьте его в свой репозиторий. Повторный запуск моделей для правок отчёта не нужен.

```bash
git add reports/REPORT.md
git diff --cached
git commit -m "Document results and compare agent configurations"
git push origin HEAD
```

После окончания экспериментов на сервере выполните `make down`. Тома БД и моделей сохранятся.
