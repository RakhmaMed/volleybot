"""Проверка порядка выпуска без Docker, Fly.io и рабочих томов."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from src import db2

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("config", ["fly.toml", "fly.gay.toml"])
def test_fly_deploy_checks_volume_with_new_validator(
    test_db: db2.DB, tmp_path: Path, config: str
) -> None:
    # Вместо SSH запускаем его команду в локальном sh с тем же потоком tar.
    # Временный каталог не содержит установленного src: если забыть передать
    # часть валидатора, даже исправная БД не пройдёт проверку.
    flyctl = tmp_path / "flyctl"
    flyctl.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        '  ssh) echo "check $4"; exec sh -c "$6" ;;\n'
        '  deploy) echo "deploy $4" ;;\n'
        "  *) exit 2 ;;\n"
        "esac\n"
    )
    flyctl.chmod(0o755)
    (tmp_path / "python").symlink_to(sys.executable)
    env = {"PATH": f"{tmp_path}:{os.defpath}", "VOLLEYBOT_DB_PATH": str(test_db.path)}

    def deploy() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "manage.sh", "fly-deploy", config],
            cwd=ROOT,
            env=env,
            text=True,
            check=False,
            capture_output=True,
            timeout=10,
        )

    ready = deploy()
    assert ready.returncode == 0, ready.stderr
    assert ready.stdout.startswith(f"check {config}\n")
    assert ready.stdout.endswith(f"deploy {config}\n")
    test_db.conn.execute(
        "INSERT INTO poll_templates(name, message, cost) VALUES ('Среда', 'Игра', 150)"
    )
    blocked = deploy()
    assert blocked.returncode == 1
    assert "Среда" in blocked.stderr and "cost_per_game=0" in blocked.stderr
    assert blocked.stdout == f"check {config}\n"


def test_docker_validation_fails_before_stopping_old_container(tmp_path: Path) -> None:
    # Не только запуск новой версии, но и остановка старой недопустимы,
    # если валидатор в только что собранном образе отклонил файл.
    docker = tmp_path / "docker"
    docker.write_text(
        '#!/bin/sh\necho "$*" >> calls\nif [ "$1 $2" = "run --rm" ]; then exit 1; fi\n'
    )
    docker.chmod(0o755)
    result = subprocess.run(
        ["bash", ROOT / "manage.sh", "deploy"],
        cwd=tmp_path,
        env={"PATH": f"{tmp_path}:{os.defpath}"},
        check=False,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 1
    info, build, check = (tmp_path / "calls").read_text().splitlines()
    assert info == "info" and build.startswith("build ")
    assert "dst=/app/data,readonly" in check
    assert check.endswith(
        "volleybot:latest python -m src.db_admin validate /app/data/volleybot.db"
    )
