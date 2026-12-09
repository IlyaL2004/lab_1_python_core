# Проверка ошибок внешнего анализатора

Пакет `school-failing-plugin` версии 1.0.0 устанавливается отдельно от `school-lab`. Он публикует две настоящие точки входа группы `school_lab.analyzers`:

| Имя | Фабрика | Результат `analyze(submission, context)` |
|---|---|---|
| `faulty-permanent` | `PermanentFailureAnalyzer` | `RuntimeError`: постоянная ошибка |
| `faulty-transient` | `TransientFailureAnalyzer` | `ConnectionError`: временная недоступность |

Обе фабрики имеют `plugin_api_version = 1`, создаются без аргументов и проходят проверку реестра. Ошибка возникает при анализе, поэтому наличие пакета не мешает загрузить исправный анализатор. Временная ошибка повторяется при каждом вызове: этот вариант позволяет проверить ограничение числа повторов, а не успешное восстановление после краткого сбоя.

Из корня проекта после установки основного пакета:

```bash
./.venv/Scripts/python.exe -m pip install --no-deps --no-build-isolation --no-index -e ./plugins/failing
./.venv/Scripts/python.exe -X utf8 -m pytest -q -p no:cacheprovider tests/test_failing_plugin.py
```

В обычном запуске подключение установленных плагинов разрешается через `--plugins`. Пакет предназначен для проверок отказов; его анализаторы не оценивают сдачу и не формируют вывод о нарушении.
