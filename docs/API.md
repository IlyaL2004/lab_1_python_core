# Входные и выходные данные

API завершённой ЛР1 сохраняется. Ниже добавлены функции ЛР2 по основному Python Core; архив документации ЛР1 находится в [lab1/API.md](lab1/API.md). Версия пакета — 1.1.0, формат `Submission` — версия 1.

## ЛР3: модели и сохранённая история

Интерфейсы выполнения и хранения доступны из Python и через CLI. `SQLiteJobRepository` сохраняет историю между запусками через тот же контракт, что и репозиторий в памяти. Третий этап добавляет `submit`, `analyze --db`, `status`, `report`. `Submission`, `AnalysisContext` и `AnalysisReport` сохраняют прежние форматы; версия пакета остаётся 1.1.0.

| Модель или метод | Вход | Выход |
|---|---|---|
| `job_models.JobOptions(...)` | `timeout_seconds=5.0`, `behavior="normal"`, `delay_seconds=0.05`, `cpu_iterations=1`, `plugins=False` | Проверенные неизменяемые условия исполнения; неверное значение вызывает `JobError(configuration_error)` |
| `job_models.AnalysisJob(...)` | ID/хеши, анализатор, ключ, статус, номер попытки, времена, контекст и настройки | Неизменяемая запись попытки; обычно создаётся репозиторием |
| `AnalysisJob.to_dict()` | Текущая попытка | Новый JSON-совместимый словарь её полей |
| `job_models.JobError(code, message)` | Код и описание ошибки | Исключение с атрибутами `code`, `message` |
| `JobError.to_dict()` | Текущая ошибка | Словарь с `code` и `message` |
| `job_repository.InMemoryJobRepository()` | Нет | Пустой репозиторий исходных сдач, попыток и отчётов в памяти |
| `job_repository.SQLiteJobRepository(path)` | `Path` к SQLite-файлу | Открытый репозиторий; отсутствующие таблицы создаются, прежняя история сохраняется |

`AnalysisJob` содержит `job_id`, `submission_id`, `submission_hash`, `analyzer_id`, `config_hash`, `status`, `attempt_no`, `idempotency_key`, `created_at`, `updated_at`, `context`, `options`, а также необязательные `started_at`, `finished_at`, `error_code`, `error_message`. Времена — строки UTC. Пока job не начат/не завершён, соответствующее время равно `None`.

Статусы: `pending`, `running`, `succeeded`, `failed`, `cancelled`. Последние три терминальные. Тайм-аут задаёт `failed` с кодом `timeout`, отмена — `cancelled`. Явная обработка незавершённой попытки прежнего процесса задаёт `failed/interrupted`. Терминальная попытка не перезаписывается; повтор оформляется отдельной записью.

В `JobOptions` тайм-аут должен быть конечным числом больше нуля, задержка — конечным неотрицательным числом, `cpu_iterations` — положительным целым, `plugins` — строго `bool`. `behavior` допускает `normal`, `delay`, `error`, `hang`. Эти параметры не входят в `config_hash`, который вычисляется из прежнего `AnalysisContext.config_payload()`.

## ЛР3: интерфейс репозитория

`job_repository.JobRepository` — общий `Protocol`. Внутренний `_JobOperations` реализует проверки и переходы состояний; `InMemoryJobRepository` и `SQLiteJobRepository` предоставляют хранение. Обе реализации поддерживают `with` и `close()`, используются одним владельцем. SQLite сохраняет содержимое между запусками процесса, репозиторий в памяти — только в текущем процессе.

| Метод | Вход | Выход |
|---|---|---|
| `add_submission(value)` | `Submission` | `"accepted"` либо `"duplicate"`; другой текст с прежним ID вызывает `conflict` |
| `get_submission(submission_id)` | ID исходной версии | `Submission` либо `None` |
| `create_job(submission_id, analyzer_id, context, idempotency_key, options)` | Сохранённая сдача, анализатор, согласованный контекст, ключ, `JobOptions` | `(AnalysisJob, created: bool)`; новая попытка имеет `pending`, анализ не запускается |
| `get_job(job_id)` | ID попытки | `AnalysisJob` либо `None` |
| `get_job_by_key(idempotency_key)` | Ключ запроса | Прежняя попытка либо `None` |
| `list_jobs()` | Нет | Список попыток в порядке создания |
| `start(job_id)` | ID `pending`-попытки | Сохранённое `running` с временем старта |
| `finish(job_id, status, error_code, error_message)` | Незавершённый job, `failed`/`cancelled`, непустые код и описание | Терминальное состояние со временем завершения |
| `complete_success(job_id, report)` | ID `running`-попытки и согласованный `AnalysisReport` | `succeeded`, сохранённый вместе с проверенным отчётом |
| `get_report(job_id)` | ID попытки | `AnalysisReport` либо `None` |
| `interrupt_unfinished()` | Нет; прежний владелец уже остановлен | Список ID переведённых из `pending`/`running` в `failed/interrupted`; терминальная история не меняется |
| `close()` | Нет | `None`; дальнейшие операции запрещены, повторное закрытие допустимо |

Повтор ключа с одинаковыми `submission_hash`, `analyzer_id`, `config_hash` возвращает прежний job и `created=False`. Это правило действует и после `failed`; другие операционные параметры не заменяют прежние. Тот же ключ с другой тройкой вызывает `conflict`. Новый ключ создаёт отдельную попытку с увеличенным `attempt_no` для этой тройки. Несогласованное задание, отсутствующая сдача и неправильный переход состояния вызывают явную `JobError`.

`complete_success()` проверяет отчёт до сохранения. Реализация в памяти делает снимок словарей и восстанавливает его при исключении во время записи отчёта или статуса. Результат и `succeeded` доступны вместе; частичный результат откатывается. Сам объект исходной сдачи не изменяется.

В SQLite `complete_success()` выполняется внутри `BEGIN IMMEDIATE`: проверяет контекст и хеши отчёта, вставляет его и обновляет статус job. Успех завершает транзакцию через `COMMIT`, исключение — через `ROLLBACK`. Ошибка после вставки отчёта не оставляет частичную запись и готовый статус. Общие контрактные тесты проверяют одинаковое поведение памяти и SQLite.

Внутренние функции сериализации не заменяют публичные методы репозитория:

| Функция | Вход | Выход |
|---|---|---|
| `job_repository._json(value)` | JSON-совместимое значение | Строка JSON без NaN/Infinity для поля `payload` |
| `job_repository._job_from_json(text)` | Сохранённая JSON-строка попытки | `AnalysisJob` с восстановленными `AnalysisContext`, `Assignment`, `JobOptions` |
| `job_repository._report_from_json(text)` | Сохранённая JSON-строка отчёта | `AnalysisReport` с кортежами `Finding` и `Evidence` |

