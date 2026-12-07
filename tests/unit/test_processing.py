"""Processing contracts tested without model calls or external databases."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock

import pytest
from pydantic import BaseModel, ConfigDict, Field

from altk_evolve.config.evolve import EvolveConfig
from altk_evolve.config.filesystem import FilesystemSettings
from altk_evolve.frontend.client.evolve_client import EvolveClient
from altk_evolve.processing import (
    InMemoryProfileRepository,
    ProcessingError,
    ProcessingManager,
    ProcessorRegistry,
    ProcessorResult,
    ProfileConflict,
    ProfileNotFound,
    ProfileReference,
    SQLiteProfileRepository,
)
from altk_evolve.schema.core import Entity

pytestmark = pytest.mark.unit


class EchoConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = "default"
    values: list[int] = Field(default_factory=lambda: [1])


class EchoProcessor:
    id = "tests.echo"
    api_version = 1
    version = "1"
    config_model = EchoConfig

    def __init__(self, config):
        self.config = config

    @classmethod
    def from_config(cls, config):
        return cls(config)

    def process(self, trajectory, *, context):
        config = self.config
        config.values.append(2)
        return ProcessorResult(
            entities=[Entity(type="note", content=config.label, metadata={"values": config.values, "processing": "forged"})]
        )


def definition(label="old", plugin="tests.echo"):
    return {"processors": [{"id": "first", "plugin": plugin, "config": {"label": label}}]}


def make_manager(repository=None, processor_type=EchoProcessor):
    registry = ProcessorRegistry()
    registry.register(processor_type)
    return ProcessingManager(registry=registry, repository=repository)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("EVOLVE_HOOKS_CONFIG", "")
    manager = make_manager(SQLiteProfileRepository(tmp_path / "profiles.db"))
    client = EvolveClient(EvolveConfig(settings=FilesystemSettings(data_dir=str(tmp_path / "entities"))), processing=manager)
    client.create_namespace("memories")
    return client


@pytest.mark.parametrize("persistent", [False, True])
def test_revision_conflicts_and_old_revisions(tmp_path, persistent):
    repository = SQLiteProfileRepository(tmp_path / "profiles.db") if persistent else InMemoryProfileRepository()
    manager = make_manager(repository)
    manager.put("review", definition(), expected_revision=0)
    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(manager.put, "review", definition(label), expected_revision=1) for label in ("a", "b")]
    assert sum(isinstance(f.exception(), ProfileConflict) for f in futures) == 1
    assert manager.resolve("review").revision == 2
    assert manager.resolve("review", revision=1).manifest()["processors"][0]["config"]["label"] == "old"
    with pytest.raises(ProfileNotFound):
        manager.resolve("review", revision=99)
    with pytest.raises(ProcessingError):
        manager.put("review", {"processors": [{"id": "bad", "plugin": "tests.echo", "config": {"unknown": 1}}]}, expected_revision=2)
    assert manager.get("review")["revision"] == 2
    if persistent:
        restarted = make_manager(SQLiteProfileRepository(tmp_path / "profiles.db"))
        assert restarted.get("review") == manager.get("review")


def test_inflight_plan_isolation_and_latest_next(client):
    started, release = Event(), Event()

    class Blocking(EchoProcessor):
        def process(self, trajectory, *, context):
            if self.config.label == "old":
                started.set()
                assert release.wait(10)
            return super().process(trajectory, context=context)

    client._processing = make_manager(processor_type=Blocking)
    manager = client.processing
    manager.put("review", definition(), expected_revision=0)
    original = manager.resolve("review")
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(client.process_trajectory, {"messages": []}, namespace_id="memories", plan=original)
        try:
            assert started.wait(10)
            manager.put("review", definition("new"), expected_revision=1)
        finally:
            release.set()
        first = future.result()
    second = client.process_trajectory({"messages": []}, namespace_id="memories", processing_profile="review")
    assert first.entities[0].content == "old"
    assert second.entities[0].content == "new"
    stored = client.get_all_entities("memories")
    assert {e.metadata["processing"]["revision"] for e in stored} == {1, 2}
    assert original.manifest()["processors"][0]["config"]["values"] == [1]
    assert second.entities[0].metadata["values"] == [1, 2]
    assert all(isinstance(e.metadata["processing"], dict) for e in stored)


def test_discovery_is_not_activation_and_failures_are_explicit(monkeypatch):
    entry = Mock(name="entry")
    entry.name = EchoProcessor.id
    entry.load.return_value = EchoProcessor
    monkeypatch.setattr("altk_evolve.processing.registry.entry_points", lambda **_: [entry])
    registry = ProcessorRegistry.discover(include_builtins=False)
    entry.load.assert_not_called()
    manager = ProcessingManager(registry=registry)
    plan = manager.validate(definition())
    entry.load.assert_called_once()
    assert plan.processor_types[0].id == EchoProcessor.id
    with pytest.raises(ProcessingError, match="Duplicate"):
        registry.register(EchoProcessor)
    with pytest.raises(ProcessingError, match="Cannot load"):
        manager.validate(definition(plugin="missing"))
    EchoProcessor.version = "2"
    try:
        # A plan already captured implementation/config, while profile resolves check versions.
        manager.put("review", definition(), expected_revision=0)
        EchoProcessor.version = "3"
        with pytest.raises(ProcessingError, match="version changed"):
            manager.resolve("review")
    finally:
        EchoProcessor.version = "1"


def test_isolated_input_and_no_persistence_when_processor_fails(client):
    class Fails(EchoProcessor):
        id = "tests.fail"

        def process(self, trajectory, *, context):
            raise RuntimeError("processor failed")

    client.processing.registry.register(Fails)
    data = definition()
    data["processors"].append({"id": "second", "plugin": Fails.id, "config": {}})
    plan = client.processing.validate(data)
    with pytest.raises(RuntimeError, match="processor failed"):
        client.process_trajectory({"messages": []}, namespace_id="memories", plan=plan)
    assert client.get_all_entities("memories") == []
    empty = client.processing.validate({"processors": []})
    assert client.process_trajectory({"messages": []}, namespace_id="memories", plan=empty).entities == []


def test_builtin_mode_and_config_are_captured(monkeypatch):
    from altk_evolve.processing.builtin import GuidelineProcessor
    from altk_evolve.schema.guidelines import Guideline, GuidelineGenerationResult

    calls = []

    def generate(trajectory, *, options):
        calls.append(options)
        return [
            GuidelineGenerationResult(
                task_description="task",
                guidelines=[Guideline(content="Check assumptions", rationale="avoid errors", category="strategy", trigger="new task")],
            )
        ]

    monkeypatch.setattr("altk_evolve.llm.guidelines.consistency_guidelines.generate_consistency_guidelines_fast", generate)
    manager = make_manager(processor_type=GuidelineProcessor)
    plan = manager.validate(
        {
            "processors": [
                {
                    "id": "g",
                    "plugin": "evolve.guidelines",
                    "config": {
                        "guidelines_mode": "consistency",
                        "consistency_method": "fast",
                        "guidelines_model": "captured-model",
                        "segmentation_enabled": False,
                    },
                }
            ]
        }
    )
    result = manager.process({"messages": [{"role": "user", "content": "task"}]}, plan=plan)
    assert calls[0].guidelines_model == "captured-model"
    assert calls[0].segmentation_enabled is False
    assert result.entities[0].metadata["generation_method"] == "consistency-fast"
    with pytest.raises(ProcessingError):
        manager.validate({"processors": [{"id": "g", "plugin": "evolve.guidelines", "config": {"guidelines_mode": "typo"}}]})


def test_default_plan_captures_trajectory_window_from_settings(monkeypatch):
    from altk_evolve.config.evolve import evolve_config
    from altk_evolve.config.guidelines import guidelines_settings
    from altk_evolve.processing.builtin import GuidelineProcessor
    from altk_evolve.schema.guidelines import GuidelineGenerationResult

    monkeypatch.setattr(evolve_config, "trajectory_max_steps", 5)
    monkeypatch.setattr(evolve_config, "trajectory_max_step_chars", 40)
    monkeypatch.setattr(evolve_config, "trajectory_tail_steps", 2)
    monkeypatch.setattr(guidelines_settings, "guidelines_mode", "standard")
    calls = []

    def generate(messages, *, context_messages=None, options, outcome=None, rules=None):
        calls.append(options)
        return [GuidelineGenerationResult(task_description="task", guidelines=[])]

    monkeypatch.setattr("altk_evolve.llm.guidelines.guidelines.generate_guidelines", generate)
    manager = make_manager(processor_type=GuidelineProcessor)
    plan = manager.default_plan()
    config = plan.manifest()["processors"][0]["config"]
    assert (config["trajectory_max_steps"], config["trajectory_max_step_chars"], config["trajectory_tail_steps"]) == (5, 40, 2)
    manager.process({"messages": [{"role": "user", "content": "task"}]}, plan=plan)
    assert (calls[0].trajectory_max_steps, calls[0].trajectory_max_step_chars, calls[0].trajectory_tail_steps) == (5, 40, 2)


_TRAJECTORY_KEYS = ("trajectory_max_steps", "trajectory_max_step_chars", "trajectory_tail_steps")


def test_profile_stored_before_the_trajectory_window_resolves_as_it_ran(monkeypatch):
    """A revision published before the trajectory_* keys existed lacks them. Resolving it
    fills in the window it actually ran with (50 / 2000 / head-only), not today's env."""
    from altk_evolve.config.evolve import evolve_config
    from altk_evolve.processing.builtin import GuidelineProcessor
    from altk_evolve.schema.guidelines import GuidelineGenerationResult

    manager = make_manager(processor_type=GuidelineProcessor)
    legacy = manager.validate(
        {"processors": [{"id": "g", "plugin": "evolve.guidelines", "config": {"guidelines_mode": "standard"}}]}
    ).manifest()
    for key in _TRAJECTORY_KEYS:
        del legacy["processors"][0]["config"][key]
    manager.repository.put("legacy", legacy, expected_revision=0)

    monkeypatch.setattr(evolve_config, "trajectory_max_steps", 8)
    monkeypatch.setattr(evolve_config, "trajectory_max_step_chars", 99)
    monkeypatch.setattr(evolve_config, "trajectory_tail_steps", 3)
    plan = manager.resolve("legacy", revision=1)

    config = plan.manifest()["processors"][0]["config"]
    assert tuple(config[key] for key in _TRAJECTORY_KEYS) == (50, 2000, 0)
    assert manager.get("legacy", 1)["manifest"] == legacy  # the stored record is not rewritten
    calls = []

    def generate(messages, *, context_messages=None, options, outcome=None, rules=None):
        calls.append(options)
        return [GuidelineGenerationResult(task_description="task", guidelines=[])]

    monkeypatch.setattr("altk_evolve.llm.guidelines.guidelines.generate_guidelines", generate)
    manager.process({"messages": [{"role": "user", "content": "task"}]}, plan=plan)
    assert tuple(getattr(calls[0], key) for key in _TRAJECTORY_KEYS) == (50, 2000, 0)


