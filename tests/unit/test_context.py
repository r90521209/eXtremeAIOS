"""aios.common.context: run context from the environment, immutable after startup."""

import dataclasses
import inspect
from pathlib import Path

import pytest
import yaml
from aios.common import context
from aios.common.context import ContextError, load_context

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    for var in ("AIOS_TENANT", "AIOS_MODE", "AIOS_RUN_ID", "AIOS_CASE_ID", "AIOS_DATA_DIR"):
        monkeypatch.delenv(var, raising=False)
    context._reset_for_tests()
    yield
    context._reset_for_tests()


def env(**values):
    base = {"AIOS_TENANT": "demo-tw-mfg"}
    base.update(values)
    return {key: value for key, value in base.items() if value is not None}


def test_load_from_environment():
    ctx = load_context(
        {"AIOS_TENANT": "demo-tw-mfg", "AIOS_MODE": "runtime", "AIOS_RUN_ID": "r-1", "AIOS_CASE_ID": "C-9"}
    )
    assert (ctx.tenant, ctx.mode, ctx.run_id, ctx.case_id) == ("demo-tw-mfg", "runtime", "r-1", "C-9")


def test_run_and_case_defaults():
    ctx = load_context({"AIOS_TENANT": "demo-tw-mfg"})
    assert ctx.run_id == "adhoc"
    assert ctx.case_id == "_platform"


def test_defaults_match_hooks_and_mcp_json():
    hooklib = (REPO_ROOT / ".claude" / "hooks" / "aios_hooklib.py").read_text(encoding="utf-8")
    assert 'os.environ.get("AIOS_RUN_ID", "adhoc")' in hooklib
    assert 'os.environ.get("AIOS_CASE_ID", "_platform")' in hooklib
    assert "${AIOS_RUN_ID:-adhoc}" in (REPO_ROOT / ".mcp.json").read_text(encoding="utf-8")


def test_load_context_defaults_to_os_environ(monkeypatch, tmp_path):
    monkeypatch.setenv("AIOS_TENANT", "t-env")
    monkeypatch.setenv("AIOS_MODE", "assurance")
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    ctx = load_context()
    assert (ctx.tenant, ctx.mode, ctx.data_dir) == ("t-env", "assurance", tmp_path / "t-env")


# --- tenant and id formats ----------------------------------------------------------------

BAD_TENANTS = [None, "", "../x", "Demo", "a/b", "-a", "a" * 64, "a\\b", "demo\n", " demo", "a_b"]


@pytest.mark.parametrize("value", BAD_TENANTS)
def test_bad_tenant_fails(value):
    with pytest.raises(ContextError) as info:
        load_context(env(AIOS_TENANT=value))
    message = str(info.value)
    assert "AIOS_TENANT" in message
    assert repr(value) in message
    assert "^[a-z0-9][a-z0-9-]{0,62}$" in message


@pytest.mark.parametrize("value", ["a", "0", "demo-tw-mfg", "a" * 63, "t1"])
def test_good_tenant(value):
    assert load_context({"AIOS_TENANT": value}).tenant == value


BAD_IDS = ["", "../x", "a\\b", "a/b", ".hidden", "-x", "x" * 129, "r 1", "r-1\n", "..", "C:x"]


@pytest.mark.parametrize("var", ["AIOS_RUN_ID", "AIOS_CASE_ID"])
@pytest.mark.parametrize("value", BAD_IDS)
def test_bad_run_or_case_id_fails(var, value):
    with pytest.raises(ContextError) as info:
        load_context(env(**{var: value}))
    message = str(info.value)
    assert var in message
    assert repr(value) in message
    assert "^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$" in message


@pytest.mark.parametrize("var", ["AIOS_RUN_ID", "AIOS_CASE_ID"])
@pytest.mark.parametrize("value", ["r-1", "_platform", "C-9", "01JABC.retry_2", "x" * 128])
def test_good_run_or_case_id(var, value):
    ctx = load_context(env(**{var: value}))
    assert getattr(ctx, var.removeprefix("AIOS_").lower()) == value


# --- mode ---------------------------------------------------------------------------------

BAD_MODES = ["Runtime", "RUNTIME", "Assurance", "", "dev", " runtime", "runtime\n", "build ", "Build"]


@pytest.mark.parametrize("value", BAD_MODES)
def test_bad_mode_fails(value):
    with pytest.raises(ContextError) as info:
        load_context(env(AIOS_MODE=value))
    message = str(info.value)
    assert "AIOS_MODE" in message
    assert repr(value) in message
    for allowed in ("build", "runtime", "assurance"):
        assert allowed in message
    assert "區分大小寫" in message


