import pytest

from agentcore.memory.store import InMemoryMemoryStore
from agentcore.personas import PersonaManager
from plugins.qq_agent_adapter.persona_utils import parse_persona_cmd, persona_tokens


@pytest.fixture
def personas_dir(tmp_path):
    (tmp_path / "assistant.md").write_text(
        "---\nname: assistant\ndescription: 默认助手\ndefault: true\n---\n这是助手正文。",
        encoding="utf-8",
    )
    (tmp_path / "fortune_teller.md").write_text(
        "---\nname: fortune_teller\ndescription: 玄学顾问\n---\n这是玄学顾问正文。",
        encoding="utf-8",
    )
    (tmp_path / "broken.md").write_text("没有 frontmatter 的文件", encoding="utf-8")
    (tmp_path / "bad_name.md").write_text(
        "---\nname: bad name!\ndescription: x\n---\nbody", encoding="utf-8"
    )
    return tmp_path


class TestPersonaManager:
    def test_list_and_default(self, personas_dir):
        pm = PersonaManager(personas_dir)
        names = [p.name for p in pm.list()]
        assert "assistant" in names and "fortune_teller" in names
        assert "broken" not in names  # 无 frontmatter 跳过
        assert "bad name!" not in names  # 非法名跳过
        assert pm.default().name == "assistant"

    def test_get(self, personas_dir):
        pm = PersonaManager(personas_dir)
        p = pm.get("fortune_teller")
        assert p is not None and p.body == "这是玄学顾问正文。"
        assert pm.get("../etc/passwd") is None  # 路径穿越防护

    def test_env_dir_override(self, personas_dir, monkeypatch):
        monkeypatch.setenv("PERSONAS_DIR", str(personas_dir))
        pm = PersonaManager("/nonexistent")
        assert pm.get("assistant") is not None  # env 优先于参数


class TestMemoryPersona:
    @pytest.mark.asyncio
    async def test_set_get_persona(self):
        store = InMemoryMemoryStore()
        assert await store.get_user_persona("u1") is None
        await store.set_user_persona("u1", "fortune_teller")
        assert await store.get_user_persona("u1") == "fortune_teller"
        await store.set_user_persona("u1", None)
        assert await store.get_user_persona("u1") is None


class TestPersonaCmdParse:
    def test_view_variants(self):
        for raw in [
            "/persona",
            "/personas",
            "/personas list",
            "/人格 列表",
            "persona ls",
        ]:
            assert parse_persona_cmd(raw) == ("list", None), raw

    def test_reset_variants(self):
        for raw in ["/personas reset", "/人格 清除", "persona 恢复默认"]:
            assert parse_persona_cmd(raw) == ("reset", None), raw

    def test_use_variants(self):
        assert parse_persona_cmd("/personas use yun") == ("use", "yun")
        assert parse_persona_cmd("/人格 使用 yun") == ("use", "yun")
        assert parse_persona_cmd("/personas yun") == ("use", "yun")

    def test_use_missing_name(self):
        assert parse_persona_cmd("/persona use") == ("use", "")

    def test_tokens_strip(self):
        assert persona_tokens("/personas  use  yun ") == ["use", "yun"]

    def test_new_edit_preserves_multiline_body(self):
        """M6（REVIEW-63f9444..858afcc）：new/edit 正文必须保留原始换行。

        旧实现按空白 token 化再 join——多行 markdown 人格被压成单行落盘，
        两段确认钉住的就是损坏文本（web 面无此问题，双通道不一致）。
        """
        raw = "/persona new mp 你是运维助手：\n- 简洁\n- 危险操作先确认"
        action, rest = parse_persona_cmd(raw)
        assert action == "new"
        name, body = (rest or "").split(" ", 1)
        assert name == "mp"
        assert body == "你是运维助手：\n- 简洁\n- 危险操作先确认", (
            "正文换行必须原样保留（admin 侧 split(None, 1) 取回）"
        )
        # 中文命令词与 edit 同样成立
        action2, rest2 = parse_persona_cmd("/人格 编辑 mp 第一行\n第二行")
        assert action2 == "edit"
        assert (rest2 or "").split(" ", 1)[1] == "第一行\n第二行"
        # 无正文（只有名字）仍返回名字，上层给「正文太短」提示
        assert parse_persona_cmd("/persona new mp") == ("new", "mp")
        # 裸 new（无名字无正文）保持旧行为：上层给用法提示
        assert parse_persona_cmd("/persona new") == ("new", None)

    def test_qq_persona_edit_has_pre_save_backup_guard(self):
        """M7（REVIEW-63f9444..858afcc）源码护栏：QQ 通道 edit 落盘前必须留改前备份。

        admin.py 的 persona confirm 分支跑在 NoneBot 事件流里、无现成测试
        夹具，退而以源码护栏钉住关键顺序：persona_backup_path 必须先于
        manager.save 出现（旧实现直接覆盖且回执谎称「备份见审计记录」——
        审计里只有 body_len）。web 侧同一套助手的行为级测试见 test_web.py。
        """
        from pathlib import Path

        src = (
            Path(__file__).resolve().parents[1]
            / "plugins"
            / "qq_agent_adapter"
            / "admin.py"
        ).read_text(encoding="utf-8")
        start = src.index('action == "confirm"')
        block = src[start : src.index('action == "use"', start)]
        assert "persona_backup_path(" in block, "edit 落盘前必须生成改前备份"
        assert "atomic_copy_0600(" in block, "备份必须 0600 落盘（防 0644 窗口）"
        assert block.index("persona_backup_path(") < block.index("manager.save("), (
            "改前备份必须发生在 manager.save 覆盖之前"
        )
        assert "同名旧文件被覆盖前的审计记录" not in src, "不得再谎称「备份见审计记录」"


