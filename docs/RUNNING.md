# Запуск и оценивание

Установка и проверка сохранённых результатов — в [README](../README.md).
Все команды выполняются из корня проекта; выходная папка и session ID должны быть новыми.

## Подключение модели

Скопировать `configs/workflow.live.example.json` в `configs/local.live.json`.
Заполнить model_id, HTTPS base_url, тарифы за 1000 токенов, валюту, дату/источник
тарифа, лимиты и session_max_cost. `model.structured_output` — json_schema
либо json_object; native schema проверяется на dev без скрытого fallback.

В `.env` нужны LABESTRA_API_KEY, LANGFUSE_BASE_URL, LANGFUSE_PUBLIC_KEY и
LANGFUSE_SECRET_KEY. Файл автоматически не загружается:

```bash
set -a
source .env
set +a
.venv/bin/python -m labestra.kt4.prompts publish --output configs/local.prompt-versions.json
```

Полученный объект plan/answer перенести в observability.prompt_versions
конфига. Числовые версии и SHA-256 проверяются перед вызовом; latest не используется.

До live-вызова проверить резерв на fixture-примере из README:

```bash
.venv/bin/python -m labestra.kt4.token_audit --sessions runs/local/kt4/demo \
  --model-id openai/gpt-4.1-mini --preflight --output runs/local/preflight.json
```

Затем выставить
workflow.token_bound_verified: true. Модельный usage остаётся источником расхода,
а оценка tiktoken по тексту/framing не заменяет точный счёт API.

```bash
./run.sh kt4 run --variant system --split dev --config configs/local.live.json \
  --participant operator --case-id dev-01 --case-id dev-04 \
  --session-id dev-sdk --output runs/local/dev
.venv/bin/python -m labestra.kt4.token_audit --sessions runs/local/dev \
  --model-id openai/gpt-4.1-mini --output runs/local/token-audit.json
```

Для другой модели нужен соответствующий токенизатор. Отмена stream не гарантирует
отмены списания; неизвестный usage останавливает последующие платные вызовы.

## Новый эксперимент

В копии `configs/kt4.experiment.example.json` указать путь к live-конфигу,
числовые версии промптов, baseline, рубрику и политику J1: top3 или operator.
Проверить эталоны; для holdout нужен eval/private из пакета оценки.
Зафиксировать чистую рабочую копию кода до freeze.

```bash
.venv/bin/python -m labestra.kt4.experiment \
  --draft configs/local.kt4.draft.json --private eval/private \
  --output configs/local.kt4.frozen.json
./run.sh kt4 run --variant system --split holdout --private eval/private \
  --experiment configs/local.kt4.frozen.json --participant operator \
  --repeat 1 --session-id holdout-system-r1 --output runs/local/experiment
```

Повторить для visible/holdout, baseline/system и repeat 1, 2, 3 с разными ID.
Изменение frozen-входов блокирует запуск. Сохранённый протокол исходного
эксперимента не переписывается для запуска новой версии.

## Трейсы и оценивание

```bash
.venv/bin/python -m labestra.kt4.fetch --sessions runs/local/experiment \
  --output runs/local/readback --bulk
.venv/bin/python -m dataset_tools.kt4 --private eval/private \
  --live-export runs/local/readback/live-export.jsonl
.venv/bin/python -m labestra.kt4.dashboard packet \
  --live-export runs/local/readback/live-export.jsonl --sessions runs/local/experiment \
  --private eval/private --experiment configs/local.kt4.frozen.json \
  --reviewers reviewer_a reviewer_b --output runs/local/forms
```

Readback сверяет серверные наблюдения с локальным результатом и телеметрией.
При задержке индексации повторяется чтение, а не генерация. Каждому проверяющему
передаётся только его HTML-форма, без ключа сопоставления и чужих оценок.

```bash
.venv/bin/python -m labestra.kt4.dashboard report \
  --live-export runs/local/readback/live-export.jsonl --sessions runs/local/experiment \
  --private eval/private --experiment configs/local.kt4.frozen.json \
  --ratings runs/local/forms/private-key.json ratings-a.jsonl ratings-b.jsonl \
  --output runs/local/report
```

Формулы и правила оценки — [EVALUATION.md](EVALUATION.md).

## Replay

```bash
./run.sh kt4 replay --run runs/submission/kt4/failures/visible-19 \
  --output runs/local/replay-visible-19
```

Записанные модель, инструменты и взаимодействия воспроизводятся без сети.
Изменённый хеш, запрос или порядок вызовов останавливают проверку.