def test_profile_stored_before_the_prompt_extension_fields_resolves_as_it_ran():
    """A revision published before `extra_analysis_sentence` and `extra_instructions`
    existed lacks them. Resolving it fills in the no-op values it actually ran with
    (None and ()), not whatever a current GuidelineRuntime might default to."""
    from altk_evolve.processing.builtin import GuidelineProcessor

    manager = make_manager(processor_type=GuidelineProcessor)
    legacy = manager.validate(
        {"processors": [{"id": "g", "plugin": "evolve.guidelines", "config": {"guidelines_mode": "standard"}}]}
    ).manifest()
    for key in ("extra_analysis_sentence", "extra_instructions"):
        del legacy["processors"][0]["config"][key]
    manager.repository.put("legacy_prompt_ext", legacy, expected_revision=0)

    plan = manager.resolve("legacy_prompt_ext", revision=1)
    config = plan.manifest()["processors"][0]["config"]
    assert config["extra_analysis_sentence"] is None
    # The serialized manifest renders the tuple-typed field as a list.
    assert config["extra_instructions"] == []
    # The stored record is not rewritten by the back-fill.
    assert manager.get("legacy_prompt_ext", 1)["manifest"] == legacy


def test_back_fill_does_not_hide_other_drift():
    """Only the declared additions are filled; any other missing key is still drift."""
    from altk_evolve.processing.builtin import GuidelineProcessor

    manager = make_manager(processor_type=GuidelineProcessor)
    stored = manager.validate({"processors": [{"id": "g", "plugin": "evolve.guidelines", "config": {}}]}).manifest()
    del stored["processors"][0]["config"]["segmentation_enabled"]
    manager.repository.put("drifted", stored, expected_revision=0)
    with pytest.raises(ProcessingError, match="no longer resolves identically"):
        manager.resolve("drifted")


def test_back_fill_follows_the_config_model_not_the_processor_class():
    """A GuidelineProcessor subclass with its own config schema must not receive the
    built-in schema's additions, which its model would reject as unknown keys."""
    from altk_evolve.processing.builtin import GuidelineProcessor

    class Scripted(GuidelineProcessor):
        id = "tests.scripted"
        config_model = EchoConfig

    manager = make_manager(processor_type=Scripted)
    saved = manager.put("scripted", definition(plugin="tests.scripted"), expected_revision=0)
    assert manager.resolve("scripted").manifest() == saved["manifest"]


@pytest.mark.parametrize(
    ("env_tail", "config"),
    [
        (10, {"trajectory_max_steps": 7}),  # the tail is inherited from the env
        (0, {"trajectory_max_steps": 5, "trajectory_tail_steps": 99}),
        (0, {"trajectory_max_steps": 5, "trajectory_tail_steps": 5}),
    ],
)
def test_profile_with_a_tail_that_consumes_the_step_budget_is_not_published(monkeypatch, env_tail, config):
    from altk_evolve.config.evolve import evolve_config
    from altk_evolve.processing.builtin import GuidelineProcessor

    monkeypatch.setattr(evolve_config, "trajectory_tail_steps", env_tail)
    manager = make_manager(processor_type=GuidelineProcessor)
    profile = {"processors": [{"id": "g", "plugin": "evolve.guidelines", "config": config}]}
    with pytest.raises(ProcessingError, match="must be < trajectory_max_steps"):
        manager.put("short-window", profile, expected_revision=0)
    with pytest.raises(ProfileNotFound):
        manager.get("short-window")


def test_conflict_resolution_uses_captured_settings_and_stamps_after_model(client, monkeypatch):
    from altk_evolve.schema.conflict_resolution import EntityUpdate
    from altk_evolve.config.llm import llm_settings

    class Conflicts(EchoProcessor):
        def process(self, trajectory, *, context):
            result = super().process(trajectory, context=context)
            result.enable_conflict_resolution = True
            return result

    client._processing = make_manager(processor_type=Conflicts)
    monkeypatch.setenv("EVOLVE_CONFLICT_RESOLUTION_MODEL", "before")
    plan = client.processing.validate(definition())
    monkeypatch.setattr(llm_settings, "conflict_resolution_model", "after")

    def resolve(old, new, *, settings):
        assert settings.conflict_resolution_model == "before"
        return [EntityUpdate(id=new[0].id, type="note", content="resolved", event="ADD", metadata={"processing": "forged"})]

    monkeypatch.setattr("altk_evolve.llm.conflict_resolution.conflict_resolution.resolve_conflicts", resolve)
    result = client.process_trajectory({"messages": []}, namespace_id="memories", plan=plan)
    assert client.get_all_entities("memories")[0].metadata["processing"]["operation_id"] == result.operation_id


def test_rest_mcp_cli_share_profile_manager(client, monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from typer.testing import CliRunner
    from altk_evolve.frontend.api.processing import router
    from altk_evolve.frontend.mcp import mcp_server
    from altk_evolve.cli.cli import app as cli

    monkeypatch.setattr(mcp_server, "get_client", lambda: client)
    monkeypatch.setattr("altk_evolve.cli.cli.get_client", lambda: client)
    app = FastAPI()
    app.include_router(router)
    http = TestClient(app)
    created = http.put("/processing-profiles/review", json=definition(), headers={"If-None-Match": "*"})
    assert created.status_code == 200
    assert created.headers["etag"] == '"1"'
    assert http.put("/processing-profiles/review", json=definition()).status_code == 428
    mcp_server.set_processing_profile("review", definition("mcp"), 1)
    assert http.put("/processing-profiles/review", json=definition(), headers={"If-Match": '"1"'}).status_code == 409
    assert http.get("/processing-profiles/missing").status_code == 404
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(definition("cli")))
    cli_result = CliRunner().invoke(cli, ["processing-profiles", "apply", "review", "--file", str(path), "--expected-revision", "2"])
    assert cli_result.exit_code == 0, cli_result.output
    response = http.post(
        "/trajectories", json={"namespace_id": "memories", "trajectory": {"messages": []}, "processing_profile": {"id": "review"}}
    )
    assert response.status_code == 200, response.text
    assert response.json()["entities"][0]["content"] == "cli"
    tracked = {"messages": [], "batch": {"source": "app", "conversation_id": "chat", "batch_id": "event"}}
    body = {"namespace_id": "memories", "trajectory": tracked, "processing_profile": {"id": "review"}}
    assert http.post("/trajectories", json=body).json()["completed_processors"] == ["first"]
    assert mcp_server.process_trajectory(tracked, "memories", "review")["skipped_processors"] == ["first"]
    tracked_path = tmp_path / "tracked.json"
    tracked_path.write_text(json.dumps(tracked))
    repeated = CliRunner().invoke(
        cli, ["processing", "run", "--file", str(tracked_path), "--namespace", "memories", "--processing-profile", "review"]
    )
    assert repeated.exit_code == 0
    assert json.loads(repeated.output)["skipped_processors"] == ["first"]
    assert mcp_server.get_processing_profile("review")["revision"] == 3
    assert mcp_server.list_processors()[0]["id"] == "tests.echo"
    assert client.get_all_entities("memories")[0].metadata["processing"]["revision"] == 3


def test_independent_application_scopes_share_destination(client):
    client.processing.put("agent-a", definition("A"), expected_revision=0)
    client.processing.put("user-b", definition("B"), expected_revision=0)
    for selection in [ProfileReference(id="agent-a"), ProfileReference(id="user-b")]:
        client.process_trajectory({"messages": []}, namespace_id="memories", processing_profile=selection)
    assert {e.content for e in client.get_all_entities("memories")} == {"A", "B"}


def test_application_selector_is_not_tied_to_namespace(client):
    client.processing.put("agent-a", definition("A"), expected_revision=0)
    client.processing.put("agent-b", definition("B"), expected_revision=0)
    client._processing_selector = lambda context: ProfileReference(id=context["agent"])
    result = client.process_trajectory({"messages": []}, namespace_id="memories", context={"agent": "agent-b"})
    assert result.entities[0].content == "B"


def test_mcp_ingestion_and_phoenix_sync_use_profiles(client, monkeypatch):
    from altk_evolve.frontend.mcp import mcp_server
    from altk_evolve.sync.phoenix_sync import PhoenixSync
    from unittest.mock import patch

    monkeypatch.setattr(mcp_server, "get_client", lambda: client)
    client.processing.put("review", definition("first"), expected_revision=0)
    with patch.object(mcp_server, "generate_guidelines", side_effect=AssertionError("legacy generation must not run")):
        saved = mcp_server.save_trajectory(
            json.dumps([{"role": "user", "content": "hello"}]), namespace_id="memories", task_id="mcp-task", processing_profile="review"
        )
    assert len(saved) == 1
    assert any(e.content == "first" for e in client.get_all_entities("memories"))
    with patch("altk_evolve.sync.phoenix_sync.EvolveClient", return_value=client):
        following = PhoenixSync(namespace_id="memories", processing_profile="review")
        pinned = PhoenixSync(namespace_id="memories", processing_profile="review", profile_revision=1)
    client.processing.put("review", definition("second"), expected_revision=1)
    trajectory = {
        "messages": [{"role": "user", "content": "hello"}],
        "trace_id": "trace",
        "span_id": "span",
        "model": "unknown",
        "timestamp": 0,
        "message_count": 1,
        "usage": {},
    }
    following._process_trajectory(trajectory)
    pinned._process_trajectory({**trajectory, "trace_id": "other-trace"})
    notes = [e for e in client.get_all_entities("memories") if e.type == "note"]
    assert [e.content for e in notes] == ["first", "second", "first"]