class TestPersonaDefaultEnv:
    """PERSONAS_DEFAULT：本地覆盖默认人格（写在本机 .env，不入库）。

    变异锚点：去掉 env 优先分支 → env 用例红；去掉不存在时的回退 → 回退用例红。
    """

    def test_env_overrides_md_default(self, personas_dir, monkeypatch):
        monkeypatch.setenv("PERSONAS_DEFAULT", "fortune_teller")
        pm = PersonaManager(personas_dir)
        assert pm.default().name == "fortune_teller"

    def test_env_unknown_falls_back_to_md_default(self, personas_dir, monkeypatch):
        monkeypatch.setenv("PERSONAS_DEFAULT", "gone")
        pm = PersonaManager(personas_dir)
        assert pm.default().name == "assistant"  # md default: true

    def test_blank_env_falls_back_to_md_default(self, personas_dir, monkeypatch):
        for raw in ("", "   "):
            monkeypatch.setenv("PERSONAS_DEFAULT", raw)
            pm = PersonaManager(personas_dir)
            assert pm.default().name == "assistant"


class TestRefresh:
    def test_refresh_discovers_new_file(self, personas_dir):
        pm = PersonaManager(personas_dir)
        assert pm.get("newbie") is None
        (personas_dir / "newbie.md").write_text(
            "---\nname: newbie\ndescription: x\n---\nbody", encoding="utf-8"
        )
        pm.refresh()
        assert pm.get("newbie") is not None


class TestScanWarningNoise:
    """L18（REVIEW-2ed7c63..1b16fa7）：坏人格文件的告警不得每 2 秒刷一次。

    ``_scan`` 被 ``_ensure_loaded`` 按 TTL 反复重跑，一个坏文件会把同一条
    WARNING 无限重复，把真正的告警埋掉。按故障 key 去重；``refresh()`` 是显式
    重读，应重新报告一次（否则一次静默就永远静默）。
    """

    def _bad_dir(self, tmp_path):
        (tmp_path / "bad name!.md").write_text(
            "---\nname: bad name!\n---\nbody", encoding="utf-8"
        )
        (tmp_path / "good.md").write_text(
            "---\nname: good\ndefault: true\n---\nbody", encoding="utf-8"
        )
        return tmp_path

    def test_repeated_scans_warn_once(self, tmp_path, caplog):
        import logging as _logging

        from agentcore.personas import PersonaManager

        pm = PersonaManager(self._bad_dir(tmp_path))
        with caplog.at_level(_logging.WARNING, logger="agentcore.personas.manager"):
            for _ in range(6):
                pm.list()
        assert caplog.text.count("invalid") == 1, caplog.text

    def test_refresh_reports_again(self, tmp_path, caplog):
        import logging as _logging

        from agentcore.personas import PersonaManager

        pm = PersonaManager(self._bad_dir(tmp_path))
        with caplog.at_level(_logging.WARNING, logger="agentcore.personas.manager"):
            pm.list()
            pm.refresh()
        assert caplog.text.count("invalid") == 2, caplog.text

    def test_new_problem_still_reported(self, tmp_path, caplog):
        """去重不能把新故障一起吞了（key 含文件名）。"""
        import logging as _logging

        from agentcore.personas import PersonaManager

        pm = PersonaManager(self._bad_dir(tmp_path))
        with caplog.at_level(_logging.WARNING, logger="agentcore.personas.manager"):
            pm.list()
            (tmp_path / "another bad!.md").write_text(
                "---\nname: another bad!\n---\nbody", encoding="utf-8"
            )
            pm.refresh()
        assert "bad name!" in caplog.text
        assert "another bad!" in caplog.text

    def test_default_env_missing_warns_once(self, tmp_path, monkeypatch, caplog):
        import logging as _logging

        from agentcore.personas import PersonaManager

        monkeypatch.setenv("PERSONAS_DEFAULT", "nope")
        pm = PersonaManager(self._bad_dir(tmp_path))
        with caplog.at_level(_logging.WARNING, logger="agentcore.personas.manager"):
            for _ in range(5):
                pm.default()
        assert caplog.text.count("PERSONAS_DEFAULT") == 1, caplog.text


