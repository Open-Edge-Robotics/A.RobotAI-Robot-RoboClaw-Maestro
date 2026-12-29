import pytest

from robo_claw_maestro.config import Settings

pytestmark = pytest.mark.unit


def test_settings_parse_static_robots(monkeypatch):
    monkeypatch.setenv(
        "MAESTRO_ROBOTS_JSON",
        '[{"robot_id":"r1","endpoint":"127.0.0.1:50051"}]',
    )
    monkeypatch.setenv("MAESTRO_PORT", "9000")

    settings = Settings.from_env()

    assert settings.port == 9000
    assert settings.robots[0]["robot_id"] == "r1"


def test_settings_parse_azure_openai_provider(monkeypatch):
    monkeypatch.setenv("MAESTRO_LLM_PROVIDER", "azureopenai")
    monkeypatch.setenv("MAESTRO_LLM_MODEL", "maestro-deployment")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.openai.azure.com")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "secret")

    settings = Settings.from_env()

    assert settings.llm_provider == "azure_openai"
    assert settings.llm_model == "maestro-deployment"
    assert settings.azure_openai_api_version == "2024-10-21"


def test_legacy_ollama_model_enables_ollama_provider(monkeypatch):
    monkeypatch.delenv("MAESTRO_LLM_PROVIDER", raising=False)
    monkeypatch.setenv("MAESTRO_OLLAMA_MODEL", "qwen3")

    settings = Settings.from_env()

    assert settings.llm_provider == "ollama"
    assert settings.llm_model == "qwen3"


def test_settings_reject_provider_without_model(monkeypatch):
    monkeypatch.setenv("MAESTRO_LLM_PROVIDER", "openai")
    monkeypatch.delenv("MAESTRO_LLM_MODEL", raising=False)
    monkeypatch.delenv("MAESTRO_OLLAMA_MODEL", raising=False)

    with pytest.raises(ValueError, match="MAESTRO_LLM_MODEL"):
        Settings.from_env()


def test_settings_reject_invalid_robot_json(monkeypatch):
    monkeypatch.setenv("MAESTRO_ROBOTS_JSON", "not-json")

    with pytest.raises(ValueError, match="valid JSON"):
        Settings.from_env()


def test_settings_plan_max_tasks_is_configurable_and_bounded(monkeypatch):
    assert Settings.from_env().plan_max_tasks == 100
    monkeypatch.setenv("MAESTRO_PLAN_MAX_TASKS", "250")
    assert Settings.from_env().plan_max_tasks == 250
    monkeypatch.setenv("MAESTRO_PLAN_MAX_TASKS", "0")
    with pytest.raises(ValueError, match="MAESTRO_PLAN_MAX_TASKS"):
        Settings.from_env()


def test_fault_injection_is_disabled_unless_plan_path_is_set(monkeypatch):
    monkeypatch.delenv("MAESTRO_FAULT_PLAN_PATH", raising=False)
    assert Settings.from_env().fault_plan_path == ""
    monkeypatch.setenv("MAESTRO_FAULT_PLAN_PATH", " experiments/plan.json ")
    assert Settings.from_env().fault_plan_path == "experiments/plan.json"


def test_deadline_settings_from_env(monkeypatch):
    import pytest

    from robo_claw_maestro.config import Settings

    monkeypatch.setenv("MAESTRO_DEADLINE_MARGIN_SEC", "7")
    monkeypatch.setenv("MAESTRO_DEADLINE_DURATION_QUANTILE", "0.9")
    monkeypatch.setenv("MAESTRO_SKILL_DURATIONS_JSON", '{"*|clear_table": 15}')
    settings = Settings.from_env()
    assert settings.deadline_margin_sec == 7.0
    assert settings.deadline_duration_quantile == 0.9
    assert settings.deadline_check_timeout_sec == 4.0
    assert settings.skill_durations_json == '{"*|clear_table": 15}'
    monkeypatch.setenv("MAESTRO_DEADLINE_DURATION_QUANTILE", "1.5")
    with pytest.raises(ValueError):
        Settings.from_env()
    monkeypatch.setenv("MAESTRO_DEADLINE_DURATION_QUANTILE", "0.9")
    monkeypatch.setenv("MAESTRO_SKILL_DURATIONS_JSON", "[1]")
    with pytest.raises(ValueError):
        Settings.from_env()


def test_settings_parse_recovery_policy(monkeypatch):
    monkeypatch.setenv("MAESTRO_RECOVERY_POLICY", "p5")
    monkeypatch.setenv("MAESTRO_RECOVERY_REVIEW_SEC", "3")
    monkeypatch.setenv("MAESTRO_RECOVERY_COSTS_JSON", '{"human": 200}')

    settings = Settings.from_env()

    assert settings.recovery_policy == "P5"
    assert settings.recovery_review_sec == 3.0
    assert settings.recovery_costs_json == '{"human": 200}'


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MAESTRO_RECOVERY_POLICY", "P9"),
        ("MAESTRO_RECOVERY_REVIEW_SEC", "0"),
        ("MAESTRO_RECOVERY_COSTS_JSON", "[1]"),
    ],
)
def test_settings_reject_bad_recovery_values(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError):
        Settings.from_env()