def test_validation_failure_and_repository_write_failure_leave_profile_unchanged():
    repository = InMemoryProfileRepository()
    manager = make_manager(repository)
    manager.put("review", definition("old"), expected_revision=0)
    original = manager.get("review")
    with pytest.raises(ProcessingError):
        manager.put("review", definition(plugin="not-installed"), expected_revision=1)
    assert manager.get("review") == original
    repository.put = Mock(side_effect=OSError("storage unavailable"))
    with pytest.raises(OSError):
        manager.put("review", definition("new"), expected_revision=1)
    assert manager.get("review") == original


def test_unknown_namespace_fails_before_processor_calls(client):
    from altk_evolve.schema.exceptions import NamespaceNotFoundException

    class Never(EchoProcessor):
        def process(self, trajectory, *, context):
            raise AssertionError("must validate destination before execution")

    client._processing = make_manager(processor_type=Never)
    plan = client.processing.validate(definition())
    with pytest.raises(NamespaceNotFoundException):
        client.process_trajectory({"messages": []}, namespace_id="missing", plan=plan)


def test_processor_owns_construction_and_instances_are_operation_local():
    calls = []

    class RequiresResource(EchoProcessor):
        def __init__(self, config, resource):
            super().__init__(config)
            self.resource = resource

        @classmethod
        def from_config(cls, config):
            resource = object()
            calls.append(resource)
            return cls(config, resource)

    manager = make_manager(processor_type=RequiresResource)
    manager.registry.inventory()
    manager.put("review", definition(), expected_revision=0)
    plan = manager.resolve("review")
    assert calls == []  # Discovery, schema validation, and resolution never construct instances.
    first = manager.process({"messages": []}, plan=plan)
    second = manager.process({"messages": []}, plan=plan)
    assert len(calls) == 2 and calls[0] is not calls[1]
    assert first.entities[0].metadata["values"] == second.entities[0].metadata["values"] == [1, 2]
    assert plan.manifest()["processors"][0]["config"]["values"] == [1]


def test_registration_requires_a_processor_owned_factory():
    class MissingFactory:
        id = "tests.missing-factory"
        api_version = 1
        version = "1"
        config_model = EchoConfig

    with pytest.raises(ProcessingError, match="from_config"):
        ProcessorRegistry().register(MissingFactory)


@pytest.mark.parametrize("field,value", [("process", None), ("version", ""), ("config_model", dict)])
def test_registry_rejects_incomplete_processor_classes(field, value):
    incomplete = type("Incomplete", (EchoProcessor,), {field: value})
    with pytest.raises(ProcessingError, match=field):
        ProcessorRegistry().register(incomplete)


def test_cli_reports_pinned_profile_setup_failure(monkeypatch):
    from typer.testing import CliRunner
    from altk_evolve.cli.cli import app
    from altk_evolve.sync import phoenix_sync

    monkeypatch.setattr(phoenix_sync, "PhoenixSync", Mock(side_effect=ProfileNotFound("missing@1")))
    result = CliRunner().invoke(app, ["sync", "phoenix", "--processing-profile", "missing", "--profile-revision", "1"])
    assert result.exit_code == 1
    assert "Sync failed: missing@1" in result.output


def test_mcp_profile_readback_filters_identity(client, monkeypatch):
    from altk_evolve.frontend.mcp import mcp_server

    monkeypatch.setattr(mcp_server, "get_client", lambda: client)
    client.processing.put("review", definition(), expected_revision=0)
    for user, session, agent in [("alice", "one", "a"), ("bob", "one", "a"), ("alice", "two", "a"), ("alice", "one", "b")]:
        saved = mcp_server.save_trajectory(
            json.dumps([{"role": "user", "content": f"{user}/{session}"}]),
            namespace_id="memories",
            task_id="same-task",
            user_id=user,
            session_id=session,
            agent_id=agent,
            processing_profile="review",
        )
        assert len(saved) == 1
        assert saved[0].metadata["user_id"] == user
        assert saved[0].metadata["session_id"] == session
        assert saved[0].metadata["agent_id"] == agent


@pytest.mark.parametrize("constrained", [False, True])
@pytest.mark.parametrize("pipeline", ["standard", "fast", "accurate", "segmentation"])
def test_litellm_is_not_asked_to_validate_the_schema(pipeline, constrained, monkeypatch):
    """Evolve validates each reply against the response model itself, after its repairs.
    LiteLLM's check would raise first, on replies those repairs recover (#488). The flag is
    passed as False, not left out: left out, LiteLLM falls back to its process-wide flag."""
    from altk_evolve.config.guideline_runtime import GuidelineRuntime
    from altk_evolve.llm.guidelines import guidelines, consistency_guidelines, segmentation

    module = guidelines if pipeline == "standard" else segmentation if pipeline == "segmentation" else consistency_guidelines
    response = Mock()
    response.choices = [Mock(message=Mock(content=json.dumps({"subtasks": [], "guidelines": []})))]
    completion = Mock(return_value=response)
    monkeypatch.setattr(module, "completion", completion)
    options = GuidelineRuntime()
    if pipeline == "segmentation":
        monkeypatch.setattr(module, "get_supported_openai_params", lambda **kw: ["response_format"])
        monkeypatch.setattr(module, "supports_response_schema", lambda **kw: constrained)
        module.segment_trajectory([{"role": "user", "content": "hello"}], options=options)
    elif pipeline == "accurate":
        module._generate_guideline_result(
            messages=[],
            consistency_data={"step_uncertainties": {}},
            task_description="task",
            step_range=None,
            constrained_decoding_supported=constrained,
            debug_suffix="",
            config={"skip_on_no_uncertainty": False},
            options=options,
        )
    else:
        generate = module._generate_guidelines_for_segment if pipeline == "standard" else module._generate_fast_guideline_result
        generate(
            task_description="task", trajectory_slice="hello", num_steps=1, constrained_decoding_supported=constrained, options=options
        )
    kwargs = completion.call_args.kwargs
    assert kwargs.get("enable_json_schema_validation") is False
    assert ("response_format" in kwargs) is constrained


def test_invalid_profile_trajectory_does_not_write_raw_messages(client, monkeypatch):
    from altk_evolve.frontend.mcp import mcp_server

    monkeypatch.setattr(mcp_server, "get_client", lambda: client)
    client.processing.put("review", definition(), expected_revision=0)
    with pytest.raises(ValueError):
        mcp_server.save_trajectory(
            json.dumps([dict(role="user", content="hello")]), namespace_id="memories", processing_profile="review", tools="{}"
        )
    assert client.get_all_entities("memories") == []


def test_phoenix_marker_failure_rolls_back_outputs_and_retry_is_safe(client, monkeypatch):
    from unittest.mock import patch
    from altk_evolve.sync.phoenix_sync import PhoenixSync

    client.processing.put("review", definition(), expected_revision=0)
    with patch("altk_evolve.sync.phoenix_sync.EvolveClient", return_value=client):
        sync = PhoenixSync(namespace_id="memories", processing_profile="review")
    trajectory = dict(messages=[dict(role="user", content="hello")], trace_id="trace", span_id="span", model="unknown", timestamp=0)
    original = client.backend._save_processing_checkpoint

    def fail_marker(*args):
        raise OSError("marker failed")

    monkeypatch.setattr(client.backend, "_save_processing_checkpoint", fail_marker)
    with pytest.raises(OSError, match="marker failed"):
        sync._process_trajectory(trajectory)
    assert client.get_all_entities("memories") == []
    monkeypatch.setattr(client.backend, "_save_processing_checkpoint", original)
    sync._process_trajectory(trajectory)
    # A repeat delivery (including a lost acknowledgement) must not rerun plugins.
    sync._process_trajectory(trajectory)
    assert sorted(e.type for e in client.get_all_entities("memories")) == ["note"]


def test_filesystem_transaction_rolls_back_updates_deletes_and_commit_failure(client, monkeypatch):
    from altk_evolve.backend import filesystem

    client.update_entities("memories", [Entity(type="note", content="existing")], enable_conflict_resolution=False)
    before = client.get_all_entities("memories")
    with pytest.raises(RuntimeError):
        with client.backend.transaction("memories"):
            client.patch_entity_metadata("memories", before[0].id, {"changed": True})
            client.delete_entity_by_id("memories", before[0].id)
            client.update_entities("memories", [Entity(type="note", content="replacement")], enable_conflict_resolution=False)
            assert client.get_all_entities("memories")[0].content == "replacement"
            raise RuntimeError("rollback")
    assert client.get_all_entities("memories") == before
    with monkeypatch.context() as patcher:
        patcher.setattr(filesystem.os, "replace", Mock(side_effect=OSError("commit failed")))
        with pytest.raises(OSError, match="commit failed"):
            with client.backend.transaction("memories"):
                client.update_entities("memories", [Entity(type="note", content="new")], enable_conflict_resolution=False)
    assert client.get_all_entities("memories") == before
    with client.backend.transaction("memories"):
        client.update_entities("memories", [Entity(type="note", content="new")], enable_conflict_resolution=False)
    assert len(client.get_all_entities("memories")) == 2


def test_concurrent_phoenix_retries_use_one_commit(client, monkeypatch):
    from unittest.mock import patch
    from altk_evolve.sync.phoenix_sync import PhoenixSync

    client.processing.put("review", definition(), expected_revision=0)
    other = EvolveClient(client.config, processing=client.processing)
    with patch("altk_evolve.sync.phoenix_sync.EvolveClient", side_effect=[client, other]):
        syncs = [PhoenixSync(namespace_id="memories", processing_profile="review") for _ in range(2)]
    trajectory = dict(messages=[dict(role="user", content="hello")], trace_id="trace", span_id="span", model="unknown", timestamp=0)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda sync: sync._process_trajectory(trajectory), syncs))
    assert sorted(e.type for e in client.get_all_entities("memories")) == ["note"]


def test_unsupported_atomic_backend_fails_before_processing(client, monkeypatch):
    from altk_evolve.sync.phoenix_sync import PhoenixSync
    from unittest.mock import patch

    client.processing.put("review", definition(), expected_revision=0)
    monkeypatch.setattr(client.backend, "supports_atomic_writes", False)
    with patch("altk_evolve.sync.phoenix_sync.EvolveClient", return_value=client):
        sync = PhoenixSync(namespace_id="memories", processing_profile="review")
    process = Mock(side_effect=AssertionError("must not run"))
    monkeypatch.setattr(EchoProcessor, "process", process)
    with pytest.raises(NotImplementedError, match="atomic namespace writes"):
        sync._process_trajectory(
            dict(messages=[dict(role="user", content="hi")], trace_id="trace", span_id="span", model="unknown", timestamp=0)
        )
    process.assert_not_called()
    assert client.get_all_entities("memories") == []