Исходная сдача читается через прежний `parse_submission()`. После повторного открытия SQLite-файла методы `get_submission()`, `get_job()`, `get_report()` возвращают сохранённые версии, в том числе из нового процесса. Чтение не создаёт новый отчёт и не меняет его время или ID.

`interrupt_unfinished()` вызывается после остановки прежнего исполнителя: явно в Python API либо из CLI `analyze --db` перед постановкой пакета. Конструктор репозитория, чтение, `JobExecutor.start()`, команды `submit`, `status` и `report` автоматически его не вызывают. Метод завершает незаконченные попытки с причиной `interrupted`, не возобновляя работу. Для новой попытки нужен новый ключ. На одну SQLite-базу допускается один владелец выполнения; блокировка владельца и повторы конкурентной записи не реализованы. Второй `analyze` нельзя запускать одновременно с первым. Соединение не передаётся потокам или дочерним процессам анализаторов.

## ЛР3: исполнитель и адаптер

| Интерфейс | Вход | Выход |
|---|---|---|
| `job_executor.JobExecutor(repository, adapter=None, *, concurrency_limit=3, queue_limit=20)` | Репозиторий, необязательный адаптер, положительные целые лимиты | Исполнитель, поддерживающий `async with` |
| `await executor.start()` | Нет | `None`; запущены работники, анализ ещё не поставлен |
| `await executor.submit(submission_id, analyzer_id, context, idempotency_key, options=JobOptions())` | ID принятой сдачи, анализатор, контекст, ключ, настройки | Новый `pending` либо прежний job; при переполнении — `JobError` с кодом `queue_full` |
| `await executor.cancel(job_id)` | ID ожидающей или выполняющейся попытки | Терминальный job после очистки; завершённый возвращается без изменения |
| `await executor.join()` | Нет | `None` после завершения принятой очереди; ошибка хранилища передаётся вызывающему коду |
| `await executor.close()` | Нет | `None` после отмены оставшихся работ и освобождения ресурсов |
| `executor.active_count`, `pending_count`, `peak_running` | Чтение свойства/атрибута | Число выполняющихся, ожидающих и максимум одновременно выполняющихся job |
| `job_adapters.JobAdapter.run(submission, analyzer_id, context, options)` | Сдача, имя анализатора, контекст, настройки | Асинхронно полученный `AnalysisReport` либо исключение |
| `job_adapters.analyze_sync(submission, analyzer_id, context, options)` | Те же аргументы | Синхронный отчёт; управляемые delay/error/hang изменяют условия запуска |
| `job_adapters.ProcessAnalyzerAdapter()` | Нет | Адаптер с отдельным `spawn`-процессом на анализ |
| `adapter.started`, `adapter.active_count` | Ожидание события / чтение свойства | Сигнал начала анализа в первом дочернем процессе / число неосвобождённых процессов |

Обычно используется `async with JobExecutor(...) as executor`. Постановка не ждёт завершения анализа. Ограничение очереди относится только к ожидающим работам, выполняющиеся считаются отдельно. Переполнение не создаёт job и не удаляет принятую сдачу. Повтор известного ключа не занимает новое место.

Каждый анализ выполняется с `asyncio.wait_for` и своим тайм-аутом. Отмена ожидающего job освобождает очередь, отмена работающего передаётся адаптеру. `CancelledError` после сохранения `cancelled` и освобождения ресурсов пробрасывается; управляющий работник собирает итог попытки. Политика `collect-errors` позволяет завершить остальные работы после ошибки одной из них.

Адаптер выполняет прежний синхронный анализ вне event loop, останавливает и присоединяет дочерний процесс при завершении, тайм-ауте и отмене. Код принятой сдачи не исполняется. В самостоятельном скрипте вызов `asyncio.run(...)` должен находиться под `if __name__ == "__main__":`, чтобы `spawn` не запускал основной код повторно.

Специальное имя анализатора `ast-features` вызывает прежнюю подготовку AST-признаков ЛР2. `cpu_iterations` задаёт число одинаковых вычислений, а содержательный отчёт формируется по последнему результату. Отказ метода даёт корректный отчёт с `processing_error`; это не исключение адаптера и не попарный score. `succeeded` у такого job означает, что анализ завершён и его отчёт сохранён.

## ЛР3: CLI

Все команды запускаются через `python -X utf8 -m school_lab.cli` установленного окружения. Прежний `analyze PATH` без `--db` сохраняет поведение ЛР1, а `compare`, `evaluate`, `benchmark` — поведение ЛР2.

| Команда или функция | Вход | Выход |
|---|---|---|
| `submit PATH --db DB` | UTF-8 JSONL и путь SQLite | JSON `accepted`, `duplicate`, `errors`; анализ не запускается |
| `analyze --db DB --assignments PATH --submission ID --idempotency-key KEY` | ID принятой сдачи, файл заданий и ключ; необязательный `--analyzer` | Итоговые `jobs`, `rejected`, `interrupted_job_ids`, лимиты, `peak_running`, `error_policy` |
| `analyze --db DB --assignments PATH --batch PATH` | Непустой JSON-список запросов | Такой же JSON итогов пакета |
| `status [JOB_ID] --db DB` | ID попытки либо только БД | Одна попытка либо `{"jobs": [...]}` со всей историей |
| `report JOB_ID --db DB` | ID попытки и БД | Сохранённый отчёт; без отчёта — `report_unavailable`, без job — `not_found` |
| `job_cli.submit_file(repository, path)` | SQLite-репозиторий и JSONL | Словарь принятых/повторных ID и ошибок строк |
| `await job_cli.analyze_jobs(args, repository)` | Настройки CLI и открытый репозиторий | Словарь итогов пакета после выполнения и освобождения ресурсов |
| `job_cli.run_job_command(args)` | Разобранные аргументы новой команды | Код 0/1/2, JSON в stdout либо stderr |
| `scripts/build_lab3_data.py` | Запуск без аргументов | Перезаписанные `data/lab3/submissions.jsonl`, `assignments.json`, `jobs.json` и краткая статистика в stdout |
| `examples/cancel_job.py` | `--data` (по умолчанию `data/lab3`), `--db` (по умолчанию `results/lab3/cancellation.sqlite3`) | JSON `cancelled_job`, `successful_job`, `report_id`, `active_processes_after_close`; история двух попыток в SQLite |

В одиночном запросе `analyze` по умолчанию использует `--analyzer length`, `--concurrency-limit 3`, `--queue-limit 20`, `--timeout 5`, `--behavior normal`, `--delay 0.05`, `--cpu-iterations 1`, `--config-version 1`. `--plugins` разрешает установленные анализаторы для текущего вызова. `--cancel-after` принимает конечное неотрицательное число секунд и отменяет незавершённые задания текущего пакета после постановки. Повтор старого ключа возвращает прежние настройки и результат; для другого запуска нужен новый ключ.

