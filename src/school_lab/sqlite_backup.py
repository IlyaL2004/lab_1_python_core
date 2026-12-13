"""Согласованная резервная копия SQLite без перезаписи существующих файлов."""

import sqlite3
from contextlib import closing
from pathlib import Path


def backup_database(source: Path, destination: Path) -> dict:
    """Вход: существующая БД и новый файл; выход: пути проверенной резервной копии.

    Используется SQLite backup API: содержимое WAL тоже входит в снимок.
    Для восстановления передайте резервную копию как source и новый путь БД.
    """
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if not source.is_file():
        raise FileNotFoundError("Исходная база не найдена")
    if source == destination or destination.exists():
        raise FileExistsError("Для копии требуется новый файл")
    if destination in (Path(str(source) + suffix) for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("Копия не может занимать путь служебного файла исходной базы")
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Режим x не позволяет перезаписать файл, созданный другим процессом.
    with destination.open("xb"):
        pass
    try:
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original:
            with closing(sqlite3.connect(destination)) as copied:
                original.backup(copied)
                if copied.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise sqlite3.DatabaseError("Проверка резервной копии не пройдена")
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
    return {"source": str(source), "destination": str(destination), "integrity": "ok"}
