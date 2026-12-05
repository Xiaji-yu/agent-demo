"""运行版本指纹：新分发名优先、旧 editable 安装回退、pyproject 兜底。"""

from __future__ import annotations

import importlib.metadata
import tomllib
from pathlib import Path

from agentcore import build_info


def _clear_version_cache():
    build_info._cache.pop("version", None)


def test_project_metadata_and_lock_agree():
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    root_package = next(
        package
        for package in lock["package"]
        if package.get("source") == {"editable": "."}
    )
    assert project["name"] == root_package["name"] == "yunbot"
    assert project["version"] == root_package["version"] == "1.1.0"
    assert "Development Status :: 5 - Production/Stable" in project["classifiers"]


def test_version_prefers_new_distribution(monkeypatch):
    _clear_version_cache()
    seen = []

    def fake_version(name):
        seen.append(name)
        return "1.1.0" if name == "yunbot" else "1.0.11"

    monkeypatch.setattr(importlib.metadata, "version", fake_version)
    assert build_info.version() == "1.1.0"
    assert seen == ["yunbot"]


def test_version_falls_back_to_legacy_distribution(monkeypatch):
    _clear_version_cache()

    def fake_version(name):
        if name == "yunbot":
            raise importlib.metadata.PackageNotFoundError(name)
        return "1.0.11"

    monkeypatch.setattr(importlib.metadata, "version", fake_version)
    assert build_info.version() == "1.0.11"


def test_version_falls_back_to_pyproject(monkeypatch, tmp_path: Path):
    _clear_version_cache()

    def missing(name):
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", missing)
    monkeypatch.setattr(build_info, "_REPO_ROOT", tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "yunbot"\nversion = "1.1.0"\n', encoding="utf-8"
    )
    assert build_info.version() == "1.1.0"