В каждой записи пакета обязательны непустые строки `submission_id`, `analyzer_id`, `idempotency_key`. Допустимы дополнительные `config_version`, `timeout_seconds`, `behavior`, `delay_seconds`, `cpu_iterations`. Остальные поля отклоняются. Значения записи заменяют общие настройки CLI. `--batch` не совмещается с `--submission`, `--idempotency-key` и `--analyzer`; с `--db` не передают позиционный путь JSONL.

CLI ставит пакет до ожидания результатов. Поэтому очередь 20 принимает все 20 демонстрационных запросов; при меньшем лимите лишние записи попадают в `rejected` с кодом `queue_full`, а исходные сдачи остаются в БД. Идентичный повтор ключа не создаёт новую попытку и не занимает место. Ошибки отдельных job собираются по политике `collect-errors`.

`analyze_jobs()` проверяет запросы и файл заданий, вызывает `interrupt_unfinished()` для старой незавершённой истории, затем выполняет новый пакет. Новый процесс CLI читает прежние сдачи/попытки/отчёты из той же БД. `status`/`report` не создают отсутствующий файл БД и не меняют состояния. Одновременно допускается один владелец выполнения на SQLite-файл.

JSON результата печатается в stdout с ASCII-экранированием, JSON ошибки запуска — в stderr. `json.loads` восстанавливает исходные Unicode-строки. Коды завершения: 0 — успех; 1 — ошибки отдельных сдач/заданий, отказ постановки или отмена; 2 — ошибка запроса, файла, конфигурации либо хранилища. У чтения отсутствующего job/отчёта `not_found`/`report_unavailable` код также 2. Ошибки аргументов `argparse` выводятся обычным сообщением с кодом 2.

Пример отмены ждёт событие `adapter.started` из настоящего дочернего процесса. После отмены он выполняет успешную попытку и закрывает ресурсы; `active_processes_after_close` равен нулю. Новые ключи создаются при каждом запуске примера. Его успешный результат можно открыть отдельной командой `report`, передав `successful_job.job_id` и тот же `--db`.

Проверка этапа: `./.venv/Scripts/python.exe -X utf8 -m pytest -q -p no:cacheprovider`. Текущие протоколы — `results/lab3/stage3/tests.txt` и `results/lab3/stage3/verification.json`; исторические результаты остаются в `stage1/` и `stage2/`. Измерения моделей конкурентности ещё не добавлены.

## ЛР2 поток, происхождение и разметка

| Функция или модель | Вход | Выход |
|---|---|---|
| `pipeline.iter_submissions(path, errors=None)` | Путь к UTF-8 JSONL и необязательный список ошибок | Ленивый итератор проверенных `Submission`; одинаковые ID/хеши пропускаются |
| `pipeline.file_sha256(path)` | Путь к файлу | SHA-256 как 64 шестнадцатеричных символа; файл читается блоками по 64 КиБ |
| `source_text.physical_lines(source)` | Исходная строка | `list[str]` без разделителей CRLF, CR и LF; конечный перевод строки не добавляет пустую строку |
| `evaluation.validate_split(submissions, provenance, split)` | Сдачи, происхождение по ID, списки ID `validation`/`test` | Словарь ID → часть; несогласованность вызывает `ValueError` |
| `evaluation.validate_pairs(rows, submissions, provenance, split)` | Явные записи разметки и проверяемый корпус | Список `LabelledPair`; несогласованность вызывает `ValueError` |
| `evaluation.LabelledPair(...)` | `left_id`, `right_id`, `split`, bool-метки `derivation_relation`/`template_only`, строка `explanation` | Неизменяемая разметка пары |
| `scripts/check_lab2_corpus.py` | Сохранённый корпус из `data/lab2/` | JSON проверки в stdout; прежние файлы результатов не изменяются |
| `scripts/build_lab2_corpus.py` | Необязательный `--output`; по умолчанию `data/lab2/` | Файлы фиксированного искусственного корпуса и статистика в stdout; существующие файлы корпуса перезаписываются |

У `iter_submissions` ошибки JSON, схемы и конфликтов при переданном `errors` добавляются в этот список с `line_no`, после чего чтение продолжается. Без списка первая `SubmissionError` передаётся вызывающему коду. Пустая физическая строка JSONL — ошибка формата. Ошибки файла и кодировки не скрываются. Генератор хранит ID и хеши принятых записей, но не весь исходный корпус. При раннем прекращении обхода вызывающий код закрывает генератор:

```python
from contextlib import closing
from pathlib import Path
from school_lab.pipeline import iter_submissions

with closing(iter_submissions(Path("data/lab2/submissions.jsonl"))) as rows:
    first = next(rows)
```

`validate_split` требует полное непересекающееся разбиение, непустые семейства, допустимых родителей без циклов и размещение каждого семейства только в одной части. `validate_pairs` дополнительно проверяет разные сдачи и студентов одного задания, отсутствие повторов и межчастных пар, строгие bool-метки и объяснение происхождения. В этом искусственном корпусе положительная `derivation_relation` соответствует общему семейству; `template_only` не может быть положительной производной парой.

`physical_lines` возвращает `[]` для пустого текста. Form feed и Unicode-разделители внутри строки не создают новых исходных строк. Эта политика используется анализаторами и проверкой evidence. Непарные Unicode-суррогаты отклоняются parser как ошибка поля; корректные строки сохраняются без нормализации. JSON CLI выводится с ASCII-экранированием, а `json.loads` восстанавливает исходные Unicode-значения.

## Признаки и сравнение

