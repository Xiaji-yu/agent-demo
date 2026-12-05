"""YunBot 1.1.0 改名兼容：旧备份前缀与旧 PG 容器仍可用。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import yaml

from agentcore.backup import db_backup


def test_compose_uses_explicit_yunbot_project_and_image():
    root = Path(__file__).resolve().parents[1]
    compose = yaml.safe_load((root / "docker-compose.yml").read_text(encoding="utf-8"))
    assert (
        "name" not in compose
    )  # 旧部署靠目录名/显式 COMPOSE_PROJECT_NAME 保留旧数据卷
    assert compose["services"]["bot"]["image"] == "${AGENT_BOT_IMAGE:-yunbot:local}"
    env_example = (root / ".env.example").read_text(encoding="utf-8")
    assert "COMPOSE_PROJECT_NAME=yunbot" in env_example
    assert not list((root / "scripts" / "systemd").glob("agent-demo-*"))
    assert len(list((root / "scripts" / "systemd").glob("yunbot-*"))) == 7


def test_list_backups_includes_new_and_legacy_prefixes(tmp_path):
    for name in (
        "yunbot-2026-12-05.sql.gz",
        "agent-demo-2026-12-04.sql.gz",
        "other-2026-12-03.sql.gz",
    ):
        (tmp_path / name).write_bytes(b"x")
    assert {item["name"] for item in db_backup.list_backups(tmp_path)} == {
        "yunbot-2026-12-05.sql.gz",
        "agent-demo-2026-12-04.sql.gz",
    }


def test_explicit_legacy_or_custom_tag_stays_isolated(tmp_path):
    for name in (
        "yunbot-2026-12-05.sql.gz",
        "agent-demo-2026-12-04.sql.gz",
        "custom-2026-12-03.sql.gz",
    ):
        (tmp_path / name).write_bytes(b"x")
    assert [item["name"] for item in db_backup.list_backups(tmp_path, "custom")] == [
        "custom-2026-12-03.sql.gz"
    ]
    assert [
        item["name"] for item in db_backup.list_backups(tmp_path, "agent-demo")
    ] == ["agent-demo-2026-12-04.sql.gz"]


def test_pg_dump_falls_back_to_legacy_container(monkeypatch):
    monkeypatch.delenv("PG_CONTAINER", raising=False)
    monkeypatch.setattr(
        db_backup.shutil,
        "which",
        lambda name: "/usr/bin/docker" if name == "docker" else None,
    )
    seen = []

    def fake_run(argv, **kwargs):
        seen.append(argv)
        if argv[2] == "yunbot-db-1":
            return SimpleNamespace(returncode=1, stdout="", stderr="missing")
        return SimpleNamespace(returncode=0, stdout="/usr/bin/pg_dump", stderr="")

    monkeypatch.setattr(db_backup.subprocess, "run", fake_run)
    prefix, desc = db_backup.find_pg_dump()
    assert prefix == ["docker", "exec", "-i", "agent-demo-db-1", "pg_dump"]
    assert "agent-demo-db-1" in desc
    assert [argv[2] for argv in seen] == ["yunbot-db-1", "agent-demo-db-1"]