@pytest.mark.parametrize(
    ("value", "expected"),
    [("build", "build"), ("runtime", "runtime"), ("assurance", "assurance"), (None, "build")],
)
def test_allowed_modes_and_unset(value, expected):
    assert load_context(env(AIOS_MODE=value)).mode == expected


# --- data directory -----------------------------------------------------------------------


def _snapshot(root):
    return sorted(str(path.relative_to(root)) for path in root.rglob("*"))


def test_default_data_dir_is_repo_var(tmp_path):
    var_t1 = REPO_ROOT / "var" / "t1"
    existed = var_t1.exists()
    ctx = load_context({"AIOS_TENANT": "t1"})
    assert ctx.data_dir == REPO_ROOT / "var" / "t1"
    assert var_t1.exists() == existed


def test_data_dir_override(tmp_path):
    before = _snapshot(tmp_path)
    ctx = load_context({"AIOS_TENANT": "t1", "AIOS_DATA_DIR": str(tmp_path)})
    assert ctx.data_dir == tmp_path / "t1"
    assert _snapshot(tmp_path) == before
    assert not (tmp_path / "t1").exists()


@pytest.mark.parametrize("value", ["", "relative/dir", "var", ".", "..\\up"])
def test_data_dir_must_be_absolute(value):
    with pytest.raises(ContextError) as info:
        load_context({"AIOS_TENANT": "t1", "AIOS_DATA_DIR": value})
    assert "AIOS_DATA_DIR" in str(info.value)
    assert repr(value) in str(info.value)


def test_data_root_name_matches_platform_config():
    platform = yaml.safe_load((REPO_ROOT / "config" / "platform.yaml").read_text(encoding="utf-8"))
    assert context.DATA_ROOT_NAME == platform["tenancy"]["data_dir"]
    assert context.REPO_ROOT.resolve() == REPO_ROOT.resolve()


# --- immutability -------------------------------------------------------------------------


def test_get_context_is_read_once(monkeypatch, tmp_path):
    monkeypatch.setenv("AIOS_TENANT", "first")
    monkeypatch.setenv("AIOS_MODE", "runtime")
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    first = context.get_context()
    monkeypatch.setenv("AIOS_TENANT", "second")
    monkeypatch.setenv("AIOS_MODE", "build")
    second = context.get_context()
    assert second == first
    assert second is first
    assert (second.tenant, second.mode) == ("first", "runtime")


def test_get_context_fails_on_bad_environment(monkeypatch):
    monkeypatch.setenv("AIOS_TENANT", "t1")
    monkeypatch.setenv("AIOS_MODE", "Runtime")
    with pytest.raises(ContextError):
        context.get_context()


@pytest.mark.parametrize("field", ["tenant", "mode", "run_id", "case_id", "data_dir"])
def test_context_is_frozen(field):
    ctx = load_context({"AIOS_TENANT": "t1"})
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(ctx, field, "other")


def test_context_has_no_extra_attributes():
    ctx = load_context({"AIOS_TENANT": "t1"})
    with pytest.raises((AttributeError, TypeError)):
        ctx.tenant_override = "x"


def test_no_public_way_to_set_tenant():
    public = [name for name in dir(context) if not name.startswith("_")]
    for name in public:
        lowered = name.lower()
        assert not any(word in lowered for word in ("set", "override", "replace", "switch")), name
        obj = getattr(context, name)
        if inspect.isfunction(obj) and obj.__module__ == context.__name__:
            params = inspect.signature(obj).parameters
            assert not {"tenant", "tenant_id"} & set(params), name


# --- contracts and platform config --------------------------------------------------------


def test_no_tool_accepts_tenant():
    offenders = []
    files = sorted((REPO_ROOT / "contracts").glob("*.tools.yaml"))
    assert files
    for path in files:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        for tool_name, tool in data["tools"].items():
            for key in (tool.get("input") or {}):
                if key in {"tenant_id", "tenant"}:
                    offenders.append(f"{path.name}:{tool_name}.{key}")
    assert offenders == []


def test_platform_config_matches_context_rules():
    platform = yaml.safe_load((REPO_ROOT / "config" / "platform.yaml").read_text(encoding="utf-8"))
    assert set(platform["runtime"]["modes"]) == {"build", "runtime", "assurance"}
    assert set(platform["runtime"]["modes"]) == set(context.MODES)
    assert platform["runtime"]["default_mode"] == "build" == context.DEFAULT_MODE
    assert platform["tenancy"]["tenant_env_var"] == "AIOS_TENANT" == context.TENANT_ENV_VAR
    assert platform["tenancy"]["data_dir"] == context.DATA_ROOT_NAME