| Функция или модель | Вход | Выход |
|---|---|---|
| `SimilarityConfig(...)` | `method="token"` или `"ast"`, `n=3` для токенов, флаг исключения шаблона, предел evidence и версия | Проверенные неизменяемые настройки; неверные значения вызывают `ValueError` |
| `features.source_tokens(source)` | Python-код | Кортеж значимых токенов с исходными строками; неверный синтаксис вызывает `InvalidSource` |
| `features.token_occurrences(source, n=3, excluded=())` | Код, размер окна, диапазоны шаблона | Вхождения n-грамм, не пересекающие исключённые строки |
| `features.ast_occurrences(source, excluded=())` | Python-код, исходные диапазоны шаблона | Вхождения нормализованных AST-поддеревьев с первоначальными координатами |
| `features.InvalidSource(message)` | Причина некорректного Python | Исключение извлечения, преобразуемое в `status="invalid_source"` |
| `features.UnsupportedAST(message)` | Причина неподдерживаемой конструкции или глубины AST | Исключение извлечения, преобразуемое в `status="unsupported"` |
| `features.prepare_submission(submission, assignment, config)` | Принятая сдача, её задание, настройки | `PreparedSubmission`: хеши, признаки, вхождения, шаблон, статус и причина |
| `pipeline.iter_features(path, assignments, config, errors=None)` | JSONL, задания по ID, настройки, список ошибок | Ленивый итератор `PreparedSubmission`; неизвестное задание вызывает `SubmissionError` |
| `similarity.jaccard(left, right)` | Два множества | Число 0–1 либо `None` при пустом объединении |
| `similarity.eligible(left, right)` | Две сдачи или подготовленные записи | `bool`: разные ID и студенты одного задания |
| `similarity.compare_submissions(left, right, assignment, config, *, threshold=0.5)` | Две сдачи, задание, настройки, порог | Проверенный `PairResult`; признаки извлекаются при каждом вызове |
| `similarity.compare_prepared(left, right, *, threshold=0.5)` | Две подготовленные записи одной конфигурации и порог | Проверенный `PairResult` без повторной токенизации |
| `similarity.top_k(query, candidates, k=5, *, threshold=0.5)` | Подготовленный запрос, кандидаты, положительный k, порог | До k допустимых пар с определённым score, сортировка по score и ID |
| `similarity.validate_pair_result(result, left, right)` | Парный отчёт и две подготовленные записи | `None` либо `ValueError` при нарушении контракта |
| `PairResult.to_dict()` | Парный отчёт | Новый JSON-совместимый словарь |

`PreparedSubmission` хранит исходный код, ID студента/работы/задания, хеши, `frozenset` признаков, кортеж `FeatureOccurrence` и исключённые диапазоны. `FeatureOccurrence` содержит значение признака и включительные границы строк с 1. `PairEvidence` связывает один общий признак с двумя прежними объектами `Evidence` ЛР1. `PairResult` включает эти основания, исключения шаблона, score, статус, причину, порог и сигнал ручного разбора.

Статусы сравнения: `ok` — определённая оценка, `insufficient_data` — два пустых множества, `invalid_source` — некорректный Python, `unsupported` — конструкция или глубина вне возможностей AST-метода, `ineligible` — недопустимая пара. При отказе score равен `None`, совпадений evidence нет, `review_required=False`. Порог — конечное число от 0 до 1.000001; значение выше 1 позволяет отключить сигналы. В `compare` порог задаётся вручную; `evaluate` подбирает его по validation. Другая конфигурация или задание вызывают ошибку контекста. В top-k разные версии чужого студента сохраняются отдельно, а все версии автора запроса исключаются.

`iter_features()` закрывают так же, как `iter_submissions()`: через `contextlib.closing` при раннем выходе. Код в поступившей работе никогда не исполняется. Оба метода проверяют синтаксис через `ast.parse`; метод `ast` дополнительно сравнивает нормализованные поддеревья.

Команда `compare path --assignments assignments.json` принимает `--method token` или `--method ast`, `--query ID`, `--top-k K`, `--threshold X`, `--config-version V`, `--keep-template` и `--output path.json`. JSON содержит `config`, хеш корпуса, число принятых документов и сравнений, `pairs`, `undefined_pairs`, ошибки строк. При query в `pairs` попадает top-k; без query — все допустимые пары. Код завершения: 0 — приём успешен, 1 — ошибки отдельных записей, 2 — ошибка файла или настроек. Неопределённая оценка сама по себе не является ошибкой приёма. stdout/stderr содержат ASCII-экранированный JSON; выходной файл записывается в UTF-8.

CLI также содержит прежние `import` и `analyze`; `evaluate` оценивает два метода, `benchmark` измеряет время, память и профиль обработки.

`ast_occurrences()` поддерживает одну синхронную функцию после удаления шаблонных statements. Пустой код возвращает `()`. Имена параметров и локальных переменных заменяются по порядку исходных координат на `v0`, `v1`, …; функция — на `function`. Внешние имена, литералы, операторы и атрибуты сохраняют различия. Функции со сложными областями видимости, defaults, декораторами, аннотациями и другими перечисленными в README ограничениями вызывают `UnsupportedAST`; некорректный синтаксис — `InvalidSource`. `prepare_submission()` превращает эти исключения в явный статус с причиной и пустыми признаками.

Ссылки evidence используют координаты, сохранённые до нормализации, без печати исходника заново. `configuration_payload()` добавляет версию Python только для AST; токеновые хеши сохраняют прежний формат. Отчёт с отказом AST остаётся отчётом метода `ast`; подмены токеновым score нет.

## Оценка качества

| Функция | Вход | Выход |
|---|---|---|
| `evaluation.metrics(rows, threshold)` | Последовательность `(bool-метка, score либо None)` и конечный порог 0–1.000001 | Словарь TP/FP/FN/TN, precision, recall/F1 по определённым score, отказов и recall по всем положительным парам |
| `evaluation.choose_threshold(rows)` | Непустой список validation-меток и score | `(threshold, validation_metrics)`; максимум F1, при равенстве — больший порог |
| `experiments.run_experiment(corpus_path, assignments_path, provenance_path, split_path, pairs_path, output_dir, *, seed=42)` | Пять путей к данным, каталог результатов, целочисленный seed | Словарь `run.json` и четыре файла результатов; ошибки данных передаются вызывающему коду |

В `metrics()` решение положительно при `score >= threshold`. `score=None` увеличивает `abstentions`, но не входит в TP/FP/FN/TN. `precision=TP/(TP+FP)`, `recall_defined=TP/(TP+FN)`, `f1_defined=2TP/(2TP+FP+FN)`. `recall_all_positives` делит TP на число всех положительных меток, включая отказы. Нулевой знаменатель даёт `None`; типы меток, диапазон и конечность score/порога проверяются строго.

`choose_threshold()` проверяет наблюдаемые score и границы 0/1.000001. Для выбора неопределённый F1 считается нулём, но в возвращаемых метриках остаётся `None`. Без положительных меток либо при всех `score=None` выбирается 1.000001 — отсутствие сигналов. Пустой список и некорректные значения вызывают `ValueError`.

`run_experiment()` проверяет split и разметку до сравнений. Порог вычисляется только по validation; сравнения test начинаются после его фиксации. Методы используют один набор пар и одинаковые настройки из необязательного `config.json`. Необязательные `diagnostics.jsonl` и `diagnostic_cases.json` содержат отдельные диагностические случаи. Поле `transformation` в provenance используется для пояснения ошибок, но не является обязательным. Артефакты — `run.json`, `metrics.json`, `pair_results.jsonl`, `error_analysis.json`; повторный запуск в тот же каталог перезаписывает эти четыре файла.

