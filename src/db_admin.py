"""Явная подготовка SQLite вне процесса бота, без настроек Telegram."""

import argparse
import sqlite3
from pathlib import Path

from .db_schema import (
    SCHEMA_VERSION,
    create_database,
    prepare_database,
    validate_database,
)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="Создать новую пустую игровую БД")
    create.add_argument("path", type=Path)
    prepare = commands.add_parser(
        "prepare", help="Перенести игровые данные в новый файл"
    )
    prepare.add_argument("source", type=Path)
    prepare.add_argument("path", type=Path, metavar="destination")
    validate = commands.add_parser(
        "validate", help="Проверить схему, целостность и данные без изменения файла"
    )
    validate.add_argument("path", type=Path)
    args = parser.parse_args(argv)

    try:
        match args.command:
            case "create":
                create_database(args.path)
            case "prepare":
                prepare_database(args.source, args.path)
            case "validate":
                validate_database(args.path)
    except (OSError, sqlite3.Error) as error:
        parser.exit(1, f"Ошибка SQLite: {error}\n")
    print(f"{args.path}: схема VolleyBot v{SCHEMA_VERSION}")


if __name__ == "__main__":
    main()
