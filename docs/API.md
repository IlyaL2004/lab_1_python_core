# Входные и выходные данные

Первый этап ЛР4 добавляет надёжное выполнение к существующим интерфейсам ЛР1–3. Их полное описание сохранено в [lab3/API.md](lab3/API.md). `Submission`, `AnalysisContext`, `AnalysisReport` и `AnalysisJob` имеют прежние форматы. Версия пакета — 1.2.0; `Submission.schema_version` — 1.

## Политика повторов и ошибки

| Класс или функция | Вход | Выход |
|---|---|---|
| `RetryPolicy(...)` | `max_attempts`: положительный int; `base_delay_seconds`, `max_delay_seconds`, `jitter_seconds`: конечные неотрицательные числа | Неизменяемая политика; неверные значения вызывают `ValueError` |
| `RetryPolicy.to_dict()` | Текущая политика | Новый словарь четырёх параметров |
| `RetryPolicy.delay(attempt_no, random_value)` | Номер завершившегося исполнения от 1; случайное число в [0, 1] | Задержка в секундах с backoff/jitter, не превышающая `max_delay_seconds` |
| `Failure(code, transient, message)` | Безопасный код, bool временности и пояснение | Неизменяемое описание ошибки |
| `classify_failure(error)` | Исключение анализа | `Failure`, выбранная по типу исключения |
| `RemoteAnalysisError(code, analyzer_version="unknown")` | Код из дочернего процесса и версия | Исключение с безопасной `failure` и `analyzer_version` |

Политика по умолчанию: три исполнения, начальная задержка 0,05 с, предел 1 с, jitter 0. Начальная задержка не может превышать предел. `max_attempts=3` означает первое исполнение и не более двух повторов.

`timeout` и `dependency_unavailable` временные. `invalid_source`, `invalid_submission`, `invalid_report`, `configuration_error`, `adapter_error` постоянные. Упаковка `AnalysisFailure` разворачивается только по явным `__cause__`: временная причина сохраняет свою категорию; циклы, неявный `__context__` и постоянные причины не допускают бесконечного обхода и не включают повтор по содержимому текста.

## Исполнитель и адаптер

| Класс или метод | Вход | Выход |
|---|---|---|
| `ReliableProcessAdapter()` | Без аргументов | Адаптер синхронного анализа в дочернем процессе `spawn` |
| `await adapter.run(submission, analyzer_id, context, options)` | Прежняя сдача, имя анализатора, контекст и `JobOptions` | `AnalysisReport` либо типизированная ошибка; процесс освобождается также при отмене |
| `adapter.version_for(submission_id, analyzer_id)` | ID сдачи и имя анализатора | Полученная версия анализатора либо `"unknown"` |
| `ReliableExecutor(repository, adapter=None, ...)` | `ReliableRepository`; необязательный адаптер; политика, seed и лимиты | Исполнитель с async-контекстом; работники запускаются при входе |
| `await executor.submit(submission_id, analyzer_id, context, idempotency_key, options, correlation_id=None)` | Запрос анализа и необязательный безопасный correlation ID | Новый либо прежний `AnalysisJob`; результат ещё не обязан быть готов |
| `await executor.join()` | Без аргументов | `None` после очереди либо ошибка хранилища |
| `await executor.cancel(job_id)` | ID задания | Сохранённый терминальный `AnalysisJob`; процесс освобождается до возврата |
| `await executor.close()` | Без аргументов | `None` после остановки работников и очистки процессов |
| `executor.active_count`, `pending_count`, `peak_running` | Чтение свойств | Текущее число активных/ожидающих и максимум активных анализаторов |

Дополнительные аргументы конструктора: `policy=RetryPolicy()`, `seed=42`, `concurrency_limit=3`, `queue_limit=20`, `sleep=asyncio.sleep`, `random_factory=random.Random`. Подстановка сна и генератора нужна для управляемых тестов. Идентичные seed, ключ и номер исполнения дают ту же добавку jitter независимо от порядка работников.

`submit()` не ждёт анализа. Переполнение очереди вызывает `JobError("queue_full", ...)` до создания нового job. Старый ключ не создаёт ещё одно исполнение; изменение смысловой нагрузки под этим ключом вызывает `conflict`. Во время backoff job остаётся `running`; отмена прекращает ожидание без нового исполнения. Автоматического восстановления после остановки владельца в этом этапе нет.

Адаптер проверяет синтаксис Python через `ast.parse`, а саму программу сдачи не запускает. Python-вывод и warnings плагина подавляются; необработанное сообщение исключения не передаётся в родительский процесс. Это не песочница для недоверенного Python-плагина.

## SQLite-журнал

`ReliableRepository(path)` расширяет `SQLiteJobRepository`, использует его `with`/`close()` и прежние методы сдач и jobs. Вход конструктора — путь SQLite; выход — открытый репозиторий с дополнительными таблицами. Схема описана в [DATA_MODEL.md](DATA_MODEL.md).