def test_filesystem_process_crash_rolls_back_and_releases_lock(client):
    import subprocess
    import sys
    from pathlib import Path

    script = """
import os, sys
from altk_evolve.backend.filesystem import FilesystemEntityBackend
from altk_evolve.config.filesystem import FilesystemSettings
from altk_evolve.schema.core import Entity
backend = FilesystemEntityBackend(FilesystemSettings(data_dir=sys.argv[1]))
with backend.transaction("memories"):
    backend.update_entities("memories", [Entity(type="note", content="uncommitted")], False)
    os._exit(19)
"""
    crashed = subprocess.run(
        [sys.executable, "-c", script, str(client.backend.data_dir)],
        cwd=Path(__file__).resolve().parents[2],
        timeout=30,
        capture_output=True,
        text=True,
    )
    assert crashed.returncode == 19, crashed.stderr
    assert client.get_all_entities("memories") == []
    with client.backend.transaction("memories"):
        client.update_entities("memories", [Entity(type="note", content="retry")], enable_conflict_resolution=False)
    assert [entity.content for entity in client.get_all_entities("memories")] == ["retry"]


@pytest.mark.parametrize("mode", ["standard", "consistency", "all"])
@pytest.mark.parametrize("method", ["fast", "accurate"])
def test_builtin_factory_selects_generation_steps(mode, method, monkeypatch):
    from altk_evolve.processing.builtin import GuidelineConfig, GuidelineProcessor
    from altk_evolve.processing.models import ProcessorContext, Trajectory
    from altk_evolve.schema.guidelines import Guideline, GuidelineGenerationResult

    calls = []

    def generator(name):
        def run(data, *, options, context_messages=None, outcome=None, rules=None):
            calls.append((name, data, options.guidelines_model))
            return [
                GuidelineGenerationResult(
                    task_description="task", guidelines=[Guideline(content=name, rationale="test", category="strategy", trigger="task")]
                )
            ]

        return run

    monkeypatch.setattr("altk_evolve.llm.guidelines.guidelines.generate_guidelines", generator("standard"))
    monkeypatch.setattr(
        "altk_evolve.llm.guidelines.consistency_guidelines.generate_consistency_guidelines_fast", generator("consistency-fast")
    )
    monkeypatch.setattr("altk_evolve.llm.guidelines.consistency_guidelines.generate_consistency_guidelines", generator("consistency"))
    processor = GuidelineProcessor.from_config(
        GuidelineConfig(
            guidelines_mode=mode,
            consistency_method=method,
            guidelines_model="captured",
            segmentation_enabled=False,
        )
    )
    assert calls == []  # Construction selects functions but does not execute generation.
    trajectory = Trajectory(messages=[{"role": "user", "content": "task"}], trace_id="trace")
    result = processor.process(trajectory, context=ProcessorContext("operation"))
    expected = (["standard"] if mode in ("standard", "all") else []) + (
        ["consistency-fast" if method == "fast" else "consistency"] if mode in ("consistency", "all") else []
    )
    assert [entity.metadata["generation_method"] for entity in result.entities] == expected
    assert [name for name, _, _ in calls] == expected
    for name, data, model in calls:
        assert data == (trajectory.messages if name == "standard" else trajectory.model_dump())
        assert model == "captured"
    assert result.enable_conflict_resolution is True


def test_builtin_admin_update_changes_next_trajectory_not_running_steps(monkeypatch):
    from altk_evolve.processing.builtin import GuidelineProcessor
    from altk_evolve.schema.guidelines import GuidelineGenerationResult

    started, resume = Event(), Event()
    calls = []

    def standard(messages, *, options, context_messages=None, outcome=None, rules=None):
        calls.append(("standard", options.guidelines_model))
        started.set()
        assert resume.wait(10)
        return [GuidelineGenerationResult(task_description="task", guidelines=[])]

    def fast(trajectory, *, options):
        calls.append(("fast", options.guidelines_model))
        return []

    def accurate(trajectory, *, options):
        calls.append(("accurate", options.guidelines_model))
        return []

    monkeypatch.setattr("altk_evolve.llm.guidelines.guidelines.generate_guidelines", standard)
    monkeypatch.setattr("altk_evolve.llm.guidelines.consistency_guidelines.generate_consistency_guidelines_fast", fast)
    monkeypatch.setattr("altk_evolve.llm.guidelines.consistency_guidelines.generate_consistency_guidelines", accurate)
    manager = make_manager(processor_type=GuidelineProcessor)

    def profile(method, model):
        return {
            "processors": [
                {
                    "id": "g",
                    "plugin": "evolve.guidelines",
                    "config": {
                        "guidelines_mode": "all",
                        "consistency_method": method,
                        "guidelines_model": model,
                        "segmentation_enabled": False,
                    },
                }
            ]
        }

    manager.put("review", profile("fast", "old-model"), expected_revision=0)
    pinned = manager.resolve("review", revision=1)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(manager.process, {"messages": []}, plan=pinned)
        try:
            assert started.wait(10)
            manager.put("review", profile("accurate", "new-model"), expected_revision=1)
        finally:
            resume.set()
        running.result(timeout=10)
    assert calls == [("standard", "old-model"), ("fast", "old-model")]
    manager.process({"messages": []}, plan=manager.resolve("review"))
    assert calls[-2:] == [("standard", "new-model"), ("accurate", "new-model")]
    manager.process({"messages": []}, plan=pinned)
    assert calls[-2:] == [("standard", "old-model"), ("fast", "old-model")]


def test_default_profiles_share_existing_sqlite_metadata_database(tmp_path, monkeypatch):
    import sqlite3
    from altk_evolve.db.sqlite_manager import SQLiteManager

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("EVOLVE_HOOKS_CONFIG", "")
    path = tmp_path / "metadata.sqlite"
    monkeypatch.setenv("EVOLVE_SQLITE_PATH", str(path))
    with SQLiteManager() as database:
        database.create_namespace("existing-metadata")
    config = EvolveConfig(settings=FilesystemSettings(data_dir=str(tmp_path / "entities")))
    first = EvolveClient(config)
    first.processing.put("review", {"processors": []}, expected_revision=0)
    second = EvolveClient(config)
    assert second.processing.get("review")["revision"] == 1
    with sqlite3.connect(path) as database:
        assert database.execute("SELECT id FROM namespaces").fetchone()[0] == "existing-metadata"
        assert database.execute("SELECT id, revision FROM processing_profiles").fetchone() == ("review", 1)
    assert not (tmp_path / "entities.sqlite.db").exists()


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_builtin_rejects_nonfinite_without_publishing(value):
    from altk_evolve.processing.builtin import GuidelineProcessor

    manager = make_manager(processor_type=GuidelineProcessor)
    profile = {
        "processors": [
            {
                "id": "g",
                "plugin": "evolve.guidelines",
                "config": {
                    "guidelines_mode": "consistency",
                    "consistency_method": "accurate",
                    "analysis_config": {"low_uncertainty_threshold": value},
                },
            }
        ]
    }
    with pytest.raises(ProcessingError, match="non-finite"):
        manager.put("bad", profile, expected_revision=0)
    with pytest.raises(ProfileNotFound):
        manager.get("bad")


def test_builtin_profile_roundtrip_and_independent_version(monkeypatch):
    import altk_evolve
    from altk_evolve.processing.builtin import GuidelineProcessor

    manager = make_manager(processor_type=GuidelineProcessor)
    profile = {
        "processors": [
            {
                "id": "g",
                "plugin": "evolve.guidelines",
                "config": {
                    "guidelines_mode": "consistency",
                    "consistency_method": "accurate",
                    "analysis_config": {},
                },
            }
        ]
    }
    saved = manager.put("review", profile, expected_revision=0)
    monkeypatch.setattr(altk_evolve, "__version__", "999.0.0")
    assert GuidelineProcessor.version == "1"
    assert manager.resolve("review").manifest() == saved["manifest"]
    assert saved["manifest"]["processors"][0]["config"]["analysis_config"]["agents"]
    monkeypatch.setattr(GuidelineProcessor, "version", "2")
    with pytest.raises(ProcessingError, match="version changed"):
        manager.resolve("review")


@pytest.mark.parametrize(
    "config", [{"max_samples": 100000}, {"max_samples": 1.5}, {"max_steps": 0}, {"agents": []}, {"high_uncertainty_threshold": 2}]
)
def test_analysis_config_rejects_invalid_controls(config):
    from altk_evolve.processing.builtin import GuidelineConfig

    with pytest.raises(ValueError):
        GuidelineConfig(guidelines_mode="consistency", consistency_method="accurate", analysis_config=config)


def test_reference_revision_argument_is_honored():
    manager = make_manager()
    manager.put("p", definition(), expected_revision=0)
    manager.put("p", definition("new"), expected_revision=1)
    assert manager.resolve(ProfileReference(id="p"), revision=1).revision == 1
    with pytest.raises(ProcessingError, match="Conflicting"):
        manager.resolve(ProfileReference(id="p", revision=2), revision=1)
    with pytest.raises(ValueError):
        manager.get("p", 0)


@pytest.mark.parametrize("manifest", [{}, {"processors": None}, {"processors": [{}]}, {"processors": [], "conflict_resolution": []}])
def test_malformed_stored_profile_is_processing_error(manifest):
    manager = make_manager()
    manager.repository.put("bad", manifest, expected_revision=0)
    with pytest.raises(ProcessingError):
        manager.resolve("bad")


def test_builtin_metadata_pins_support_and_matches_generation_fields():
    from altk_evolve.processing.builtin import GuidelineProcessor
    from altk_evolve.processing.models import ProcessorContext, Trajectory
    from altk_evolve.schema.guidelines import Guideline, GuidelineGenerationResult

    guideline = Guideline(content="check", rationale="why", category="strategy", trigger="when", support=7, evidence="success")
    processor = GuidelineProcessor((("standard", lambda _: [GuidelineGenerationResult(task_description="task", guidelines=[guideline])]),))
    result = processor.process(Trajectory(messages=[], trace_id="trace"), context=ProcessorContext("operation"))
    assert result.entities[0].metadata == {
        "source_task_id": "trace",
        "task_description": "task",
        "category": guideline.category,
        "rationale": guideline.rationale,
        "trigger": guideline.trigger,
        "implementation_steps": guideline.implementation_steps,
        "generation_method": "standard",
        "support": 1,
    }