Команда `evaluate` принимает `--data` (по умолчанию `data/lab2`), `--output` (по умолчанию `results/lab2`), `--seed` (42). В stdout выводится JSON сводки; корректное завершение возвращает 0, ошибка файла или конфигурации — 2 с JSON в stderr. Ошибочные прогнозы и отказы методов отражаются в метриках и не делают успешный запуск ошибкой. Данные качества загружаются для проверки взаимных связей; память не константна. После проверки входов для каждого метода каждая сдача подготавливается один раз. Пары сравниваются через `compare_prepared()`; локальный индекс освобождается по завершении расчёта. Признаки не обучаются на корпусе, а test-пары сравниваются после выбора порога по validation. Отдельная диагностика использует `compare_submissions()` со своими настройками.

## Нагрузки и профилирование

Все функции находятся в `school_lab.benchmarking` и используют стандартную библиотеку.

| Функция или модель | Вход | Выход |
|---|---|---|
| `FeatureIndexEntry(...)` | ID студента/задания, хеши, множество признаков, вхождения, диапазоны шаблона и статус | Неизменяемая запись индекса без исходных `text`/`code` |
| `build_feature_index(path, assignments, config)` | JSONL, словарь заданий, `SimilarityConfig` | Словарь ID сдачи → `FeatureIndexEntry`, построенный через ленивый `iter_features()` |
| `write_workload(path, examples, size, seed)` | Выходной путь, непустая последовательность `Submission`, положительный размер и целочисленный seed | `None`; UTF-8 JSONL с выбранными образцами и уникальными ID работ/студентов |
| `pair_results(submissions, assignments, config, *, cached=False)` | Небольшая последовательность сдач, задания, настройки метода; `cached=True` включает однократную подготовку | Список полных словарей `PairResult` допустимых пар с evidence |
| `run_benchmarks(corpus_path, assignments_path, output_dir, *, sizes=(100, 1000, 5000), repeats=3, seed=42)` | Пути к данным и каталогу результатов, уникальные положительные размеры, минимум три повтора, целочисленный seed | Сводка `benchmark.json`; дополнительно `baseline.json`, `optimization.json`, `profile_before.txt` и `profile_after.txt` |

`build_feature_index()` читает исходник построчно, но накапливает весь индекс: память зависит от числа и длины признаков и координат. Ошибочные JSONL-записи и неизвестное задание вызывают `ValueError`. Синтаксически неверный Python или неподдерживаемый AST сохраняется в индексе со статусом отказа; число таких записей приводится в `status_counts`, пустых признаков — в `empty_features`.

`pair_results()` исключает self-match, все версии того же студента и другие задания; порог равен 0.5. При `cached=False` обе сдачи подготавливаются заново для каждой пары; при `cached=True` локальный словарь хранит одну подготовленную запись на сдачу. Между вызовами он не сохраняется. `run_benchmarks()` берёт максимум первые 32 принятых образца, а для попарной части — первые 12 из них; нужна хотя бы одна допустимая пара. Остальная часть корпуса не используется как источник нагрузки. Генератор закрывается после выборки. Неверные размеры, повторы, seed, образцы или уже запущенный внешний `tracemalloc` вызывают `ValueError`; ошибки чтения и записи передаются вызывающему коду.

В каждой строке `scaling` находятся метод, конфигурация, размер и фактическое число записей индекса, счётчики статусов, `wall_seconds`/`peak_bytes` и их медианы. В `baseline.methods` исходные измерения находятся в `measurements`, вместе с числом допустимых пар и `result_sha256`. Хеш вычисляется по полным `PairResult.to_dict()`, включая evidence, после JSON-сериализации с `sort_keys=True`, `ensure_ascii=True` и стандартными разделителями. В `optimization.methods` сохраняются серии `before`/`after`, `full_results_equal` и `wall_speedup` — отношение медиан времени до/после. Полные списки словарей сравниваются непосредственно; различие вызывает `AssertionError`. Подготовка локального индекса входит в замер `after`.

Время и память измеряются отдельными сериями; сборка мусора выполняется до измеряемого участка. `perf_counter` работает без `cProfile` и `tracemalloc`. `peak_bytes` — пик выделений Python, не RSS процесса. Генерация нагрузочных файлов, вычисление хешей файлов и итогового списка отчётов, а также отдельный профиль не входят в эти замеры. Вычисление хешей сдач и конфигураций внутри подготовки входит в измеряемую операцию. Все операции последовательные; на больших размерах измеряется только построение индекса.

Команда `benchmark` принимает `--data` (`data/lab2`), `--output` (`results/lab2`), `--sizes` (100 1000 5000), `--repeats` (3), `--seed` (42). Успех возвращает 0 и JSON сводки в stdout. Ошибка файла/кодировки возвращает 2 и `source_unavailable` в stderr, неверные данные или параметры — 2 и `configuration_error`. Неверный синтаксис аргументов обрабатывает `argparse` через `SystemExit(2)`.

## Модели

| Класс | Вход конструктора | Выход |
|---|---|---|
| `AIDeclaration` | `used`, `verified_by_student` — bool; `tool`, `purpose` — строка либо None | Неизменяемая декларация |
| `Submission` | Версия схемы, идентификаторы, время, text/code, template_id и AIDeclaration | Неизменяемая версия сдачи |
| `Assignment(assignment_id, allowed_template, requirements)` | ID, строка шаблона, кортеж строк требований | Неизменяемые условия задания |
| `Evidence(submission_id, field, start_line, end_line)` | ID сдачи, поле text/code, включительные номера строк с 1 | Ссылка на исходный фрагмент |
| `Finding(kind, score, evidence, explanation)` | Вид наблюдения, число 0–1 либо None, кортеж ссылок, пояснение | Неизменяемое наблюдение |
| `AnalysisReport(...)` | ID отчёта и сдачи, хеш сдачи, имя и версия анализатора, хеш конфигурации, кортеж наблюдений, время и флаг проверки | Неизменяемый отчёт |

Конструкторы моделей не выполняют проверки схемы. Внешние сдачи проверяет `parse_submission`, файл заданий — `load_assignments`, готовые отчёты — `validate_report`. Полный список полей виден в `models.py`.

## Разбор и валидация

| Функция | Вход | Выход |
|---|---|---|
| `decode_json(line)` | Строка JSON | Разобранный Python-объект |
| `parse_submission(raw)` | Объект, ожидается словарь полей сдачи | Проверенная `Submission` |
| `require_object(raw, name)` | Значение и имя поля для ошибки | Исходный словарь со строковыми ключами |
| `require_fields(raw, expected, prefix="")` | Словарь, набор допустимых полей, префикс имени | `None`, если поля соответствуют схеме |
| `require_string(value, name, nonempty=True)` | Значение, имя поля, флаг проверки пустоты | Исходная строка |
| `optional_string(value, name)` | Значение и имя поля | Непустая строка либо `None` |
| `require_bool(value, name)` | Значение и имя поля | Исходный `bool` |
| `validate_timestamp(value)` | Значение даты и времени | Исходная строка ISO с часовым поясом |
| `reject_repeated_keys(pairs)` | Список пар ключ–значение из JSON | Словарь без повторяющихся ключей |
| `reject_constant(value)` | Строка NaN, Infinity или -Infinity | Не возвращает значение: вызывает ошибку |