| Метод | Вход | Выход |
|---|---|---|
| `create_reliable_job(submission_id, analyzer_id, context, key, options, policy, correlation_id)` | Запрос анализа, JSON-политика и correlation ID | `(AnalysisJob, created: bool)`; job и регистрация сохраняются атомарно |
| `register_job(job_id, policy, correlation_id)` | Существующий job и настройки | `None`; повтор равных настроек безопасен, другие настройки дают конфликт |
| `get_policy(job_id)` | ID задания | Новый словарь с `policy` и `correlation_id` либо `None` |
| `list_reliable_jobs()` | Без аргументов | Список зарегистрированных jobs в порядке постановки |
| `begin_attempt(job_id, analyzer_version)` | ID зарегистрированного `running` job и версия | Словарь новой записи исполнения `running` |
| `set_attempt_version(job_id, attempt_no, version)` | ID, номер и версия анализатора | `None`; версия активного исполнения уточняется |
| `list_attempts(job_id)` | ID задания | Список словарей исполнений по номеру |
| `finish_attempt(job_id, attempt_no, status, error_code, duration_ms, ...)` | Неуспешный статус, код, длительность; необязательные задержка и версия | `None`; исполнение и событие сохраняются одной транзакцией |
| `save_result(job_id, attempt_no, report, duration_ms)` | ID, номер исполнения, отчёт и длительность | Канонический `AnalysisReport`; равный повтор возвращает прежний отчёт |
| `acknowledge(job_id)` | ID успешного задания с отчётом | `None`; идемпотентный ACK и событие |
| `is_acknowledged(job_id)` | ID задания | `bool`: подтверждён ли результат |
| `finish(job_id, status, error_code, error_message)` | `failed`/`cancelled`, код и непустое пояснение | Терминальный `AnalysisJob`; событие хранит только разрешённый код |
| `list_events()` | Без аргументов | Список событий с семью публичными полями |
| `diagnostics()` | Без аргументов | Словарь статусов, длительностей, повторов, завершённых ID и проблемных событий |

`policy` содержит параметры `RetryPolicy` и seed. `correlation_id` — строка из 1–128 символов `[A-Za-z0-9_.:-]`. При повторе известного ключа используются исходные настройки. Длительности и задержки конечные и неотрицательные. В `finish()` репозиторий принимает непустой `error_message` вызывающего кода; надёжный исполнитель передаёт фиксированное безопасное описание. Произвольный текст прямого вызова репозиторий сам не обезличивает, но в события попадает только код.

Запись успеха проверяет прежний контракт отчёта и соответствие job. Отчёт, успешное исполнение, событие и статус сохраняются атомарно. Семантическое сравнение повторного результата исключает только `report_id` и `created_at`: одинаковое содержимое сохраняет прежние ID/дату, другое вызывает `JobError("conflict", ...)`. Для нового результата нужен `running` job с активной попыткой.

`list_events()` возвращает `correlation_id`, `job_id`, `attempt_no`, `status`, `duration_ms`, `error_code`, `analyzer_version`. До получения версии допустимо `unknown`. `duration_ms` относится к отдельному исполнению и не включает очередь/backoff. `diagnostics()` суммирует эти длительности, но не измеряет полное wall time CLI. Чтение истории выполняется в память.

## CLI первого этапа

| Команда или функция | Вход | Выход |
|---|---|---|
| `run --db PATH --assignments PATH --batch PATH [--config PATH] [--plugins]` | База с принятыми сдачами, задания, пакет и настройки | JSON `jobs`, `rejected`, `peak_running`, `diagnostics`; код 0/1/2 |
| `run --db PATH --assignments PATH --submission ID --idempotency-key KEY [--analyzer NAME]` | Один запрос по существующей сдаче | Тот же формат результата |
| `load_settings(path)` | Необязательный путь JSON-конфигурации | Словарь `policy`, `seed`, `concurrency_limit`, `queue_limit` |
| `await reliability_cli.execute(args, repository)` | Аргументы `run` и открытый репозиторий | Словарь итогов после исполнения и очистки ресурсов |
| `run_reliability_command(args)` | Разобранные аргументы | Код завершения и JSON stdout либо безопасный код ошибки stderr |
| `scripts/build_lab4_data.py` | Без аргументов | Перезаписанные входные файлы `data/lab4` |
| `scripts/verify_lab4_stage1.py` | Установленные пакеты; `--output`: папка протокола, по умолчанию `results/lab4/stage1` | `verification.json` в выбранной папке и сводка проверки |

`run` использует формат пакета ЛР3: обязательные `submission_id`, `analyzer_id`, `idempotency_key`; необязательные `config_version`, `timeout_seconds`, `behavior`, `delay_seconds`, `cpu_iterations`. Настройки записи имеют приоритет над аргументами запуска. `--plugins` разрешает установленный внешний пакет. `--batch` не совмещается с одиночными ID и `--analyzer`.

Сохраняются параметры `--timeout`, `--behavior`, `--delay`, `--cpu-iterations`, `--config-version`. Ограничения очереди и повторов читаются из `--config`; неизвестные поля отклоняются. `seed` должен быть int, оба лимита — положительными int. Код 0 означает успех всех jobs; 1 — отказы отдельных запросов или jobs; 2 — ошибку запуска, конфигурации либо хранилища.

Чтение результата выполняют прежние `status` и `report`, приём сдач — прежний `submit`. `analyze --db` отклоняется, если в БД остались незавершённые задания надёжного режима, чтобы не изменить их журнал. Команд восстановления, ручных решений и резервных копий в этом этапе пока нет.

## Ошибающийся плагин

Пакет `school-failing-plugin` версии 1.0.0 объявляет два entry point группы `school_lab.analyzers`. Фабрики используют прежний контракт `plugin_api_version = 1`. Основной загрузчик ЛР1 остаётся общим; работа с плагином включается только через `--plugins` или `JobOptions(plugins=True)`.

| Класс | Вход анализа | Выход |
|---|---|---|
| `PermanentFailureAnalyzer` | `Submission`, `AnalysisContext` | Управляемый `RuntimeError`, классифицируемый как permanent |
| `TransientFailureAnalyzer` | `Submission`, `AnalysisContext` | Управляемый `ConnectionError`, классифицируемый как transient |

Плагин демонстрирует сбои без обращения к сети и не изменяет входную сдачу. Это учебная зависимость для смешанного пакета и контрактных тестов.