@pytest.mark.parametrize(("success", "evidence"), [(True, "success"), (False, "failure")])
def test_builtin_outcome_sets_evidence_on_every_guideline(success, evidence):
    from altk_evolve.processing.builtin import GuidelineProcessor
    from altk_evolve.processing.models import ProcessorContext, Trajectory, TrajectoryOutcome
    from altk_evolve.schema.guidelines import Guideline, GuidelineGenerationResult

    def step(content):
        guideline = Guideline(content=content, rationale="why", category="strategy", trigger="when", evidence="both")
        return lambda _: [GuidelineGenerationResult(task_description="task", guidelines=[guideline])]

    processor = GuidelineProcessor((("standard", step("a")), ("consistency-fast", step("b"))))
    outcome = TrajectoryOutcome(success=success, failed_checks=("total matches cart",), detail="expected 42.00")
    trajectory = Trajectory(messages=[], metadata={"evidence": "both"}, outcome=outcome)
    result = processor.process(trajectory, context=ProcessorContext("operation"))
    # The outcome overrides both model-returned and caller-supplied evidence.
    assert [entity.metadata["evidence"] for entity in result.entities] == [evidence, evidence]
    for entity in result.entities:
        assert not {"outcome", "failed_checks", "detail"} & entity.metadata.keys()


def test_builtin_passes_outcome_to_standard_generation(monkeypatch):
    from altk_evolve.processing.builtin import GuidelineConfig, GuidelineProcessor
    from altk_evolve.processing.models import ProcessorContext, Trajectory, TrajectoryOutcome

    seen = []

    def generate(messages, *, outcome=None, **kwargs):
        seen.append(outcome)
        return []

    monkeypatch.setattr("altk_evolve.llm.guidelines.guidelines.generate_guidelines", generate)
    processor = GuidelineProcessor.from_config(GuidelineConfig(guidelines_mode="standard"))
    outcome = TrajectoryOutcome(success=False, failed_checks=("total matches cart",))
    processor.process(Trajectory(messages=[], outcome=outcome), context=ProcessorContext("operation"))
    processor.process(Trajectory(messages=[]), context=ProcessorContext("operation"))
    assert seen == [outcome, None]


def test_builtin_without_outcome_keeps_caller_evidence():
    from altk_evolve.processing.builtin import GuidelineProcessor
    from altk_evolve.processing.models import ProcessorContext, Trajectory
    from altk_evolve.schema.guidelines import Guideline, GuidelineGenerationResult

    guideline = Guideline(content="check", rationale="why", category="strategy", trigger="when")
    processor = GuidelineProcessor((("standard", lambda _: [GuidelineGenerationResult(task_description="task", guidelines=[guideline])]),))
    result = processor.process(Trajectory(messages=[], metadata={"evidence": "failure"}), context=ProcessorContext("operation"))
    assert result.entities[0].metadata["evidence"] == "failure"


def test_trajectory_outcome_validation():
    from pydantic import ValidationError
    from altk_evolve.frontend.api.processing import ProcessRequest
    from altk_evolve.processing import Trajectory, TrajectoryOutcome

    trajectory = Trajectory.model_validate({"messages": [], "outcome": {"success": False, "failed_checks": ["total"], "detail": "x"}})
    assert trajectory.outcome == TrajectoryOutcome(success=False, failed_checks=("total",), detail="x")
    assert Trajectory(messages=[]).outcome is None
    for outcome in ({}, {"success": True, "score": 1}, {"success": "maybe"}, {"success": False, "failed_checks": [""]}):
        with pytest.raises(ValidationError):
            Trajectory.model_validate({"messages": [], "outcome": outcome})
    request = ProcessRequest.model_validate(
        {"namespace_id": "memories", "trajectory": {"messages": [], "outcome": {"success": True}}, "processing_profile": {"id": "review"}}
    )
    assert request.trajectory.outcome == TrajectoryOutcome(success=True)


def test_outcome_reaches_processors_from_dict_input():
    from altk_evolve.processing import TrajectoryOutcome

    seen = []

    class RecordingProcessor(EchoProcessor):
        id = "tests.recording"

        def process(self, trajectory, *, context):
            seen.append(trajectory.outcome)
            return ProcessorResult()

    manager = make_manager(processor_type=RecordingProcessor)
    plan = manager.validate(definition(plugin="tests.recording"))
    manager.process({"messages": [], "outcome": {"success": False, "detail": "x"}}, plan=plan)
    assert seen == [TrajectoryOutcome(success=False, detail="x")]


def test_provenance_is_independent_and_empty_plan_warns():
    manager = make_manager()
    profile = definition()
    profile["processors"].append({"id": "second", "plugin": "tests.echo"})
    result = manager.process({"messages": []}, plan=manager.validate(profile))
    result.entities[0].metadata["processing"]["manifest"]["processors"].clear()
    assert result.entities[1].metadata["processing"]["manifest"]["processors"]
    assert result.manifest["processors"]
    assert manager.process({"messages": []}, plan=manager.validate({"processors": []})).diagnostics["processing"]["warning"]


def test_plugin_system_exit_is_reported_and_inventory_needs_no_database(monkeypatch):
    from typer.testing import CliRunner
    from altk_evolve.cli.cli import app

    entry = Mock(name="entry")
    entry.name = "broken"
    entry.load.side_effect = SystemExit(2)
    monkeypatch.setattr("altk_evolve.processing.registry.entry_points", lambda **_: [entry])
    monkeypatch.setattr("altk_evolve.cli.processing.client", Mock(side_effect=AssertionError("database not needed")))
    result = CliRunner().invoke(app, ["processors", "list"])
    assert result.exit_code == 0, result.output
    assert "Cannot load processor broken" in result.output


def test_phoenix_validates_latest_profile_before_sync(client, monkeypatch):
    from altk_evolve.sync.phoenix_sync import PhoenixSync

    monkeypatch.setattr("altk_evolve.sync.phoenix_sync.EvolveClient", lambda: client)
    with pytest.raises(ProfileNotFound):
        PhoenixSync(processing_profile="typo")
    client.processing.put("p", definition(), expected_revision=0)
    sync = PhoenixSync(processing_profile="p")
    assert sync.processing_plan is None  # Still follows latest per trajectory.


def test_processor_completion_applies_egress_hook(monkeypatch):
    from altk_evolve.processing.models import ProcessorContext

    hook = Mock(return_value=[{"role": "user", "content": "redacted"}])
    completion = Mock(return_value="response")
    monkeypatch.setattr("altk_evolve.hooks.manager.dispatch_llm_pre_call", hook)
    monkeypatch.setattr("litellm.completion", completion)
    messages = [{"role": "user", "content": "private"}]
    assert ProcessorContext("op").complete(messages=messages, model="model", temperature=0) == "response"
    hook.assert_called_once_with(messages, purpose="trajectory_processor", model="model")
    completion.assert_called_once_with(messages=hook.return_value, model="model", temperature=0)


def test_non_roundtripping_plugin_config_never_publishes():
    from pydantic import field_validator

    class DriftingConfig(BaseModel):
        value: int

        @field_validator("value")
        @classmethod
        def increment(cls, value):
            return value + 1

    class DriftingProcessor(EchoProcessor):
        config_model = DriftingConfig

    manager = make_manager(processor_type=DriftingProcessor)
    with pytest.raises(ProcessingError, match="round-trip"):
        manager.put("bad", {"processors": [{"id": "p", "plugin": "tests.echo", "config": {"value": 1}}]}, expected_revision=0)
    with pytest.raises(ProfileNotFound):
        manager.get("bad")