При нарушении правил вызывается `SubmissionError`. Parser не обрезает строки, не преобразует неверные типы и не изменяет входные данные. Разбор JSON отделён от проверки схемы: например, строка `[]` является корректным JSON, но не сдачей.

## Ошибки и пример запуска

| Объект | Вход | Выход |
|---|---|---|
| `SubmissionError(code, field, message)` | Три строки: код, поле, описание | Объект исключения |
| `error.to_dict()` | Данные текущей ошибки | Словарь с ключами code, field, message |
| `AnalysisFailure(message)` | Строка с описанием ошибки анализа или регистрации | Объект исключения; описание доступно через str(error) |
| `examples/validate_one.py:main()` | Файл `data/submission.json` | Код 0 или 1; JSON результата выводится в терминал |

Коды: `invalid_json` — ошибка формата; `schema_error` — нарушение схемы; `unsupported_version` — неподдерживаемая версия; `conflict` — занятой ID с другим содержимым. Подробные docstrings можно посмотреть через `help(parse_submission)` после импорта функции.

## Хеширование

| Функция | Вход | Выход |
|---|---|---|
| `canonical_json(value)` | JSON-совместимый объект | Строка JSON с устойчивым порядком ключей |
| `stable_hash(value)` | JSON-совместимый объект | SHA-256 в виде строки из 64 шестнадцатеричных символов |
| `submission_hash(value)` | Проверенная `Submission` | SHA-256 всех полей сдачи |

В хеш входят исходные строки времени, текста и кода. Порядок ключей не важен; изменение любого поля модели меняет сериализуемые данные. Встроенный `hash()` не используется для устойчивого отпечатка между процессами.

## Репозиторий и сервис приёма

`SubmissionRepository` — протокол с методами `get` и `add`. Сервис получает репозиторий через конструктор; общего глобального хранилища нет.

| Класс или метод | Вход | Выход |
|---|---|---|
| `InMemorySubmissionRepository()` | Без аргументов | Пустое хранилище в памяти |
| `repository.get(submission_id)` | ID сдачи — строка | Сохранённая `Submission` либо `None` |
| `repository.add(submission)` | Проверенная `Submission` | `None`; запись сохранена, занятый ID вызывает `conflict` |
| `len(repository)` | Репозиторий | Количество сохранённых сдач |
| `SubmissionService(repository)` | Объект с контрактом `SubmissionRepository` | Сервис приёма |
| `service.accept(raw)` | Объект по схеме сдачи | `Acceptance`: status, submission_id, content_hash |
| `Acceptance(status, submission_id, content_hash)` | Статус accepted/duplicate, ID и SHA-256 | Неизменяемая квитанция приёма |

Повтор с тем же ID и хешем возвращает `duplicate`, сохраняя прежний объект в репозитории. Другое содержимое с занятым ID вызывает `SubmissionError`; для новой версии требуется новый ID. Неверный вход проверяется до изменения хранилища.

## Источники данных

`SubmissionSource` — протокол источника с методом `open()`. Контекстный менеджер возвращает итератор `SourceRecord`; проверку схемы выполняет сервис приёма, а не источник.

| Класс или метод | Вход | Выход |
|---|---|---|
| `SourceRecord(line_no, raw=None, error=None)` | Номер строки с 1; разобранные данные либо `SubmissionError` | Запись источника с данными или ошибкой |
| `SubmissionSource.open()` | Без аргументов | По контракту: контекстный менеджер итератора `SourceRecord` |
| `JSONLSource(path)` | `Path` к UTF-8 JSONL | Источник; файл ещё не открыт |
| `jsonl_source.open()` | Без аргументов | Контекстный менеджер итератора `SourceRecord` из файла |
| `InMemorySource(values)` | Список словарей сдач | Источник с глубокой копией входных данных |
| `memory_source.open()` | Без аргументов | Контекстный менеджер итератора копий записей из памяти |
| `StreamSource(stream)` | Открытый текстовый поток `TextIO`, например `StringIO` | Источник, использующий поток без передачи владения |
| `stream_source.open()` | Без аргументов | Контекстный менеджер итератора `SourceRecord` с текущей позиции потока |

Используйте `with source.open() as records:`. `JSONLSource` и `InMemorySource` при новом открытии начинают с первой записи. `JSONLSource` разбирает строки по мере обхода, сохраняет физические номера строк и помещает ошибки JSON в `record.error`. В том числе пустая строка становится ошибочной записью. `InMemorySource` копирует каждую выдаваемую запись, поэтому изменение вложенного словаря не влияет на следующий обход.

Файл закрывается при выходе из `with`, включая раннее прекращение обхода, отсутствие чтения и исключение. `OSError` и ошибки кодировки передаются вызывающему коду.

`StreamSource` читает с текущей позиции и нумерует строки каждого обхода с 1. Ошибка JSON становится записью с `error`; ошибка чтения передаётся вызывающему коду. Выход из контекста завершает итератор, но не закрывает и не перематывает поток. Владелец закрывает поток самостоятельно и вызывает `seek(0)` для повторного чтения. Для неперематываемого потока повтор с начала невозможен.

## Импорт и командная строка

| Класс или функция | Вход | Выход |
|---|---|---|
| `ImportSummary()` | Без аргументов; можно передать списки результатов | Отдельные списки accepted, duplicate, errors |
| `summary.to_dict()` | Данные текущего итога | Новый словарь с тремя списками для JSON |
| `import_source(source, service)` | Источник с контрактом `SubmissionSource` и `SubmissionService` | `ImportSummary`; ошибки записей содержат line_no, code, field, message |
| `import_file(path, service)` | `Path` к UTF-8 JSONL и `SubmissionService` | `ImportSummary`; ошибки записей содержат line_no, code, field, message |
| `cli.main(argv=None)` | Аргументы, например `["import", "data/submissions.jsonl"]` | Код 0/1/2 и JSON в stdout либо stderr |

`import_source` собирает `record.error` и `SubmissionError` сервиса по отдельным записям, продолжая обход. `import_file` — совместимая обёртка над `import_source(JSONLSource(path), service)`. Системные ошибки и ошибки кодировки прерывают импорт без отката уже принятых сдач. CLI преобразует их в `source_unavailable` и возвращает 2. Ошибки отдельных записей дают код 1, успех — 0. Неверные аргументы обрабатывает `argparse` через `SystemExit(2)`.