class TestPersonasDirEnvEdgeCases:
    """补充：autouse fixture 会删除 PERSONAS_DIR，但本文件的用例显式覆盖两条分支，
    确保该配置读取路径不会「永不执行」而被静默回归。"""

    def test_blank_env_falls_back_to_arg(self, personas_dir, monkeypatch):
        # 空白值等同于未设置 → 回落到构造参数
        monkeypatch.setenv("PERSONAS_DIR", "   ")
        pm = PersonaManager(personas_dir)
        assert pm.get("assistant") is not None

    def test_env_overrides_arg(self, personas_dir, monkeypatch):
        monkeypatch.setenv("PERSONAS_DIR", str(personas_dir))
        pm = PersonaManager("/definitely/not/exist")
        assert [p.name for p in pm.list()]  # env 生效，参数被忽略

    def test_missing_env_dir_yields_empty_not_crash(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PERSONAS_DIR", str(tmp_path / "nope"))
        pm = PersonaManager(tmp_path / "nope")
        assert pm.list() == []


class TestPersonaSaveDelete:
    """save/delete：web 导入/删除人格的落盘层。

    变异锚点：去掉 _NAME_RE 校验、去掉 refresh、去掉大小上限，都必须有用例红。
    """

    def test_save_creates_file_with_frontmatter(self, tmp_path):
        pm = PersonaManager(tmp_path)
        p = pm.save("tester", description="测试人格", body="第一行\n第二行")
        path = tmp_path / "tester.md"
        assert path.is_file()
        # round-trip：写出去的文件要能被 _scan 原样读回
        assert p.name == "tester" and p.description == "测试人格"
        assert p.body == "第一行\n第二行" and p.default is False
        text = path.read_text(encoding="utf-8")
        assert text.startswith("---\n") and "name: tester" in text
        assert "默认助手" not in text  # 不夹带其它 persona 的内容
        # 0600：persona 内容等同配置，不给同机其它用户读
        assert path.stat().st_mode & 0o777 == 0o600

    def test_save_overwrites_without_manual_refresh(self, personas_dir):
        pm = PersonaManager(personas_dir)
        assert pm.get("assistant").body == "这是助手正文。"
        pm.list()  # 建立扫描缓存（TTL 2s 内不会自动重扫）
        pm.save("assistant", body="新正文")
        # save 内部必须 refresh：否则缓存里的旧 body 会一直serving到 TTL 过期
        assert pm.get("assistant").body == "新正文"

    def test_save_rejects_invalid_name(self, tmp_path):
        pm = PersonaManager(tmp_path)
        for bad in ["../evil", "bad name", "a/b", "", "..", "中文名"]:
            with pytest.raises(ValueError):
                pm.save(bad, body="x")
        assert list(tmp_path.glob("*.md")) == []  # 一个文件都不许落

    def test_save_rejects_oversized(self, tmp_path):
        pm = PersonaManager(tmp_path)
        with pytest.raises(ValueError):
            pm.save("big", body="x" * 20001)  # body 每轮进 prompt，封顶 20000
        pm.save("edge", body="x" * 20000)  # 边界值必须放行
        with pytest.raises(ValueError):
            pm.save("wordy", description="x" * 501)  # description 封顶 500
        pm.save("desc_edge", description="x" * 500)
        assert pm.get("edge") is not None and pm.get("desc_edge") is not None

    def test_save_default_does_not_touch_other_files(self, personas_dir):
        pm = PersonaManager(personas_dir)
        pm.save("mine", body="我的人格", default=True)
        # 多 default 保持既有语义：默认 = 名称排序第一个，不动别人文件
        assert pm.get("assistant").default is True
        assert pm.default().name == "assistant"

    def test_save_leaves_no_tmp_and_creates_dir(self, tmp_path):
        target = tmp_path / "fresh" / "deeper"
        pm = PersonaManager(target)
        pm.save("hello", body="hi")
        assert (target / "hello.md").is_file()  # 目录不存在时自建
        assert list(target.glob(".*tmp*")) == []  # 原子替换不残留临时文件

    def test_save_unicode_roundtrip(self, tmp_path):
        pm = PersonaManager(tmp_path)
        pm.save("yun", description="云端助手", body="你是温柔的知识伙伴。")
        text = (tmp_path / "yun.md").read_text(encoding="utf-8")
        assert "description: 云端助手" in text  # allow_unicode：不写 \u 转义
        assert pm.get("yun").body == "你是温柔的知识伙伴。"

    def test_delete_removes_and_reports_missing(self, personas_dir):
        pm = PersonaManager(personas_dir)
        pm.save("mine", body="x")
        assert pm.delete("mine") is True
        assert pm.get("mine") is None
        assert not (personas_dir / "mine.md").exists()
        assert pm.delete("mine") is False  # 已删除：False 不抛
        assert pm.delete("never_existed") is False

    def test_delete_rejects_invalid_name(self, personas_dir):
        pm = PersonaManager(personas_dir)
        for bad in ["../assistant", "bad name", "", ".."]:
            with pytest.raises(ValueError):
                pm.delete(bad)
        # 关键：拒绝的是"删掉目录外文件"这条路，原文件必须完好
        assert pm.get("assistant") is not None


class TestSeedRuntimeDir:
    """首启播种 = 人格落点迁移的真正升级保障（2026-11-03）。

    PR #17 曾带一个 ``agentcore/migrate_layout.py``（把 ``data/workspace/personas``
    复制到 ``data/personas``），合并前已删除：那个布局 main 从未存在——人格的旧落点是
    **包内目录**（``02fe6a3`` 之前 ``DEFAULT_PERSONAS_DIR = Path(__file__).parent``，
    老用户自己加的人格就躺在 ``agentcore/personas/*.md`` 里），而且模块没有任何调用点。
    真正覆盖升级路径的是这里：包内 md 在 ``data/personas`` 缺失时会被补过去。
    """

    def _fake_package(self, tmp_path):
        pkg = tmp_path / "pkg"
        pkg.mkdir()
        (pkg / "yun.md").write_text(
            "---\nname: yun\ndefault: true\n---\n云崽正文", encoding="utf-8"
        )
        (pkg / "mine.md").write_text(
            "---\nname: mine\n---\n老用户自己加的人格", encoding="utf-8"
        )
        return pkg

    def test_missing_md_are_seeded(self, tmp_path, monkeypatch):
        from agentcore.personas import manager as mgr

        monkeypatch.setattr(mgr, "TEMPLATES_DIR", self._fake_package(tmp_path))
        runtime = tmp_path / "data" / "personas"
        copied = mgr._seed_runtime_dir(runtime)
        # 包内每个人格（含老用户自己加的）都要落到运行时目录，否则升级即"人格消失"
        assert sorted(copied) == ["mine.md", "yun.md"]
        assert "老用户自己加的人格" in (runtime / "mine.md").read_text(encoding="utf-8")

    def test_existing_file_is_never_overwritten(self, tmp_path, monkeypatch):
        from agentcore.personas import manager as mgr

        monkeypatch.setattr(mgr, "TEMPLATES_DIR", self._fake_package(tmp_path))
        runtime = tmp_path / "data" / "personas"
        runtime.mkdir(parents=True)
        (runtime / "yun.md").write_text("我在 web 里改过的版本", encoding="utf-8")
        copied = mgr._seed_runtime_dir(runtime)
        assert copied == ["mine.md"]  # 只补缺的，不覆盖用户在运行期改过的
        assert (runtime / "yun.md").read_text(
            encoding="utf-8"
        ) == "我在 web 里改过的版本"

    def test_seeded_file_is_0600(self, tmp_path, monkeypatch):
        import os
        import stat

        from agentcore.personas import manager as mgr

        monkeypatch.setattr(mgr, "TEMPLATES_DIR", self._fake_package(tmp_path))
        runtime = tmp_path / "data" / "personas"
        mgr._seed_runtime_dir(runtime)
        if os.name != "posix":
            pytest.skip("权限位是 POSIX 专属（Windows 上无意义）")
        assert stat.S_IMODE((runtime / "yun.md").stat().st_mode) == 0o600

    def test_seed_target_is_0600_before_replace(self, tmp_path, monkeypatch):
        import os
        import stat

        from agentcore.personas import manager as mgr

        monkeypatch.setattr(mgr, "TEMPLATES_DIR", self._fake_package(tmp_path))
        runtime = tmp_path / "data" / "personas"
        seen: list[int] = []
        real_replace = mgr.os.replace

        def spy_replace(src, dst):
            seen.append(stat.S_IMODE(os.stat(src).st_mode))
            return real_replace(src, dst)

        monkeypatch.setattr(mgr.os, "replace", spy_replace)
        mgr._seed_runtime_dir(runtime)
        if os.name != "posix":
            pytest.skip("权限位是 POSIX 专属（Windows 上无意义）")
        assert seen and all(mode == 0o600 for mode in seen)

    def test_load_manager_seeds_personas_dir(self, tmp_path, monkeypatch):
        from agentcore.personas import manager as mgr

        pkg = self._fake_package(tmp_path)
        default = tmp_path / "default"
        custom = tmp_path / "custom"
        monkeypatch.setattr(mgr, "TEMPLATES_DIR", pkg)
        monkeypatch.setattr(mgr, "DEFAULT_PERSONAS_DIR", default)
        monkeypatch.setenv("PERSONAS_DIR", str(custom))
        pm = mgr.load_manager()
        assert pm.dir == custom.resolve()
        assert sorted(p.name for p in pm.list()) == ["mine", "yun"]
        assert not default.exists()

    def test_seed_respects_tombstone(self, tmp_path, monkeypatch):
        from agentcore.personas import manager as mgr

        monkeypatch.setattr(mgr, "TEMPLATES_DIR", self._fake_package(tmp_path))
        runtime = tmp_path / "data" / "personas"
        runtime.mkdir(parents=True)
        mgr._write_tombstones(runtime, {"mine.md"})
        copied = mgr._seed_runtime_dir(runtime)
        assert copied == ["yun.md"]
        assert not (runtime / "mine.md").exists()

    def test_delete_persists_across_reseed(self, tmp_path, monkeypatch):
        from agentcore.personas import manager as mgr

        monkeypatch.setattr(mgr, "TEMPLATES_DIR", self._fake_package(tmp_path))
        runtime = tmp_path / "data" / "personas"
        mgr._seed_runtime_dir(runtime)
        pm = mgr.PersonaManager(runtime)
        assert pm.delete("mine") is True
        mgr._seed_runtime_dir(runtime)
        assert not (runtime / "mine.md").exists()
        assert pm.get("mine") is None

    def test_save_clears_tombstone(self, tmp_path, monkeypatch):
        from agentcore.personas import manager as mgr

        monkeypatch.setattr(mgr, "TEMPLATES_DIR", self._fake_package(tmp_path))
        runtime = tmp_path / "data" / "personas"
        runtime.mkdir(parents=True)
        mgr._write_tombstones(runtime, {"mine.md"})
        pm = mgr.PersonaManager(runtime)
        pm.save("mine", "重新添加", "正文")
        assert "mine.md" not in mgr._read_tombstones(runtime)
        assert pm.get("mine") is not None

    def test_load_manager_degrades_when_seed_fails(self, monkeypatch, caplog):
        from agentcore.personas import manager as mgr

        def boom(_dir):
            raise PermissionError("read-only")

        monkeypatch.setattr(mgr, "_seed_runtime_dir", boom)
        pm = mgr.load_manager()
        assert isinstance(pm, mgr.PersonaManager)
        assert "personas 播种失败" in caplog.text


class TestStartupWiring:
    """2026-11-17 事故回归：装配处曾用裸 ``PersonaManager()``（不播种）。

    生产 ``data/personas`` 目录不存在时它扫到空 → 所有人格静默丢失、逐轮回退
    默认（自 11-03 起 superuser 私聊与 5 个群的 yun/DeepSeek 全部 fallback）。
    ``load_manager()`` 的首启播种才是兜底，装配必须走它——与 2026-09-30
    ``/reboot`` 漏接线同型（静态断言锁接线，见 test_reboot.py 的先例）。
    """

    def test_plugin_wiring_uses_load_manager(self):
        import ast
        from pathlib import Path

        import plugins.qq_agent_adapter as pkg

        tree = ast.parse(Path(pkg.__file__).read_text(encoding="utf-8"))
        assigns = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and any(
                isinstance(t, ast.Name) and t.id == "persona_manager"
                for t in node.targets
            )
        ]
        assert len(assigns) == 1, "persona_manager 必须且只能赋值一次"
        value = assigns[0].value
        assert isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
        assert value.func.id == "load_manager", (
            "装配处必须走 load_manager()（带首启播种）；裸 PersonaManager() 在"
            " data/personas 缺失时扫空目录，所有人格静默回退默认"
        )