def test_read_seams_reject_invalid_revision(client, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from typer.testing import CliRunner
    from altk_evolve.frontend.api.processing import router
    from altk_evolve.cli.cli import app

    api = FastAPI()
    api.include_router(router)
    for revision in (0, -3):
        assert TestClient(api).get(f"/processing-profiles/p?revision={revision}").status_code == 422
        result = CliRunner().invoke(app, ["processing-profiles", "get", "p", "--revision", str(revision)])
        assert result.exit_code != 0
        assert "not in the range" in result.output


def test_cli_unknown_latest_profile_fails_before_fetch(client, monkeypatch):
    from typer.testing import CliRunner
    from altk_evolve.cli.cli import app

    monkeypatch.setattr("altk_evolve.sync.phoenix_sync.EvolveClient", lambda: client)
    result = CliRunner().invoke(app, ["sync", "phoenix", "--processing-profile", "typo"])
    assert result.exit_code == 1
    assert "Sync failed" in result.output
    assert "Profile not found" in result.output


@pytest.mark.parametrize("threshold", [0, True, False])
def test_profile_threshold_matches_accurate_generation_validation(threshold):
    from altk_evolve.processing.builtin import GuidelineConfig

    with pytest.raises(ValueError, match="high_uncertainty_threshold"):
        GuidelineConfig(
            guidelines_mode="consistency", consistency_method="accurate", analysis_config={"high_uncertainty_threshold": threshold}
        )


def test_profile_accepts_single_threshold_below_retired_low_default():
    from altk_evolve.processing.builtin import GuidelineConfig
    from altk_evolve.config.guideline_runtime import GuidelineRuntime

    config = GuidelineConfig(
        guidelines_mode="consistency", consistency_method="accurate", analysis_config={"high_uncertainty_threshold": 0.05}
    )
    assert config.analysis_config["high_uncertainty_threshold"] == 0.05
    assert "low_uncertainty_threshold" not in config.analysis_config
    assert GuidelineRuntime().segmentation_enabled is False


@pytest.mark.parametrize("response_type", ["text", "code"])
@pytest.mark.parametrize("metric", [None, "", " ", 1])
def test_agent_metric_required_before_profile_publication(response_type, metric):
    from altk_evolve.processing.builtin import GuidelineProcessor

    manager = make_manager(processor_type=GuidelineProcessor)
    agent = {"name": "agent", "response_type": response_type}
    if metric is not None:
        agent["metric"] = metric
    profile = {
        "processors": [
            {
                "id": "g",
                "plugin": "evolve.guidelines",
                "config": {
                    "guidelines_mode": "consistency",
                    "consistency_method": "accurate",
                    "analysis_config": {"agents": [agent]},
                },
            }
        ]
    }
    with pytest.raises(ProcessingError, match="requires a metric"):
        manager.put("review", profile, expected_revision=0)
    with pytest.raises(ProfileNotFound):
        manager.get("review")


@pytest.mark.parametrize(
    "agent",
    [
        {"name": "agent", "response_type": "text", "metric": "jaccard"},
        {"name": "agent", "response_type": "code", "metric": "sbert_small"},
        {"name": "agent", "response_type": "tool_calls", "fields": [{"name": "function_name", "metric": "jaccard"}]},
    ],
)
def test_valid_agent_metric_profiles_roundtrip(agent):
    from altk_evolve.processing.builtin import GuidelineProcessor

    manager = make_manager(processor_type=GuidelineProcessor)
    profile = {
        "processors": [
            {
                "id": "g",
                "plugin": "evolve.guidelines",
                "config": {
                    "guidelines_mode": "consistency",
                    "consistency_method": "accurate",
                    "analysis_config": {"agents": [agent]},
                },
            }
        ]
    }
    published = manager.put("review", profile, expected_revision=0)
    assert manager.resolve("review").manifest() == published["manifest"]


@pytest.mark.e2e
def test_mcp_transport_profile_revision_errors_and_valid_pins(client, monkeypatch):
    import asyncio
    from fastmcp import Client
    from altk_evolve.frontend.mcp import mcp_server as server

    monkeypatch.setattr(server, "get_client", lambda: client)
    client.processing.put("review", definition("old"), expected_revision=0)
    client.processing.put("review", definition("new"), expected_revision=1)

    async def exercise():
        async with Client(server.mcp) as mcp:
            for revision in (0, -1):
                for name, args in (
                    (
                        "process_trajectory",
                        {"trajectory": {"messages": []}, "namespace_id": "memories", "processing_profile": "review", "revision": revision},
                    ),
                    ("get_processing_profile", {"profile_id": "review", "revision": revision}),
                    (
                        "save_trajectory",
                        {"trajectory_data": "[]", "namespace_id": "memories", "processing_profile": "review", "profile_revision": revision},
                    ),
                ):
                    result = await mcp.call_tool_mcp(name, args)
                    assert result.isError
                    assert "revision must be at least 1" in result.content[0].text
            for extra, expected in (({}, "new"), ({"revision": 1}, "old")):
                result = await mcp.call_tool_mcp(
                    "process_trajectory",
                    {
                        "trajectory": {"messages": []},
                        "namespace_id": "memories",
                        "processing_profile": "review",
                        **extra,
                    },
                )
                assert not result.isError
                assert json.loads(result.content[0].text)["entities"][0]["content"] == expected

    asyncio.run(exercise())


@pytest.mark.parametrize("response_type", ["json", "react", "react_aw", "thought_code", "tool_calls"])
def test_structured_agent_requires_scoring_config(response_type):
    from altk_evolve.processing.builtin import GuidelineConfig

    agent = {"name": "agent", "response_type": response_type}
    kwargs = {"guidelines_mode": "consistency", "consistency_method": "accurate"}
    with pytest.raises(ValueError, match="requires a metric"):
        GuidelineConfig(**kwargs, analysis_config={"agents": [agent]})
    for scoring in (
        {"metric": "jaccard"},
        {"fields": [{"name": "x", "metric": "jaccard"}]},
        {"alternates": [{"fields": [{"name": "x", "metric": "jaccard"}]}]},
    ):
        GuidelineConfig(**kwargs, analysis_config={"agents": [{**agent, **scoring}]})


@pytest.mark.parametrize(
    "scoring",
    [
        {"metric": "sbert_large"},
        {"fields": [{"name": "x", "metric": "sbert_large"}]},
        {"alternates": [{"fields": [{"name": "x", "metric": "sbert_large"}]}]},
        # A mix where only the alternate carries the removed metric still fails.
        {"alternates": [{"fields": [{"name": "x", "metric": "jaccard"}]}, {"fields": [{"name": "y", "metric": "sbert_large"}]}]},
    ],
    ids=["agent-metric", "nested-field", "alternate-field", "alternate-mixed"],
)
def test_guideline_config_rejects_removed_sbert_large_metric(scoring):
    # A profile that still names sbert_large must not validate — otherwise it
    # publishes, the dispatcher used to return (-1, -1), the aggregator dropped
    # the step, and the agent silently stopped producing consistency guidelines.
    # Rejection must cover direct, fields and alternates placements, so a nested
    # removed-metric can't ship either.
    from altk_evolve.processing.builtin import GuidelineConfig

    response_type = "text" if "metric" in scoring else "tool_calls"
    agent = {"name": "agent", "response_type": response_type, **scoring}
    with pytest.raises(ValueError, match=r"sbert_large.*sbert_small"):
        GuidelineConfig(
            guidelines_mode="consistency",
            consistency_method="accurate",
            analysis_config={"agents": [agent]},
        )


def test_phoenix_checkpoints_are_independent_of_entity_read_hooks(client, monkeypatch):
    from altk_evolve.sync.phoenix_sync import PhoenixSync

    client.processing.put("review", definition(), expected_revision=0)
    monkeypatch.setattr("altk_evolve.sync.phoenix_sync.EvolveClient", lambda: client)
    sync = PhoenixSync(namespace_id="memories", processing_profile="review")
    trajectory = dict(messages=[dict(role="user", content="hello")], trace_id="trace", span_id="span", model="unknown", timestamp=0)
    monkeypatch.setattr("altk_evolve.backend.base.dispatch_memory_post_read", lambda *args, **kw: [])
    assert sync._process_trajectory(trajectory) == 0
    assert sync._process_trajectory(trajectory) is None
    assert len(client.backend.scan_entities("memories")) == 1


def test_async_write_hook_reentrancy_preserves_unrelated_thread_isolation(tmp_path):
    # A subprocess timeout makes a lock regression fail instead of hanging pytest.
    import os
    import subprocess
    import sys
    from pathlib import Path
    from textwrap import dedent

    script = dedent("""
        import asyncio
        from contextlib import nullcontext
        from threading import Thread, Event
        from unittest.mock import patch
        from altk_evolve.backend.filesystem import FilesystemEntityBackend
        from altk_evolve.config.filesystem import FilesystemSettings
        from altk_evolve.schema.core import Entity
        from altk_evolve.hooks.manager import _run_sync

        backend = FilesystemEntityBackend(FilesystemSettings(data_dir="entities"))
        backend.create_namespace("ns")
        backend.update_entities("ns", [Entity(type="note", content="seed")], enable_conflict_resolution=False)

        async def main():
            for transactional in (False, True):
                started, finished = Event(), Event()
                observed = []
                before = backend.scan_entities("ns")[0].metadata.copy()
                def independent_reader():
                    started.set()
                    observed.extend(backend.scan_entities("ns"))
                    finished.set()
                reader = Thread(target=independent_reader)
                async def hook():
                    reader.start()
                    assert started.wait(2)
                    assert finished.wait(2)
                    backend.update_entity_metadata("ns", "1", {"seen": transactional})
                    assert backend.scan_entities("ns")[0].metadata["seen"] == transactional
                    return [Entity(type="note", content="added")]
                def dispatch(*args):
                    return _run_sync(hook())
                with backend.transaction("ns") if transactional else nullcontext():
                    with patch("altk_evolve.backend.base.dispatch_memory_pre_write", dispatch):
                        backend.update_entities("ns", [Entity(type="note", content="input")], enable_conflict_resolution=False)
                reader.join(2)
                assert finished.is_set()
                assert observed[0].metadata == before
                assert backend.scan_entities("ns")[0].metadata["seen"] == transactional
        asyncio.run(main())
    """)
    root = str(Path(__file__).resolve().parents[2])
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [root, os.environ.get("PYTHONPATH", "")])), "EVOLVE_HOOKS_CONFIG": ""}
    result = subprocess.run([sys.executable, "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_filesystem_reads_committed_snapshot_across_processes(client, tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    backend = client.backend
    backend.update_entities("memories", [Entity(type="note", content="before")], enable_conflict_resolution=False)
    script = """
import sys
from altk_evolve.backend.filesystem import FilesystemEntityBackend
from altk_evolve.config.filesystem import FilesystemSettings
b = FilesystemEntityBackend(FilesystemSettings(data_dir=sys.argv[1]))
assert [e.content for e in b.scan_entities("memories")] == ["before"]
assert b.get_namespace_details("memories").num_entities == 1
assert b.search_namespaces()[0].num_entities == 1
"""
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(filter(None, [str(Path(__file__).resolve().parents[2]), os.environ.get("PYTHONPATH", "")])),
    }
    with backend.transaction("memories"):
        backend.update_entities("memories", [Entity(type="note", content="staged")], enable_conflict_resolution=False)
        result = subprocess.run(
            [sys.executable, "-c", script, str(backend.data_dir)], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15
        )
        assert result.returncode == 0, result.stderr
        assert len(backend.scan_entities("memories")) == 2
    assert len(backend.scan_entities("memories")) == 2


def test_noop_filesystem_transaction_does_not_rewrite(client, monkeypatch):
    save = Mock(wraps=client.backend._save_namespace_data)
    monkeypatch.setattr(client.backend, "_save_namespace_data", save)
    with client.backend.transaction("memories"):
        client.backend.scan_entities("memories")
    save.assert_not_called()


def test_filesystem_profiles_follow_data_dir_across_working_directories(tmp_path, monkeypatch):
    from altk_evolve.backend.filesystem import FilesystemEntityBackend

    monkeypatch.delenv("EVOLVE_SQLITE_PATH", raising=False)
    monkeypatch.delenv("EVOLVE_SQLITE_URI", raising=False)
    settings = FilesystemSettings(data_dir=str(tmp_path / "data"))
    first = FilesystemEntityBackend(settings)
    manager = make_manager(first.profile_repository())
    manager.put("p", definition(), expected_revision=0)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    second = FilesystemEntityBackend(settings)
    assert make_manager(second.profile_repository()).resolve("p").revision == 1
    assert not (elsewhere / "entities.sqlite.db").exists()


def test_milvus_profiles_use_backend_metadata_path(tmp_path):
    from altk_evolve.backend.milvus import MilvusEntityBackend

    backend = object.__new__(MilvusEntityBackend)
    backend.sqlite_uri = str(tmp_path / "configured.sqlite")
    assert backend.profile_repository().path == backend.sqlite_uri


def test_conflict_update_preserves_authoritative_processing_history(client, monkeypatch):
    from altk_evolve.schema.conflict_resolution import EntityUpdate

    first = {"profile_id": "one", "revision": 1, "manifest": {"original": True}}
    client.backend.update_entities(
        "memories", [Entity(type="note", content="same")], enable_conflict_resolution=False, processing_provenance=first
    )

    def merge(old, new, **kwargs):
        return [EntityUpdate(id=old[0].id, type="note", content="same", event="UPDATE", metadata={"processing_history": ["forged"]})]

    monkeypatch.setattr("altk_evolve.llm.conflict_resolution.conflict_resolution.resolve_conflicts", merge)
    for revision in (2, 3):
        client.backend.update_entities(
            "memories", [Entity(type="note", content="same")], processing_provenance={"profile_id": "one", "revision": revision}
        )
    metadata = client.backend.scan_entities("memories")[0].metadata
    assert metadata["processing"]["revision"] == 3
    assert [p["revision"] for p in metadata["processing_history"]] == [1, 2]
    assert metadata["processing_history"][0] == first


def test_duplicate_discovery_isolated_from_builtins(monkeypatch):
    from altk_evolve.processing.builtin import GuidelineProcessor

    entries = [Mock(), Mock(), Mock()]
    entries[0].name = entries[1].name = "broken"
    entries[2].name = "evolve.guidelines"
    monkeypatch.setattr("altk_evolve.processing.registry.entry_points", lambda **kwargs: entries)
    registry = ProcessorRegistry.discover()
    assert registry.get("evolve.guidelines") is GuidelineProcessor
    with pytest.raises(ProcessingError, match="Duplicate"):
        registry.get("broken")
    inventory = {item["id"]: item for item in registry.inventory()}
    assert "error" in inventory["broken"] and "error" in inventory["evolve.guidelines"]
    assert "error" not in inventory["evolve.facts"]
    for entry in entries:
        entry.load.assert_not_called()


def test_postgres_close_targets_long_lived_connection():
    from contextvars import ContextVar
    from altk_evolve.backend.postgres import PostgresEntityBackend

    backend = object.__new__(PostgresEntityBackend)
    backend._conn = Mock(closed=False)
    transaction = Mock(closed=False)
    backend._transaction_connection = ContextVar("test_connection", default=transaction)
    backend.close()
    backend._conn.close.assert_called_once()
    transaction.close.assert_not_called()


def test_phoenix_race_skip_is_counted_as_skipped(client, monkeypatch):
    from altk_evolve.sync.phoenix_sync import PhoenixSync

    client.processing.put("p", definition(), expected_revision=0)
    monkeypatch.setattr("altk_evolve.sync.phoenix_sync.EvolveClient", lambda: client)
    sync = PhoenixSync(namespace_id="memories", processing_profile="p")
    trajectory = dict(messages=[dict(role="user", content="hello")], trace_id="trace", span_id="span", model="unknown", timestamp=0)
    sync._process_trajectory(trajectory)
    monkeypatch.setattr(sync, "_fetch_spans", lambda *a, **kw: [{"context": {"trace_id": "trace"}}])
    monkeypatch.setattr(sync, "_get_processed_trace_ids", lambda: set())
    monkeypatch.setattr(sync, "_is_llm_span", lambda _: True)
    monkeypatch.setattr(sync, "_incremental_trajectories", lambda *args: iter([trajectory]))
    monkeypatch.setattr(sync, "_clean_trajectory", lambda t: t)
    result = sync.sync()
    assert result.processed == 0 and result.skipped == 1


def test_phoenix_processes_new_late_and_corrected_spans_in_an_open_trace(client, monkeypatch):
    from altk_evolve.sync.phoenix_sync import PhoenixSync

    seen = []

    class Capture(EchoProcessor):
        def process(self, trajectory, *, context):
            seen.append(trajectory.model_copy(deep=True))
            return super().process(trajectory, context=context)

    client._processing = make_manager(processor_type=Capture)
    client.processing.put("incremental", definition(), expected_revision=0)
    monkeypatch.setattr("altk_evolve.sync.phoenix_sync.EvolveClient", lambda: client)
    sync = PhoenixSync(namespace_id="memories", processing_profile="incremental")

    def span(identity, output, *, completed=True, context="question", time="2026-01-01T00:00:00Z"):
        return {
            "context": {"trace_id": "open-trace", "span_id": identity},
            "span_kind": "LLM",
            "start_time": time,
            "end_time": "2026-01-01T00:01:00Z" if completed else None,
            "attributes": {
                "llm.input_messages": [{"role": "user", "content": context}],
                "llm.output_messages": [{"role": "assistant", "content": output}],
            },
        }

    first, second = span("one", "old answer"), span("two", "new answer", completed=False)
    fetched = [first, second]
    monkeypatch.setattr(sync, "_fetch_spans", lambda *_: fetched)
    assert sync.sync().processed == 1
    assert seen[0].messages == [{"role": "assistant", "content": "old answer"}]
    assert seen[0].context_messages == [{"role": "user", "content": "question"}]
    client.processing.put("incremental", definition("new mode"), expected_revision=1)
    second["end_time"] = "2026-01-01T00:02:00Z"
    result = sync.sync()
    assert (result.processed, result.skipped) == (1, 1)
    assert seen[-1].batch.batch_id == "two"
    assert client.backend.scan_entities("memories")[-1].content == "new mode"
    # Same number of messages, different output: source revision changes.
    first["attributes"]["llm.output_messages"][0]["content"] = "corrected"
    fetched.reverse()
    assert sync.sync().processed == 1
    assert seen[-1].messages[0]["content"] == "corrected"
    assert seen[-1].batch.revision != seen[0].batch.revision
    fetched.append(span("late", "arrived late", time="2025-12-31T23:59:00Z"))
    assert sync.sync().processed == 1
    assert sync.sync().processed == 0
    assert len(seen) == 4


def test_batch_scope_separates_consumers_without_using_profile_revision(client):
    from altk_evolve.processing import TrajectoryBatch

    client.processing.put("p", definition(), expected_revision=0)
    batch = TrajectoryBatch(source="app", conversation_id="chat", batch_id="event")
    trajectory = {"messages": [], "batch": batch}
    first = client.process_trajectory(trajectory, namespace_id="memories", processing_profile="p")
    client.processing.put("p", definition("new"), expected_revision=1)
    repeated = client.process_trajectory(trajectory, namespace_id="memories", processing_profile="p")
    other = client.process_trajectory(
        {**trajectory, "batch": batch.model_copy(update={"scope": "other-agent"})}, namespace_id="memories", processing_profile="p"
    )
    assert first.completed_processors == ["first"]
    assert repeated.skipped_processors == ["first"]
    assert other.completed_processors == ["first"]
    assert [e.content for e in client.get_all_entities("memories")] == ["old", "new"]


def test_builtin_counts_only_new_steps_when_supporting_context_is_present(monkeypatch):
    from altk_evolve.processing.builtin import GuidelineProcessor, GuidelineConfig
    from altk_evolve.processing import Trajectory, ProcessorContext
    from altk_evolve.llm.guidelines.guidelines import parse_openai_agents_trajectory

    parsed = []

    def generate(messages, *, context_messages, **kwargs):
        parsed.append(parse_openai_agents_trajectory(messages, context_messages=context_messages))
        return []

    monkeypatch.setattr("altk_evolve.llm.guidelines.guidelines.generate_guidelines", generate)
    processor = GuidelineProcessor.from_config(GuidelineConfig(guidelines_mode="standard"))
    processor.process(
        Trajectory(
            messages=[{"role": "assistant", "content": "new answer"}],
            context_messages=[{"role": "user", "content": "question"}, {"role": "assistant", "content": "old answer"}],
        ),
        context=ProcessorContext("operation"),
    )
    assert parsed[0]["num_steps"] == 1
    assert parsed[0]["task_instruction"] == "question"
    assert "new answer" in parsed[0]["trajectory_summary"]
    assert "old answer" not in parsed[0]["trajectory_summary"]


@pytest.mark.parametrize("with_history", [False, True])
def test_accurate_processor_replays_original_prefix_and_scores_only_new_steps(monkeypatch, with_history):
    from altk_evolve.processing.builtin import GuidelineProcessor, GuidelineConfig
    from altk_evolve.processing import Trajectory, ProcessorContext
    from altk_evolve.llm.guidelines.consistency_guidelines import transform_trajectory_to_IR
    from altk_evolve.llm.guidelines.consistency_analyzer.resampling import resample_trajectory

    tool_call = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "call", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}],
    }
    history = [{"role": "system", "content": "Answer with one number."}, {"role": "user", "content": "What is the current value?"}]
    if with_history:
        history += [tool_call, {"role": "tool", "tool_call_id": "call", "content": "4"}]
    new = [{"role": "assistant", "content": "4"}, {"role": "user", "content": "And plus one?"}, {"role": "assistant", "content": "5"}]
    prompts = []
    monkeypatch.setattr(
        "altk_evolve.llm.guidelines.consistency_analyzer.resampling.get_response_sampling", lambda **kw: prompts.append(kw["prompt"]) or []
    )

    def generate(trajectory, **kwargs):
        ir = transform_trajectory_to_IR(trajectory)
        assert [s["step_number"] for s in ir["steps"]] == [1, 2]
        assert ir["task"] == "What is the current value?"
        resample_trajectory(ir, samples=1, model_name="test")
        return []

    monkeypatch.setattr("altk_evolve.llm.guidelines.consistency_guidelines.generate_consistency_guidelines", generate)
    processor = GuidelineProcessor.from_config(GuidelineConfig(guidelines_mode="consistency", consistency_method="accurate"))
    trajectory = Trajectory(messages=new if with_history else history + new, context_messages=history if with_history else [])
    before = trajectory.model_dump()
    processor.process(trajectory, context=ProcessorContext("operation"))
    assert prompts == [history, history + new[:2]]
    assert trajectory.model_dump() == before