В одном процессе можно повторно использовать тот же сервис:

```python
from pathlib import Path
from school_lab.repositories import InMemorySubmissionRepository
from school_lab.services import SubmissionService
from school_lab.sources import import_file

repository = InMemorySubmissionRepository()
service = SubmissionService(repository)
path = Path("data/submissions.jsonl")

first = import_file(path, service)   # Две записи accepted.
second = import_file(path, service)  # Те же две записи duplicate.
print(len(repository))             # 2
```

Для замены источника достаточно изменить его создание:

```python
from school_lab.sources import InMemorySource, JSONLSource, import_source

source = JSONLSource(Path("data/submissions.jsonl"))
# Другой вариант: source = InMemorySource([raw_submission])
summary = import_source(source, service)
print(summary.to_dict())
```

Здесь `raw_submission` — словарь по схеме сдачи. Полный пример с отдельными репозиториями для сравнения находится в `examples/compare_sources.py`.

## Контекст и отчёты анализа

| Класс или функция | Вход | Выход |
|---|---|---|
| `AnalysisContext(assignment, mode="baseline", config_version="1")` | `Assignment`, режим baseline/stub и версия настроек | Неизменяемый контекст запуска |
| `context.config_payload()` | Без аргументов; поля контекста | Новый JSON-совместимый словарь задания, режима и версии |
| `make_report(value, ctx, analyzer_id, version, findings, *, review_required=False)` | `Submission`, `AnalysisContext`, имя и версия анализатора, кортеж `Finding`, флаг проверки | Созданный и проверенный `AnalysisReport` |
| `validate_report(report, value, ctx)` | Отчёт, исходная сдача и контекст | `None` при успехе; иначе `AnalysisFailure` |

`make_report` автоматически создаёт `report_id` через UUID, время `created_at` в UTC, SHA-256 сдачи и конфигурации. `config_hash` учитывает задание, режим и версию настроек. На одинаковом входе хеши сохраняются; ID и время нового отчёта создаются заново. Требования задания сохраняются в контексте и участвуют в хеше, но произвольные требования встроенные анализаторы автоматически не проверяют.

Допустимые `Finding.kind`: `similarity`, `rubric_feedback`, `processing_error`. `score=None` означает отсутствие числовой оценки. Число должно быть конечным и находиться в диапазоне 0–1; `bool` не подходит. `explanation` не может быть пустым. `findings` и `evidence` хранятся в кортежах. Проверка отчёта связывает его с конкретной сдачей и конфигурацией и проверяет ссылки на существующие строки `text`/`code`.

## Анализаторы

`Analyzer` — `Protocol` с атрибутами `analyzer_id`, `analyzer_version` и методом `analyze`. Наследоваться от протокола не требуется. У встроенных анализаторов конструкторы без аргументов; все они возвращают наблюдения со `score=None`, не изменяя сдачу.

| Класс или метод | Вход | Выход |
|---|---|---|
| `Analyzer.analyze(submission, context)` | `Submission` и `AnalysisContext` | По контракту: `AnalysisReport` |
| `LengthAnalyzer().analyze(submission, context)` | Сдача и контекст | Отчёт с количеством непустых строк и ссылками на них |
| `TemplateAnalyzer().analyze(submission, context)` | Сдача и контекст с разрешённым шаблоном | Отчёт с диапазонами точных совпадений строк кода |
| `DeclarationAnalyzer().analyze(submission, context)` | Сдача и контекст | Отчёт о декларации; review_required=True при used=True и verified_by_student=False |
| `MissingExplanationAnalyzer().analyze(submission, context)` | Сдача и контекст | Отчёт об отсутствии пояснения; review_required=True при непустом коде и пустом тексте |
| `nonempty_line_numbers(text)` | Многострочная строка | Кортеж номеров непустых строк с 1 |
| `template_ranges(source_code, template)` | Строка кода и строка шаблона | Кортеж включительных диапазонов совпадений; пустой шаблон даёт () |

Имена для реестра: `length`, `template`, `declaration`, `missing-explanation`. Номера `Evidence` относятся к исходному содержимому, включая пустые строки при нумерации. `template_ranges` сравнивает строки точно, допускает пересекающиеся совпадения и не ищет нечёткое сходство. Анализаторы не определяют авторство и не назначают санкции автоматически.

## Реестр, сервис анализа и сборка приложения

| Класс или метод | Вход | Выход |
|---|---|---|
| `AnalyzerRegistry()` | Без аргументов | Пустой реестр фабрик |
| `registry.register(name, factory)` | Уникальное непустое имя и вызываемая фабрика без аргументов | `None`; фабрика зарегистрирована |
| `registry.create(name)` | Зарегистрированное имя | Экземпляр `Analyzer` с проверенными именем, версией и методом analyze |
| `AnalysisService(repository, registry)` | `SubmissionRepository` и `AnalyzerRegistry` | Сервис анализа принятых сдач |
| `analysis.run(submission_id, analyzer_name, context)` | ID принятой сдачи, имя анализатора и подходящий `AnalysisContext` | Проверенный `AnalysisReport` |
| `Application(repository, submissions, analysis, registry)` | Репозиторий, сервис приёма, сервис анализа и реестр | Объект со связанными компонентами приложения |
| `build_application(*, plugins=False)` | Необязательный именованный флаг загрузки установленных плагинов | Новое `Application` с пустым репозиторием, четырьмя встроенными анализаторами и, при `plugins=True`, внешними анализаторами |

Занятое или пустое имя, невызываемая фабрика, неизвестный анализатор и нарушение его контракта вызывают `AnalysisFailure`. Имя регистрации должно совпадать с `analyzer_id`, версия — быть непустой строкой. `run` отклоняет неизвестную сдачу, контекст другого задания и отчёт другого анализатора; исключения анализатора преобразуются в `AnalysisFailure`.

Новый анализатор подключается через `app.registry.register("custom", CustomAnalyzer)`. Класс должен создавать экземпляры без аргументов и соблюдать контракт `Analyzer`; менять `AnalysisService` не требуется. Установленные пакеты подключаются через `build_application(plugins=True)`.

## Установленные плагины

Модуль `school_lab.plugins` использует `importlib.metadata`. Константа `PLUGIN_GROUP` равна `"school_lab.analyzers"`, `PLUGIN_API_VERSION` — целому числу `1`.

