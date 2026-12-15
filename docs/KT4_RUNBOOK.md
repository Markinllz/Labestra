# Запуск и проверка КТ4

Общий вход baseline/system — `./run.sh kt4 run`. Цепочка J1/J2 использует
Async OpenAI SDK, Pydantic и общий Runtime; политика повторов использует Tenacity. Поиск остаётся локальным FTS5/BM25.
Трейсы и версии промптов — Langfuse; записи для replay сохраняются с результатом.

## Установка

Python 3.11+ и [uv](https://docs.astral.sh/uv/getting-started/installation/).

```bash
uv sync --locked --extra kt4
uv run --locked --extra kt4 python -m unittest discover -s tests -v
uv run --locked --extra kt4 python -m dataset_tools.kt4
```

Скопировать `.env.example` в `.env`, заполнить API-ключ и реквизиты проекта
Langfuse. Этот файл не коммитится и не загружается автоматически.

```bash
set -a
source .env
set +a
```

Нужны `LABESTRA_API_KEY`, `LANGFUSE_BASE_URL`, `LANGFUSE_PUBLIC_KEY`,
`LANGFUSE_SECRET_KEY`. Модель и base_url задаются в локальном JSON-конфиге.
Не передавать ключи в аргументах команд или конфиге.

## Проверка без API

```bash
./run.sh kt4 run --variant system --fixture --participant smoke \
  --split dev --case-id dev-01 --case-id dev-04 \
  --session-id smoke-system --output runs/local/kt4-smoke
./run.sh kt4 run --variant baseline --fixture --participant smoke \
  --split dev --case-id dev-01 --case-id dev-04 \
  --session-id smoke-baseline --output runs/local/kt4-smoke
./run.sh kt4 replay --run runs/local/kt4-smoke/smoke-system/dev-04 \
  --output runs/local/kt4-smoke/replay-j2
```

Fixtures разрешены только на dev и не используются как измерение качества.
Каждая папка/сессия создаётся один раз; для нового запуска нужен новый ID.
Replay проверяет хеши, порядок и входы всех вызовов, конечный ответ, evidence,
статус, корпус и usage. Он не создаёт модель, не вызывает реальные инструменты
и не использует API как запасной вариант. Время replay отделено от live.
Отмена и deadline проверяются до финализации ответа. После этой границы
атомарная запись готового результата завершается; Ctrl-C останавливает следующую задачу.

## Подключение модели и промптов

1. Создать локальный конфиг из `configs/workflow.live.example.json`.
   Указать провайдера, HTTPS base_url, модель, тарифы за 1000 токенов, источник
   и дату тарифа, лимиты и общий бюджет сессии. Для dev использовать отдельный
   согласованный бюджет. `model.structured_output` принимает `json_object`
   или `json_schema`; отсутствие поля означает JSON mode.
2. Проверить native structured output на dev. Для `json_schema` в запрос
   передаётся схема J1 либо J2; скрытого fallback с повторным списанием нет.
   При JSON mode остаётся та же строгая проверка Pydantic и evidence.
3. Проверить консервативную оценку контекста на fixture-запросах выбранным
   токенизатором (`token_audit --preflight`, см. ниже) и выставить
   `workflow.token_bound_verified: true`. Расход всё равно берётся из usage
   провайдера; превышение резерва завершает запуск ошибкой.
4. Опубликовать тексты промптов в своём Langfuse. Эта команда создаёт версии
   промптов, но не вызывает модель:

```bash
uv run --locked --extra kt4 python -m labestra.kt4.prompts publish \
  --output configs/local.prompt-versions.json
```

Перенести полученный объект в `observability.prompt_versions` локального
live-конфига для dev и проекта эксперимента для финальных запусков. В нём
для `plan`/`answer` указаны name, числовая version и SHA-256. Перед каждым
live-запуском текст загружается из Langfuse без fallback и сверяется с локальным.

```bash
./run.sh kt4 run --variant system --split dev \
  --config configs/local.live.json --participant operator \
  --case-id dev-01 --case-id dev-04 --session-id dev-sdk \
  --output runs/local/kt4-dev
```

`top3` — фиксированное подтверждение и выбор первых трёх найденных источников,
без человека и без gold. Для операторского выбора указать `--j1-policy operator`.
Политику финального J1 выбирают до открытия holdout и сохраняют в freeze.
Baseline всегда остаётся `extractive-v1`; различие операторского отбора с
baseline отдельно учитывается при выводах.

Проверить реальные TTFT, usage, схему, evidence, версию/алиас модели,
просмотреть J1/J2 в Langfuse и выполнить replay обоих запусков. Остановка
ожидания и закрытие stream не гарантируют отмены вычисления/списания у провайдера.
Неизвестный usage останавливает дальнейшие платные вызовы сессии.

## Проверка токенизации

Для выбранной OpenRouter-модели `openai/gpt-4.1-mini` используется её токенизатор
из tiktoken, а не токенизатор другой модели. Первый запуск tiktoken может
скачать словарь. Для другой модели нужен соответствующий токенизатор.

```bash
uv run --locked --extra kt4 python -m labestra.kt4.token_audit \
  --sessions runs/local/kt4-dev --model-id openai/gpt-4.1-mini \
  --output runs/local/token-audit.json
```

До первого платного dev-вызова можно выполнить тот же анализ запросов из
`kt4-smoke`, добавив `--preflight`. При этом provider usage и версия модели
оставляются неизвестными: синтетические токены fixture не являются счётом API.
Этот режим проверяет резерв на образцах, а live-аудит затем проверяет расход.

Отчёт сравнивает байтовый резерв, оценку токенизатора с framing и фактический
usage. Для J2 также показывает число фрагментов, вмещаемых каждым способом.
Оценка framing не выдаётся за точный счёт провайдера. Политику резерва не
переключаем после просмотра holdout.

## Фиксация эксперимента

Куратор сначала проверяет закрытые эталоны и корректно обновляет приватную
версию/manifest. Рабочая копия кода должна быть закоммичена. Копию
`configs/kt4.experiment.example.json` сохранить как `configs/local.kt4.draft.json`.
Указать путь к реальному live-конфигу, версии промптов, seed и рубрику,
`evaluation.j1_selection_policy` (`top3`/`operator`).

```bash
uv run --locked --extra kt4 python -m labestra.kt4.experiment \
  --draft configs/local.kt4.draft.json --private eval/private \
  --output configs/local.kt4.frozen.json
```

Команда ставит фактическое время, сохраняет копию live-конфига без ключей,
коммит и хеши кода, промптов,
рубрик, проверенных gold и обоих manifest. Не изменяет исходные наборы.
Дальнейшее изменение этих входов блокирует запуск. Содержимое holdout не
передаётся в решающий workflow до успешной проверки frozen-конфигурации.

## Финальные повторы

Для каждой пары split × variant выполнить повторы 1, 2, 3 с разными session ID.
Один пример ниже; остальные запускаются той же командой с другими значениями.
Доступ к API и бюджет полного эксперимента согласуются отдельно от dev.

```bash
./run.sh kt4 run --variant system --split holdout --private eval/private \
  --experiment configs/local.kt4.frozen.json --participant operator \
  --repeat 1 --session-id kt4-holdout-system-r1 --output runs/local/kt4-final
```

Baseline: `--variant baseline`. Visible: `--split visible`.
По текущему составу 24 visible + 12 holdout × 2 варианта × 3 повтора = 216
запусков. Все попытки сохраняются. Пропуски, ошибки и неизвестный расход не
заменяются успешным повтором без отражения дополнительной попытки в отчёте.

## Выгрузка и оценивание

Сначала получить подтверждение фактического приёма трейсов сервером:

```bash
uv run --locked --extra kt4 python -m labestra.kt4.fetch \
  --sessions runs/local/kt4-final --output runs/local/kt4-readback
uv run --locked --extra kt4 python -m dataset_tools.kt4 --private eval/private \
  --live-export runs/local/kt4-readback/live-export.jsonl
```

Readback сохраняет оригинальные наблюдения Langfuse и сверяет их с локальными
ответами и телеметрией. Сразу после flush данные могут ещё индексироваться;
при неполном trace повторить чтение позже, не перезапускать модель.

Далее использовать [команды оценки](../labestra/kt4/EVALUATION.md) `packet` и
`report` с этой выгрузкой, каталогом `kt4-final`, приватным пакетом и frozen-файлом.
Одинаковая рубрика применяется к baseline/system; два проверяющих получают
отдельные формы без названий вариантов. Полное согласие заранее не предполагается.
Различия стиля могут частично раскрывать вариант; это ограничение сохраняется.

В итоговом `dashboard.html` есть все SLI курса: TTFT/e2e P50/P95, стоимость,
отказы, эскалации, ошибки инструментов, среднее/P95 шагов, знаменатели и разброс.
`langfuse.json` — дополнительный импорт native-виджетов; совместимость с вашим
сервером проверить в UI. Fixture/replay/dev отделены от финальных результатов.

## Разбор трёх провалов и сдача

```bash
uv run --locked --extra kt4 python -m labestra.kt4.failures \
  --report runs/local/kt4-final-report/report.json --sessions runs/local/kt4-final \
  --output runs/local/kt4-failure-evidence.json
```

Команда собирает фактические input/output, observation ID и хеши для трёх
кандидатов отчёта. Аналитик проверяет объяснение и исправление по этим полям,
после чего три разбора включаются в раздел 9 design doc. Если полей недостаточно,
сначала улучшается trace; причина не придумывается по одному финальному ответу.
Раздел 3 обновляется числовыми SLI из итогового отчёта, раздел 10 — реальными
режимами отказа. Для преподавателя сохраняются экспорт/скриншот дашборда,
ссылки на три trace, записи replay, конфигурация без ключей и итоговые таблицы.

Последние шаги: обновить описание PR КТ4, добавить преподавателя в reviewers,
отправить ссылку в форму курса. Платформенный доступ, реальные измерения и
человеческие оценки не подменяются локальными fixture-проверками.