@pytest.mark.parametrize("first_id", ["outer", "inner"])
def test_phoenix_remembers_nested_span_aliases_between_polls(client, monkeypatch, first_id):
    from altk_evolve.sync.phoenix_sync import PhoenixSync

    client.processing.put("incremental", definition(), expected_revision=0)
    monkeypatch.setattr("altk_evolve.sync.phoenix_sync.EvolveClient", lambda: client)
    sync = PhoenixSync(namespace_id="memories", processing_profile="incremental")

    def span(identity, parent=None):
        return {
            "context": {"trace_id": "trace", "span_id": identity},
            "parent_id": parent,
            "span_kind": "LLM",
            "end_time": "2026-01-01T00:00:00Z",
            "attributes": {
                "llm.input_messages": [{"role": "user", "content": "question"}],
                "llm.output_messages": [{"role": "assistant", "content": "answer"}],
            },
        }

    outer, inner = span("outer"), span("inner", "outer")
    fetched = [outer if first_id == "outer" else inner]
    monkeypatch.setattr(sync, "_fetch_spans", lambda *_: fetched)
    assert sync.sync().processed == 1
    fetched[:] = [outer, inner]
    assert sync.sync().processed == 0
    # The relationship is durable even if a subsequent fetch omits either wrapper.
    for remaining in (outer, inner):
        fetched[:] = [remaining]
        assert sync.sync().processed == 0
    # Separate sibling calls must still contribute even with identical text.
    fetched[:] = [span("sibling")]
    assert sync.sync().processed == 1
    assert len(client.backend.scan_entities("memories")) == 2
    # A branching ancestor is not an alias for two independent descendant calls.
    fetched[:] = [span("branch"), span("child-a", "branch"), span("child-b", "branch")]
    assert sync.sync().processed == 2