| Класс или функция | Вход | Выход |
|---|---|---|
| `load_plugins(registry)` | `AnalyzerRegistry`, куда нужно добавить установленные плагины | Кортеж зарегистрированных имён, отсортированный по имени; `()` при отсутствии точек входа |
| `ExternalDeclarationAnalyzer()` | Без аргументов; класс из отдельного пакета `declaration_plugin` | Анализатор `external-declaration` версии `1.0` с `plugin_api_version=1` |
| `ExternalDeclarationAnalyzer.analyze(submission, context)` | `Submission` и подходящий `AnalysisContext` | `AnalysisReport` о полноте декларации с `score=None`; необходимость проверки отмечена при недостающих `tool`/`purpose` и `used=True` |

Точка входа должна указывать на вызываемую фабрику без аргументов с атрибутом `plugin_api_version`, равным `1` типа `int`; `True` не подходит. Фабрика возвращает объект с непустыми `analyzer_id`, `analyzer_version` и вызываемым методом `analyze`. `analyzer_id` должен совпадать с именем точки входа. Внешний пакет объявляет её в `pyproject.toml`:

```toml
[project.entry-points."school_lab.analyzers"]
external-declaration = "declaration_plugin:ExternalDeclarationAnalyzer"
```

`load_plugins` вызывает `.load()` точки входа, регистрирует фабрику и создаёт экземпляр для проверки контракта. Ошибки обнаружения, импорта, версии API, создания объекта и регистрации преобразуются в `AnalysisFailure`. Занятые имена не перезаписываются. После ошибки загрузки нельзя продолжать работу с тем же частично заполненным реестром: нужно создать новый. Загрузка выполняет код пакета; плагины должны быть доверенными.

`ExternalDeclarationAnalyzer` проверяет непустые `tool` и `purpose`, если `used=True`. Он не меняет сдачу и не определяет авторство. Для данных, принятых через parser, полнота декларации уже проверена; отчёт дополнительно фиксирует её состояние и демонстрирует расширение анализа отдельным пакетом. Пакет `school-declaration-plugin` версии `1.0.0` устанавливается из `plugins/declaration` и требует `school-lab>=0.5,<2`.

## CLI анализа и загрузка заданий

| Функция | Вход | Выход |
|---|---|---|
| `parsing.load_assignments(path)` | `Path` к UTF-8 JSON со списком заданий | Словарь `dict[str, Assignment]` по assignment_id |
| `create_parser()` | Без аргументов | `ArgumentParser` для import, analyze, compare с token/AST, evaluate и benchmark |
| `analyze_accepted(app, summary, assignments, analyzer_names, config_version)` | Приложение, итог импорта, задания по ID, список имён анализаторов и версия настроек | Словарь со списками reports, analysis_errors и measurements |
| `cli.main(argv=None)` | Аргументы, например `["analyze", "data/submissions.jsonl", "--assignments", "data/assignments.json"]` | Код 0/1/2 и JSON результата в stdout либо ошибки запуска в stderr |
| `examples/analyze_one.py:main()` | Учебные файлы submission.json и assignments.json | `None`; JSON списка двух отчётов length и template выводится в терминал |

`load_assignments` находится в `parsing.py`; прежний импорт `school_lab.cli.load_assignments` сохранён. Функция требует точные поля `assignment_id`, `allowed_template`, `requirements`. ID непустой и не повторяется, шаблон — строка, требования — список непустых строк. Допускаются пустой шаблон и пустой список требований. Неверные JSON/схема вызывают `SubmissionError`, ошибки чтения — `OSError` или `UnicodeError`.

`analyze_accepted` обрабатывает только `summary.accepted`. Каждый анализатор даёт отдельный отчёт; дубликаты не анализируются повторно. При отсутствии задания ошибка содержит `submission_id`, `code`, `message`; при ошибке анализатора — также `analyzer_id`. Ошибка одной проверки не прерывает следующие. Каждый вызов `AnalysisService.run`, успешный или ошибочный, добавляет в `measurements` словарь с `function` и `duration_ms`. Если задание не найдено, вызова и измерения нет. Список создаётся заново при каждом вызове `analyze_accepted`. `cli.main` объединяет результат с accepted, duplicate, errors. Команда `import` не добавляет measurements.

Обязательны путь JSONL и `--assignments`. Без `--analyzer` запускаются length и template; повторяемый параметр задаёт собственный список. `--plugins` разрешает загрузку внешних анализаторов, но не меняет выбор по умолчанию. Для внешнего анализатора нужно передать оба параметра: `--plugins --analyzer external-declaration`. У команды `import` флага `--plugins` нет; её запуск не загружает плагины.

`--config-version` по умолчанию равен `1` и не может быть пустым. Успех даёт 0, ошибки отдельных строк или анализа — 1. Ошибка чтения даёт `source_unavailable`, ошибка схемы заданий, конфигурации или загрузки плагина — `configuration_error`, в обоих случаях код завершения 2. Неверные аргументы обрабатывает `argparse` через `SystemExit(2)`.

## Декоратор измерения времени

| Класс или функция | Вход | Выход |
|---|---|---|
| `Measurement(function, duration_ms)` | Имя функции — str; длительность в миллисекундах — float | Неизменяемое измерение |
| `timed(measurements)` | Список `list[Measurement]` для результатов | Типизированный декоратор синхронной функции |
| `timed(measurements)(function)` | Функция с параметрами `P` и результатом `R` | Обёртка с прежним контрактом `Callable[P, R]` |
| Вызов обёрнутой функции | Аргументы исходной функции | Тот же результат либо исходное исключение; в список добавляется одно измерение |

`ParamSpec` описывает параметры, `TypeVar` — результат. `functools.wraps` сохраняет метаданные и атрибут `__wrapped__`; `inspect.signature` по умолчанию видит сигнатуру исходной функции. При этом сама обёртка принимает `*args` и `**kwargs`. Декоратор не преобразует аргументы и не проверяет их типы во время выполнения.

Длительность считается через `perf_counter`; запись в список находится в `finally`. Глобального списка нет, поэтому вызывающий код определяет срок хранения измерений. Они не входят в `AnalysisReport`, `submission_hash` или `config_hash`. Для генераторов и асинхронных функций декоратор не измеряет выполнение их тела.

## Сквозная проверка

| Функция | Вход | Выход |
|---|---|---|
| `scripts/verify.py:main()` | Без аргументов; файлы `data/submissions.jsonl`, `data/invalid_submissions.jsonl`, `data/assignments.json` и установленный плагин | `None`; файлы `results/reports.json`, `results/verification.json` с отчётами и итогами проверки; сводка также выводится в stdout |

Скрипт импортирует основной файл дважды в один репозиторий, запускает пять анализаторов и отдельно проверяет смешанный файл. Результаты содержат SHA-256 файлов данных, количество отчётов и измерения времени; повторный запуск обновляет файлы. Ошибка основного импорта или анализа, а также нарушение ожидаемого повторного импорта вызывает `RuntimeError`.
