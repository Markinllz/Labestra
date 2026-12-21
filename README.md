# Labestra

Приложение для поиска научных статей и подготовки ответов
с утверждениями и ссылками на точные фрагменты источников.

- **J1:** вопрос → план → поиск → выбор статей → сохранённый корпус.
- **J2:** вопрос и корпус → поиск фрагментов → ответ с основаниями.
- **Baseline:** тот же поиск и извлечение цитат без LLM.

Интерфейсы — CLI и Streamlit. Стек: Python, SQLite FTS5/BM25, OpenAI SDK, Pydantic и Langfuse.

## Установка и проверка

Python 3.11+, SQLite с FTS5 и [uv](https://docs.astral.sh/uv/getting-started/installation/).
macOS/Linux; Windows — через WSL.

```bash
uv sync --locked --extra kt4
./run.sh check
./run.sh verify --output runs/local/review-check
```

`check` проверяет данные и запускает тесты. `verify` пересчитывает сохранённые
результаты КТ3/КТ4, сверяет native-трейсы и выполняет replay. API-ключи не нужны.
Для повторной проверки выбрать новую выходную папку.

## Запуск

Технический пример без API:

```bash
./run.sh kt4 run --variant system --fixture --participant demo \
  --split dev --case-id dev-01 --case-id dev-04 --session-id demo
```

Для baseline заменить `--variant system` на `--variant baseline` и выбрать новый
session ID. Подключение модели и реальные прогоны — [RUNNING.md](docs/RUNNING.md).

## Веб-интерфейс

[Открыть Labestra](https://labestra.streamlit.app/) — поиск, выбор источников, цитаты и сохранённый пример ответа.
Генерация новых ответов требует настроенного доступа к модели.

```bash
uv sync --locked --extra demo
./run.sh demo
```

Открыть `http://localhost:8501`. Поиск, выбор источников, цитаты и сохранённый
реальный dev-пример работают без API-ключей. Страница покрывает ручной выбор
корпуса и J2; LLM-планирование J1 остаётся в CLI.
Настройка live-ответов и публикации — [RUNNING.md](docs/RUNNING.md#веб-интерфейс).

## Результаты

[Методика и результаты](docs/EVALUATION.md) ·
[Дашборд](runs/submission/kt4/dashboard.html) ·
[Исходные выполнения и разметка](runs/submission/kt4/evaluation.zip)

В КТ4 выполнено 216 заданий, включая holdout и три повтора каждого варианта.
Сохранены все ошибки, ресурсы и исходные оценки. Полные таблицы и ограничения
сравнения приведены в методике. HTML-дашборд нужно скачать и открыть браузером.

## Документация

- [Design doc](design_doc.md) — контракт, бюджеты, архитектура и разбор ошибок.
- [Данные](docs/DATASET.md) — источники, форматы и проверки.
- [Workflow](docs/WORKFLOW.md) — выполнение, инструменты и артефакты.
- [ADR](adr/) — архитектурные решения.