def test_accurate_generation_receives_history_separately_from_scored_steps(monkeypatch):
    from types import SimpleNamespace
    from altk_evolve.processing.builtin import GuidelineProcessor, GuidelineConfig
    from altk_evolve.processing import Trajectory, ProcessorContext

    prefix = [
        {"role": "system", "content": "Preserve the original task."},
        {"role": "user", "content": "question"},
        {"role": "assistant", "content": "historical answer"},
        {"role": "user", "content": "follow-up"},
    ]
    replayed, generated = [], []
    monkeypatch.setattr(
        "altk_evolve.llm.guidelines.consistency_analyzer.resampling.get_response_sampling", lambda **kw: replayed.append(kw["prompt"]) or []
    )
    module = "altk_evolve.llm.guidelines.consistency_guidelines."
    monkeypatch.setattr(
        module + "analyze_consistency", lambda trajectory, config: ({"steps": [{"step_number": 1, "step_uncertainty": 0.5}]}, trajectory)
    )
    monkeypatch.setattr(module + "get_supported_openai_params", lambda **kw: [])
    monkeypatch.setattr(module + "supports_response_schema", lambda **kw: False)

    def complete(**kwargs):
        generated.append(kwargs["messages"][0]["content"])
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"guidelines": []}'))])

    monkeypatch.setattr(module + "completion", complete)
    processor = GuidelineProcessor.from_config(
        GuidelineConfig(guidelines_mode="consistency", consistency_method="accurate", segmentation_enabled=False)
    )
    processor.process(
        Trajectory(context_messages=prefix, messages=[{"role": "assistant", "content": "new answer"}]),
        context=ProcessorContext("operation"),
    )
    assert replayed == [prefix]
    assert len(generated) == 1
    assert all(json.dumps(message, ensure_ascii=False) in generated[0] for message in prefix)
    assert "new answer" in generated[0]


def test_accurate_profile_does_not_absorb_new_yaml_defaults_after_publication(client, monkeypatch):
    from altk_evolve.processing.builtin import _analysis_defaults, GuidelineProcessor

    client.processing.registry.register(GuidelineProcessor)

    definition = {
        "processors": [
            {
                "id": "guidelines",
                "plugin": "evolve.guidelines",
                "config": {"guidelines_mode": "consistency", "consistency_method": "accurate"},
            }
        ]
    }
    client.processing.put("stable", definition, expected_revision=0)
    before = client.processing.resolve("stable").manifest()
    defaults = _analysis_defaults()
    monkeypatch.setattr("altk_evolve.processing.builtin._analysis_defaults", lambda: {**defaults, "future_setting": 17})
    assert client.processing.resolve("stable").manifest() == before


def test_phoenix_aliases_use_each_representation_revision_and_filter_failed_inner(client, monkeypatch):
    from altk_evolve.sync.phoenix_sync import PhoenixSync

    client.processing.put("p", definition(), expected_revision=0)
    monkeypatch.setattr("altk_evolve.sync.phoenix_sync.EvolveClient", lambda: client)
    sync = PhoenixSync(namespace_id="memories", processing_profile="p")

    def span(identity, parent, model, status="OK"):
        return {
            "context": {"trace_id": "t", "span_id": identity},
            "parent_id": parent,
            "span_kind": "LLM",
            "status_code": status,
            "end_time": "2026-01-01",
            "attributes": {
                "llm.model_name": model,
                "llm.input_messages": [{"role": "user", "content": "question<system-reminder>private</system-reminder>"}],
                "llm.output_messages": [{"role": "assistant", "content": "answer"}],
            },
        }

    outer, inner = span("outer", None, "openai/gpt-4o"), span("inner", "outer", "gpt-4o")
    fetched = [outer]
    monkeypatch.setattr(sync, "_fetch_spans", lambda *_: fetched)
    assert sync.sync().processed == 1
    fetched[:] = [outer, inner]
    assert sync.sync().processed == 0
    assert len(client.backend.scan_entities("memories")) == 1
    extracted = list(sync._incremental_trajectories(fetched, False))[0]
    assert extracted["context_messages"] == [{"role": "user", "content": "question"}]
    inner["status_code"] = "ERROR"
    assert [x["span_id"] for x in sync._incremental_trajectories(fetched, False)] == ["outer"]
    # A genuine corrected completion remains a new source revision.
    inner["status_code"] = "OK"
    inner["attributes"]["llm.output_messages"][0]["content"] = "corrected"
    assert sync.sync().processed == 1


@pytest.mark.parametrize("mode,method", [("standard", "fast"), ("consistency", "fast"), ("consistency", "accurate")])
def test_history_is_bounded_without_becoming_the_task(mode, method, monkeypatch):
    from types import SimpleNamespace
    from altk_evolve.processing import Trajectory, ProcessorContext
    from altk_evolve.processing.builtin import GuidelineConfig, GuidelineProcessor
    from altk_evolve.llm.guidelines.context import render_supporting_context

    history = [{"role": "user", "content": "do a thing"}] + [{"role": "assistant", "content": "x" * 100000} for _ in range(100)]
    assert len(render_supporting_context(history)) <= 20000
    prompts = []

    def complete(**kw):
        prompts.append(kw["messages"][0]["content"])
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"guidelines": []}'))])

    for module in ("guidelines", "consistency_guidelines"):
        prefix = f"altk_evolve.llm.guidelines.{module}."
        monkeypatch.setattr(prefix + "completion", complete)
        monkeypatch.setattr(prefix + "get_supported_openai_params", lambda **kw: [])
        monkeypatch.setattr(prefix + "supports_response_schema", lambda **kw: False)
    monkeypatch.setattr("altk_evolve.llm.guidelines.consistency_analyzer.resampling.get_response_sampling", lambda **kw: [])
    monkeypatch.setattr(
        "altk_evolve.llm.guidelines.consistency_guidelines.analyze_consistency",
        lambda trajectory, config: ({"steps": [{"step_number": 1, "step_uncertainty": 0.5}]}, trajectory),
    )
    processor = GuidelineProcessor.from_config(GuidelineConfig(guidelines_mode=mode, consistency_method=method, segmentation_enabled=False))
    result = processor.process(
        Trajectory(context_messages=history, messages=[{"role": "assistant", "content": "new answer"}]), context=ProcessorContext("op")
    )
    assert len(prompts) == 1 and len(prompts[0]) < 30000
    assert "Task: do a thing" in prompts[0] or "**Task:** do a thing" in prompts[0]
    assert "new answer" in prompts[0]
    assert result.entities == []


@pytest.mark.parametrize("contents", ["", "{broken", "{}"])
def test_filesystem_transaction_heals_corrupt_namespace(client, contents):
    from altk_evolve.schema.exceptions import NamespaceNotFoundException

    path = client.backend._namespace_file("memories")
    path.write_text(contents)
    with pytest.raises(NamespaceNotFoundException):
        with client.backend.transaction("memories"):
            pytest.fail("corrupt namespace entered transaction")
    assert not path.exists()
    client.create_namespace("memories")
    assert client.backend.scan_entities("memories") == []


def test_profile_reconciliation_tracks_sources_within_user_scope(client, monkeypatch):
    from altk_evolve.schema.conflict_resolution import EntityUpdate

    class Sourced(EchoProcessor):
        def process(self, trajectory, *, context):
            return ProcessorResult(
                entities=[Entity(type="note", content="same preference", metadata=trajectory.metadata)],
                enable_conflict_resolution=True,
            )

    client._processing = make_manager(processor_type=Sourced)
    plan = client.processing.validate(definition())

    def reconcile(old, new, *, settings):
        assert not client.backend.in_transaction
        if not old:
            return [EntityUpdate(id=new[0].id, type="note", content=new[0].content, event="ADD")]
        assert len(old) == 1
        assert old[0].metadata["user_id"] == new[0].metadata["user_id"]
        return [EntityUpdate(id=old[0].id, type="note", content=old[0].content, event="NONE", incoming_ids=[new[0].id])]

    monkeypatch.setattr("altk_evolve.llm.conflict_resolution.conflict_resolution.resolve_conflicts", reconcile)
    for user, conversation in [("alice", "one"), ("bob", "two"), ("alice", "three")]:
        client.process_trajectory(
            {"messages": [], "metadata": {"user_id": user, "thread_id": conversation}},
            namespace_id="memories",
            plan=plan,
        )
    stored = {e.metadata["user_id"]: e for e in client.get_all_entities("memories")}
    assert set(stored) == {"alice", "bob"}
    assert {s["conversation_id"] for s in stored["alice"].metadata["sources"]} == {"one", "three"}
    assert {s["conversation_id"] for s in stored["bob"].metadata["sources"]} == {"two"}
    assert stored["alice"].metadata["memory_revision"] == 1
    assert stored["alice"].metadata["processing"]["processor_id"] == "first"
