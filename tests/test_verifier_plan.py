"""Tests for resolving a separate verifier's plan at load time."""

import json
import os
import shutil
from ipaddress import ip_address
from pathlib import Path
from typing import Any

import pytest
from helpers import make_task
from inspect_ai.util import ComposeConfig
from inspect_harbor._harbor.converters import (
    harbor_task_to_sample,
    harbor_to_compose_config,
    image_tag,
)
from inspect_harbor._harbor.models import NetworkMode
from inspect_harbor._harbor.paths import environment_content_hash
from inspect_harbor._harbor.task_dir import HarborTask
from inspect_harbor._harbor.verifier_plan import (
    ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR,
    REFUSAL_BUILD_PATH,
    REFUSAL_CONTAINER_ENV,
    REFUSAL_CPUS,
    REFUSAL_MISSING_TEST_SCRIPT,
    REFUSAL_NO_IMAGE,
    REFUSAL_RELATIVE_ARTIFACT,
    REFUSAL_SIDECAR_EVIDENCE,
    REFUSAL_UNENFORCED_ALLOWLIST,
    REFUSAL_UNREADABLE_BUILD_DIR,
    REFUSAL_VERIFIER_COMPOSE,
    REFUSAL_VERIFIER_MULTI_SERVICE,
    REFUSAL_WINDOWS,
    SKIP_CLAIM_CONFLICT,
    SKIP_IS_ROOT,
    SKIP_OVERLAPS_TESTS,
    SKIP_OVERLAPS_VERIFIER_LOGS,
    VERIFIER_PLAN_METADATA_KEY,
    VERIFIER_PLAN_VERSION,
    VerifierImageSource,
    VerifierPlan,
    resolve_verifier_plan,
)

SEPARATE = '[verifier]\nenvironment_mode = "separate"\n'
TWO_SERVICES = (
    "services:\n  main:\n    image: ${MAIN_IMAGE_NAME}\n  db:\n    image: busybox\n"
)
HARDENED = (
    "services:\n"
    "  main:\n"
    "    network_mode: none\n"
    "    init: true\n"
    "    pids_limit: 256\n"
    "    cap_drop: [ALL]\n"
    "    security_opt: ['no-new-privileges:true']\n"
)
HARDENED_KEYS: dict[str, Any] = {
    "init": True,
    "pids_limit": 256,
    "cap_drop": ["ALL"],
    "security_opt": ["no-new-privileges:true"],
}

# Python releases differ in how they write an IPv4-mapped address
# (``::ffff:1.2.3.4`` or ``::ffff:102:304``); the plan stores the one in use.
_MAPPED_ADDRESS = ip_address("::ffff:1.2.3.4").compressed
assert _MAPPED_ADDRESS in ("::ffff:1.2.3.4", "::ffff:102:304")


def _task(
    tmp_path: Path,
    toml: str,
    *,
    files: dict[str, str] | None = None,
    remove: tuple[str, ...] = (),
) -> HarborTask:
    """Load a task directory with ``files`` written and ``remove`` paths deleted.

    The base directory has ``environment/Dockerfile`` and ``tests/test.sh``.
    """
    task_dir = make_task(tmp_path, toml)
    for rel, content in (files or {}).items():
        (task_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (task_dir / rel).write_text(content, encoding="utf-8")
    for rel in remove:
        path = task_dir / rel
        shutil.rmtree(path) if path.is_dir() else path.unlink()
    return HarborTask(task_dir)


def _plan(task: HarborTask, **overrides: Any) -> VerifierPlan:
    plan = resolve_verifier_plan(task, **overrides)
    assert plan is not None
    return plan


def _service(plan: VerifierPlan) -> dict[str, Any]:
    """The single service of the plan's compose config, checked to round-trip."""
    assert set(ComposeConfig.model_validate(plan.compose).services) == {"default"}
    return plan.compose["services"]["default"]


@pytest.mark.parametrize(
    "toml", ["", '[verifier]\nenvironment_mode = "shared"\n'], ids=["default", "shared"]
)
def test_shared_verifier_has_no_plan(tmp_path: Path, toml: str) -> None:
    """A verifier that shares the agent's environment resolves to ``None``."""
    task = _task(tmp_path, toml)
    assert resolve_verifier_plan(task) is None
    assert VERIFIER_PLAN_METADATA_KEY not in (
        harbor_task_to_sample(task).metadata or {}
    )


@pytest.mark.parametrize(
    "toml,files,remove,source,docker_image,build_dir,builds",
    [
        # A beats B: an image in the verifier table wins over tests/Dockerfile.
        (
            '[environment]\ndocker_image = "agent:1"\n'
            '[verifier.environment]\ndocker_image = "grader:1"\n',
            {"tests/Dockerfile": "FROM scratch\n"},
            (),
            VerifierImageSource.IMAGE,
            "grader:1",
            "tests",
            False,
        ),
        # A compose file in tests/ does not change which image runs.
        (
            '[verifier.environment]\ndocker_image = "grader:1"\n',
            {"tests/docker-compose.yaml": HARDENED},
            (),
            VerifierImageSource.IMAGE,
            "grader:1",
            "tests",
            False,
        ),
        # B beats C: tests/Dockerfile wins over the agent's image.
        (
            '[environment]\ndocker_image = "agent:1"\n' + SEPARATE,
            {"tests/Dockerfile": "FROM scratch\n"},
            (),
            VerifierImageSource.TESTS_BUILD,
            None,
            "tests",
            True,
        ),
        # C with a prebuilt agent image, even when the table exists.
        (
            '[environment]\ndocker_image = "agent:1"\n[verifier.environment]\ncpus = 1\n',
            {},
            (),
            VerifierImageSource.AGENT_ENVIRONMENT,
            "agent:1",
            "environment",
            False,
        ),
        # C with a prebuilt agent image and no environment/ directory at all.
        (
            '[environment]\ndocker_image = "agent:1"\n' + SEPARATE,
            {},
            ("environment",),
            VerifierImageSource.AGENT_ENVIRONMENT,
            "agent:1",
            "environment",
            False,
        ),
        # C built from environment/Dockerfile.
        (
            SEPARATE,
            {},
            (),
            VerifierImageSource.AGENT_ENVIRONMENT,
            None,
            "environment",
            True,
        ),
    ],
    ids=[
        "A-over-B",
        "A-with-compose",
        "B-over-C",
        "C-image",
        "C-image-no-environment-dir",
        "C-build",
    ],
)
def test_image_precedence(
    tmp_path: Path,
    toml: str,
    files: dict[str, str],
    remove: tuple[str, ...],
    source: VerifierImageSource,
    docker_image: str | None,
    build_dir: str,
    builds: bool,
) -> None:
    """The image comes from the verifier table, then ``tests/``, then the agent."""
    task = _task(tmp_path, toml, files=files, remove=remove)
    plan = _plan(task)

    assert plan.refusals == []
    assert (plan.source, plan.docker_image) == (source, docker_image)
    assert plan.build_dir == str(task.task_dir / build_dir)
    assert plan.tests_bundled is (source is not VerifierImageSource.AGENT_ENVIRONMENT)

    service = _service(plan)
    if builds:
        assert service["build"] == {"context": plan.build_dir}
        assert service["image"] == image_tag(Path(plan.build_dir)) == plan.image_tag
    else:
        assert "build" not in service
        assert service["image"] == docker_image
        assert plan.image_tag is None
    if source is VerifierImageSource.AGENT_ENVIRONMENT:
        # Case C runs the very image the agent's environment runs.
        assert service["image"] == harbor_to_compose_config(task).services["main"].image


@pytest.mark.parametrize(
    "toml,network_mode,allowed_hosts,network",
    [
        # Public baseline, no-network verify phase.
        (
            '[verifier]\nnetwork_mode = "no-network"\n'
            '[verifier.environment]\nnetwork_mode = "public"\n',
            NetworkMode.NO_NETWORK,
            [],
            "none",
        ),
        # A verifier table does not inherit the agent's baseline.
        (
            '[environment]\nnetwork_mode = "no-network"\n[verifier.environment]\ncpus = 1\n',
            NetworkMode.PUBLIC,
            [],
            "project",
        ),
        # Without a table the baseline is the agent's.
        (
            '[environment]\nnetwork_mode = "no-network"\n' + SEPARATE,
            NetworkMode.NO_NETWORK,
            [],
            "none",
        ),
        # [agent].network_mode is not the verifier's concern.
        (
            '[agent]\nnetwork_mode = "no-network"\n' + SEPARATE,
            NetworkMode.PUBLIC,
            [],
            "project",
        ),
        (
            '[verifier.environment]\nnetwork_mode = "allowlist"\nallowed_hosts = ["a.com"]\n',
            NetworkMode.ALLOWLIST,
            ["a.com"],
            "project",
        ),
        # The phase policy replaces the baseline entirely, hosts included.
        (
            '[verifier]\nnetwork_mode = "allowlist"\nallowed_hosts = ["b.com"]\n'
            '[verifier.environment]\nnetwork_mode = "allowlist"\nallowed_hosts = ["a.com"]\n',
            NetworkMode.ALLOWLIST,
            ["b.com"],
            "project",
        ),
        # An allowlist that names no host allows no egress: no network, and
        # nothing left unenforced, host variables or not.
        (
            '[verifier.environment]\nnetwork_mode = "allowlist"\n'
            '[verifier.env]\nJUDGE_KEY = "${VERIFIER_PLAN_TEST_KEY}"\n',
            NetworkMode.ALLOWLIST,
            [],
            "none",
        ),
        (
            '[verifier]\nnetwork_mode = "allowlist"\nallowed_hosts = []\n'
            '[verifier.environment]\nnetwork_mode = "allowlist"\nallowed_hosts = ["a.com"]\n'
            '[verifier.environment.env]\nIMAGE_KEY = "${VERIFIER_PLAN_TEST_KEY}"\n',
            NetworkMode.ALLOWLIST,
            [],
            "none",
        ),
        # Blank entries name no host either.
        (
            '[verifier.environment]\nnetwork_mode = "allowlist"\n'
            'allowed_hosts = ["   ", "."]\n',
            NetworkMode.ALLOWLIST,
            [],
            "none",
        ),
        (
            '[verifier.environment]\nnetwork_mode = "allowlist"\n'
            'allowed_hosts = ["", "a.com"]\n',
            NetworkMode.ALLOWLIST,
            ["a.com"],
            "project",
        ),
        (
            '[verifier]\nnetwork_mode = "public"\n'
            '[verifier.environment]\nnetwork_mode = "no-network"\n',
            NetworkMode.PUBLIC,
            [],
            "project",
        ),
        # The deprecated boolean is migrated before the plan reads it.
        (
            "[verifier.environment]\nallow_internet = false\n",
            NetworkMode.NO_NETWORK,
            [],
            "none",
        ),
        # Hosts are stored in the task format's normal form; one that is
        # not a valid address or range is kept.
        (
            '[verifier]\nenvironment_mode = "separate"\nnetwork_mode = "allowlist"\n'
            'allowed_hosts = ["Example.COM.", "2001:0DB8:0:0::1", "::FFFF:1.2.3.4", '
            '"2001:DB8::/032", "10.1.2.3/8", "*.example.com"]\n',
            NetworkMode.ALLOWLIST,
            [
                "example.com",
                "2001:db8::1",
                _MAPPED_ADDRESS,
                "2001:db8::/32",
                "10.1.2.3/8",
                "*.example.com",
            ],
            "project",
        ),
    ],
    ids=[
        "public-baseline-no-network-phase",
        "table-does-not-inherit",
        "no-table-inherits",
        "agent-phase-ignored",
        "allowlist-baseline",
        "allowlist-phase-replaces-hosts",
        "allowlist-without-hosts",
        "empty-allowlist-phase-replaces-hosts",
        "only-blank-hosts",
        "blank-host-dropped",
        "public-phase-over-no-network",
        "legacy-allow-internet",
        "hosts-normalised",
    ],
)
def test_network_policy(
    tmp_path: Path,
    toml: str,
    network_mode: NetworkMode,
    allowed_hosts: list[str],
    network: str,
) -> None:
    """The verify-phase policy is the phase override, else the verifier baseline."""
    plan = _plan(_task(tmp_path, toml))

    assert (plan.network_mode, plan.allowed_hosts) == (network_mode, allowed_hosts)
    assert plan.network == network
    assert plan.allowlist_degraded is (
        network_mode is NetworkMode.ALLOWLIST and network == "project"
    )
    if network == "none":
        assert plan.unenforced_allowlist_host_vars == []
    # "project" leaves network_mode unset: the compose project's own network,
    # never Docker's shared default bridge.
    assert _service(plan).get("network_mode") == ("none" if network == "none" else None)


ALLOWLIST = (
    '[verifier]\nenvironment_mode = "separate"\n'
    'network_mode = "allowlist"\nallowed_hosts = ["api.example.com"]\n'
)


@pytest.mark.parametrize(
    "toml,host_vars",
    [
        (ALLOWLIST + '[verifier.env]\nMODE = "strict"\n', []),
        (
            ALLOWLIST + '[verifier.env]\nKEY = "${PLAN_TEST_KEY}"\n',
            ["PLAN_TEST_KEY"],
        ),
        # A default does not stop the host's value from being used.
        (
            ALLOWLIST
            + '[verifier.environment.env]\nKEY = "${PLAN_TEST_IMAGE_KEY:-x}"\n',
            ["PLAN_TEST_IMAGE_KEY"],
        ),
        (
            ALLOWLIST
            + '[verifier.env]\nB = "${PLAN_TEST_B}"\nSAME = "${PLAN_TEST_A}"\n'
            + '[verifier.environment.env]\nA = "${PLAN_TEST_A}"\n',
            ["PLAN_TEST_A", "PLAN_TEST_B"],
        ),
        # Without a table the container's environment is the agent's.
        (
            ALLOWLIST + '[environment.env]\nKEY = "${PLAN_TEST_AGENT_KEY}"\n',
            ["PLAN_TEST_AGENT_KEY"],
        ),
        # Host variables with an enforced policy are not the refused shape.
        ('[verifier.env]\nKEY = "${PLAN_TEST_KEY}"\n' + SEPARATE, []),
        (
            '[verifier]\nnetwork_mode = "no-network"\n'
            '[verifier.env]\nKEY = "${PLAN_TEST_KEY}"\n'
            '[verifier.environment]\nnetwork_mode = "allowlist"\nallowed_hosts = ["a.com"]\n',
            [],
        ),
    ],
    ids=[
        "allowlist-literal-env",
        "allowlist-verifier-env",
        "allowlist-container-env-default",
        "allowlist-both-tables",
        "allowlist-inherited-container-env",
        "public-with-host-vars",
        "no-network-phase-with-host-vars",
    ],
)
def test_unenforced_allowlist_with_host_variables(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    toml: str,
    host_vars: list[str],
) -> None:
    """An open-egress allowlist records the host variables the verifier would get."""
    # Recording the condition does not depend on the evaluator's opt-in.
    monkeypatch.setenv(ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR, "1")
    plan = _plan(_task(tmp_path, toml))

    assert plan.unenforced_allowlist_host_vars == host_vars
    if host_vars:
        assert plan.allowlist_degraded and plan.allowed_hosts
    # The loader decides, with the opt-in; the plan's own refusals do not.
    assert plan.refusals == []
    assert ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR in REFUSAL_UNENFORCED_ALLOWLIST


@pytest.mark.parametrize(
    "compose,refusals,network,hardening",
    [
        (HARDENED, [], "none", HARDENED_KEYS),
        # An overlay need not isolate the network.
        (
            "services:\n  main:\n    cap_drop: [NET_RAW]\n",
            [],
            "project",
            {"init": True, "cap_drop": ["NET_RAW"]},
        ),
        ("services:\n  main:\n", [], "project", {"init": True}),
        (
            HARDENED + "    privileged: true\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        (
            "services:\n  main:\n    network_mode: host\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        (
            "services:\n  main:\n    security_opt: ['seccomp:unconfined']\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        (
            "services:\n  grader:\n    init: true\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        (
            HARDENED + "volumes:\n  data: {}\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        ("services: [", [REFUSAL_VERIFIER_COMPOSE], "project", {}),
        (TWO_SERVICES, [REFUSAL_VERIFIER_MULTI_SERVICE], "project", {}),
        # Values that loosen the container are not hardening.
        (
            "services:\n  main:\n    init: false\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        (
            "services:\n  main:\n    pids_limit: -1\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        # A repeated key would let the later value replace the restriction.
        (
            "services:\n  main:\n    network_mode: none\n  main:\n    init: true\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        (
            "services:\n  main:\n    network_mode: none\n"
            "services:\n  main:\n    init: true\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        # A key tagged ``!!value`` is built into the same string as the plain
        # key, so it is a repeat of it.
        (
            "services:\n  main:\n    network_mode: none\n"
            "  !!value main:\n    init: true\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        (
            "services:\n  main:\n    pids_limit: 64\n    !!value pids_limit: 4000000\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        (
            "services:\n  main:\n    network_mode: none\n"
            "!!value services:\n  main:\n    init: true\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        (
            "version: [3, 9]\n" + HARDENED,
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        ('version: "3.9"\n' + HARDENED, [], "none", HARDENED_KEYS),
        # Limits Compose would read as no limit.
        (
            "services:\n  main:\n    pids_limit: 18446744073709551615\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        (
            "services:\n  main:\n    pids_limit: 0\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        # Values the YAML parser itself fails on.
        (
            "services:\n  main:\n    pids_limit: !!int ''\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        (
            "services:\n  main:\n    init: !!timestamp someday\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        # A merge key is refused wherever it is and however it is written.
        (
            "services:\n  main:\n    <<: {pids_limit: 64}\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        (
            "services:\n  main:\n    <<: [{cap_drop: [ALL]}, {cap_drop: []}]\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        (
            "services:\n  main:\n    !!merge pids_limit: {pids_limit: 512}\n    pids_limit: 64\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        (
            "services:\n  main:\n    <<: &a {<<: *a}\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        (
            "services:\n  <<: {main: {pids_limit: 64}}\n",
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
        # Nesting too deep to parse.
        (
            "services: " + "[" * 600 + "0" + "]" * 600,
            [REFUSAL_VERIFIER_COMPOSE],
            "project",
            {},
        ),
    ],
    ids=[
        "hardened",
        "hardened-with-network",
        "empty-main",
        "extra-key",
        "other-network-mode",
        "other-security-opt",
        "service-not-main",
        "top-level-key",
        "not-yaml",
        "two-services",
        "init-false",
        "pids-limit-unlimited",
        "repeated-service",
        "repeated-services-mapping",
        "repeated-service-as-value-tag",
        "repeated-key-as-value-tag",
        "repeated-services-mapping-as-value-tag",
        "version-not-a-string",
        "version-string",
        "pids-limit-too-large",
        "pids-limit-zero",
        "malformed-int",
        "malformed-timestamp",
        "merge-key",
        "merge-list-sets-a-key-twice",
        "merge-key-under-another-name",
        "merge-of-itself",
        "merge-above-main",
        "nested-too-deep",
    ],
)
@pytest.mark.parametrize("explicit_image", [False, True], ids=["B", "A"])
def test_tests_compose_file_is_a_hardening_overlay_or_refused(
    tmp_path: Path,
    explicit_image: bool,
    compose: str,
    refusals: list[str],
    network: str,
    hardening: dict[str, Any],
) -> None:
    """A compose file may only harden ``main``, over the image of case A or B."""
    files = {"tests/docker-compose.yaml": compose}
    if explicit_image:
        toml = '[verifier.environment]\ndocker_image = "grader:1"\n'
    else:
        toml = SEPARATE
        files["tests/Dockerfile"] = "FROM scratch\n"
    task = _task(tmp_path, toml, files=files)
    plan = _plan(task)

    assert plan.source is (
        VerifierImageSource.IMAGE if explicit_image else VerifierImageSource.TESTS_BUILD
    )
    assert plan.refusals == refusals
    assert plan.network == network
    # The declared policy is kept; only how it is applied changes.
    assert plan.network_mode is NetworkMode.PUBLIC
    service = _service(plan)
    assert service.get("network_mode") == ("none" if network == "none" else None)
    carried = {
        key: service[key]
        for key in ("init", "pids_limit", "cap_drop", "security_opt")
        if key in service
    }
    assert carried == (hardening or {"init": True})
    if explicit_image:
        assert service["image"] == "grader:1"
        assert "build" not in service
    else:
        assert service["build"] == {"context": str(task.paths.tests_dir)}


@pytest.mark.parametrize(
    "toml,files,remove,refusals",
    [
        (SEPARATE, {}, ("tests/test.sh",), [REFUSAL_MISSING_TEST_SCRIPT]),
        # Nothing to run: no image is named and environment/ has no Dockerfile.
        (SEPARATE, {}, ("environment/Dockerfile",), [REFUSAL_NO_IMAGE]),
        # Bundled tests need no tests/test.sh on the host.
        (SEPARATE, {"tests/Dockerfile": "FROM scratch\n"}, ("tests/test.sh",), []),
        # An overlay hardens a Dockerfile build; alone it defines no image.
        (
            SEPARATE,
            {"tests/docker-compose.yaml": HARDENED},
            (),
            [REFUSAL_VERIFIER_COMPOSE],
        ),
        # Case C never takes the agent's compose file, whatever it holds.
        (
            SEPARATE,
            {"environment/docker-compose.yaml": HARDENED},
            (),
            [REFUSAL_VERIFIER_COMPOSE],
        ),
        (
            SEPARATE,
            {"environment/docker-compose.yaml": TWO_SERVICES},
            (),
            [REFUSAL_VERIFIER_MULTI_SERVICE],
        ),
        # The agent's compose file is not the verifier's in cases A and B.
        (
            SEPARATE,
            {
                "environment/docker-compose.yaml": TWO_SERVICES,
                "tests/Dockerfile": "FROM scratch\n",
            },
            (),
            [],
        ),
        (
            '[verifier.environment]\ndocker_image = "grader:1"\n',
            {"environment/docker-compose.yaml": TWO_SERVICES},
            (),
            [],
        ),
        (
            '[[verifier.collect]]\ncommand = "dump"\nservice = "db"\n' + SEPARATE,
            {},
            (),
            [REFUSAL_SIDECAR_EVIDENCE],
        ),
        (
            'artifacts = [{ source = "/data", service = "db" }]\n' + SEPARATE,
            {},
            (),
            [REFUSAL_SIDECAR_EVIDENCE],
        ),
        # Naming the main service is not sidecar evidence.
        (
            'artifacts = [{ source = "/data", service = "main" }]\n'
            '[[verifier.collect]]\ncommand = "dump"\nservice = "main"\n' + SEPARATE,
            {},
            (),
            [],
        ),
        (
            '[verifier.environment]\ndocker_image = "grader:1"\nos = "windows"\n',
            {},
            (),
            [REFUSAL_WINDOWS],
        ),
        # Case C: an os the verifier table did not set is the agent's...
        (
            '[environment]\nos = "windows"\n[verifier.environment]\ncpus = 1\n',
            {},
            (),
            [REFUSAL_WINDOWS],
        ),
        # ...and one it did set is kept.
        (
            '[environment]\nos = "windows"\n[verifier.environment]\nos = "linux"\n',
            {},
            (),
            [],
        ),
        # Cases A and B do not take the agent's os.
        (
            '[environment]\nos = "windows"\n[verifier.environment]\ncpus = 1\n',
            {"tests/Dockerfile": "FROM scratch\n"},
            (),
            [],
        ),
        (
            'artifacts = ["out/result.json"]\n' + SEPARATE,
            {},
            (),
            [REFUSAL_RELATIVE_ARTIFACT],
        ),
        (
            'artifacts = ["out", { source = "/data", service = "db" }]\n' + SEPARATE,
            {"environment/docker-compose.yaml": TWO_SERVICES},
            ("tests/test.sh",),
            [
                REFUSAL_SIDECAR_EVIDENCE,
                REFUSAL_VERIFIER_MULTI_SERVICE,
                REFUSAL_MISSING_TEST_SCRIPT,
                REFUSAL_RELATIVE_ARTIFACT,
            ],
        ),
    ],
    ids=[
        "C-without-test-script",
        "C-without-image",
        "B-without-test-script",
        "B-compose-without-dockerfile",
        "C-compose-environment",
        "C-compose-environment-two-services",
        "B-with-agent-compose",
        "A-with-agent-compose",
        "sidecar-hook-only",
        "sidecar-artifact-only",
        "main-service-named",
        "windows-table",
        "windows-inherited-in-C",
        "linux-set-in-C",
        "windows-not-inherited-in-B",
        "relative-artifact",
        "several",
    ],
)
def test_refusals_are_recorded_not_raised(
    tmp_path: Path,
    toml: str,
    files: dict[str, str],
    remove: tuple[str, ...],
    refusals: list[str],
) -> None:
    """Unsupported verifier shapes are listed on the plan and loading goes on."""
    task = _task(tmp_path, toml, files=files, remove=remove)
    assert _plan(task).refusals == refusals
    # Nothing acts on refusals yet: the sample is still built.
    assert harbor_task_to_sample(task).metadata is not None


@pytest.mark.parametrize("name,kept", [("caf\u00e9", True), ("cafe\u0301", False)])
@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("verifier_image", ["", 'docker_image = "python:3.12"\n'])
def test_build_directory_docker_would_read_as_another_is_a_refusal(
    tmp_path: Path, name: str, kept: bool, linked: bool, verifier_image: str
) -> None:
    """The refusal is stored with the sample, which ``harbor()`` reads it from.

    The task converts: its agent runs a prebuilt image, so only ``tests/`` is
    built. The name is that of the directory above the task, or of one in the task
    that ``tests/`` links to.
    """
    parent = tmp_path / ("parent" if linked else name)
    parent.mkdir()
    toml = '[environment]\ndocker_image = "python:3.12"\n'
    toml += f"[verifier.environment]\ncpus = 1\n{verifier_image}"
    task = _task(parent, toml, files={"tests/Dockerfile": "FROM scratch\n"})
    if linked:
        (task.task_dir / "tests").rename(task.task_dir / name)
        (task.task_dir / "tests").symlink_to(task.task_dir / name)
    metadata = harbor_task_to_sample(task).metadata
    assert metadata is not None
    expected = [] if kept or verifier_image else [REFUSAL_BUILD_PATH]
    assert metadata["verifier_plan"]["refusals"] == expected


@pytest.mark.parametrize(
    ("entries", "refused"),
    [
        pytest.param({"": "v"}, [""], id="empty-name"),
        pytest.param({"A=B": "v"}, ["A=B"], id="equals-in-name"),
        pytest.param({"A ": "v"}, ["A "], id="name-ends-in-space"),
        pytest.param({"A\n": "v"}, ["A\n"], id="name-ends-in-newline"),
        pytest.param({"<<": "v"}, ["<<"], id="merge-key-name"),
        pytest.param({"A": "="}, ["A"], id="equals-value"),
        pytest.param({"A": "<<"}, ["A"], id="merge-key-value"),
        pytest.param({"A": "${UNSET_HERE:-=}"}, ["A"], id="equals-default"),
        pytest.param({"A": "0000-00-00"}, ["A"], id="date-yaml-cannot-load"),
        pytest.param({"2024-02-30": "v"}, ["2024-02-30"], id="date-name"),
        pytest.param({"A": "0x_"}, ["A"], id="number-yaml-cannot-load"),
        pytest.param({"A": "a\0b"}, ["A"], id="nul-in-value"),
        pytest.param({"A\0B": "v"}, ["A\0B"], id="nul-in-name"),
        pytest.param(
            {f"V{i}": "x" * 100_000 for i in range(11)},
            sorted(f"V{i}" for i in range(11)),
            id="too-large-together",
        ),
        pytest.param({"A": "x" * (128 * 1024 - 2)}, ["A"], id="entry-at-the-limit"),
        pytest.param({"B": "=", "A ": "v", "OK": "v"}, ["A ", "B"], id="several"),
        # The other side of each condition.
        pytest.param(
            {
                " A": "v",
                "A B": "v",
                "<<x": "v",
                "$A": "v",
                "B": "==",
                "C": "a=b",
                "D": "<<x",
                "E": "",
                "F": "x" * (128 * 1024 - 3),
                "G": "2024-01-15",
                "H": "0x10",
                "I": "~",
                "J": "yes",
                "K": "1e3",
                **{f"V{i}": "x" * 90_000 for i in range(10)},
            },
            [],
            id="near-misses",
        ),
        # A value read from the host is given to the test script instead.
        pytest.param({"A=B": "${HOST_VALUE}"}, [], id="host-value"),
    ],
)
def test_container_env_that_cannot_be_set_is_a_refusal(
    tmp_path: Path, entries: dict[str, str], refused: list[str]
) -> None:
    """Such an entry would stop the verifier's container, or arrive changed."""
    toml = SEPARATE + "[verifier.environment.env]\n"
    toml += "".join(f"{json.dumps(k)} = {json.dumps(v)}\n" for k, v in entries.items())

    refusals = _plan(_task(tmp_path, toml)).refusals

    expected = f"{REFUSAL_CONTAINER_ENV}: {', '.join(repr(n) for n in refused)}"
    assert refusals == ([expected] if refused else [])


@pytest.mark.parametrize(
    "toml,overrides,expected",
    [
        # Declared memory is raised to the 6 GiB floor.
        (
            "[verifier.environment]\ncpus = 2\nmemory_mb = 4096\ngpus = 1\nstorage_mb = 10\n",
            {},
            (2.0, 6144, 1, 10),
        ),
        ("[verifier.environment]\nmemory_mb = 8192\n", {}, (None, 8192, None, None)),
        # Overrides win as given, below the floor too.
        (
            "[verifier.environment]\ncpus = 2\nmemory_mb = 8192\n",
            {"override_cpus": 4, "override_memory_mb": 2048, "override_gpus": 2},
            (4.0, 2048, 2, None),
        ),
        # A table that declares nothing does not inherit the agent's resources.
        (
            "[environment]\ncpus = 8\nmemory_mb = 16384\n[verifier.environment]\n",
            {},
            (None, None, None, None),
        ),
        # Without a table the verifier is sized like the agent.
        (
            "[environment]\ncpus = 8\nmemory_mb = 16384\nstorage_mb = 5\n" + SEPARATE,
            {},
            (8.0, 16384, None, 5),
        ),
    ],
    ids=["floor", "above-floor", "overrides", "empty-table", "inherited"],
)
def test_resources(
    tmp_path: Path,
    toml: str,
    overrides: dict[str, int],
    expected: tuple[float | None, int | None, int | None, int | None],
) -> None:
    """Resources follow the effective config, the overrides and the memory floor."""
    plan = _plan(_task(tmp_path, toml), **overrides)
    cpus, memory_mb, gpus, _ = expected

    assert (plan.cpus, plan.memory_mb, plan.gpus, plan.storage_mb) == expected
    service = _service(plan)
    assert service.get("cpus") == cpus
    assert service.get("mem_limit") == (f"{memory_mb}m" if memory_mb else None)
    assert ("deploy" in service) is bool(gpus)


IMPLICIT = ("/logs/artifacts", None)


@pytest.mark.parametrize(
    "artifacts,expected",
    [
        ("[]", [IMPLICIT]),
        # Sources get one leading slash and no trailing one, and anything that
        # could touch the tests or the reward directory is skipped.
        (
            '["/app/out.json", "/tests/data", "/logs", "/logs/verifier/x", "/", '
            '"/testsuite", "//tests", "///logs/verifier/", "/data/"]',
            [
                IMPLICIT,
                ("/app/out.json", None),
                ("/tests/data", SKIP_OVERLAPS_TESTS),
                ("/logs", SKIP_OVERLAPS_VERIFIER_LOGS),
                ("/logs/verifier/x", SKIP_OVERLAPS_VERIFIER_LOGS),
                ("/", SKIP_IS_ROOT),
                ("/testsuite", None),
                ("/tests", SKIP_OVERLAPS_TESTS),
                ("/logs/verifier", SKIP_OVERLAPS_VERIFIER_LOGS),
                ("/data", None),
            ],
        ),
        # The task's own entry for the directory replaces the implicit one.
        (
            '[{ source = "/logs/artifacts/", exclude = ["*.log"] }, "/app"]',
            [IMPLICIT, ("/app", None)],
        ),
        # Only when it names the directory as written: another spelling
        # comes after the implicit entry, which has the claim.
        (
            '[{ source = "/logs/./artifacts", exclude = ["*.tmp"] }, "//logs/artifacts"]',
            [
                IMPLICIT,
                ("/logs/artifacts", SKIP_CLAIM_CONFLICT),
                ("/logs/artifacts", SKIP_CLAIM_CONFLICT),
            ],
        ),
        # Another service's /logs/artifacts is not the implicit entry, and it
        # claims the destination the implicit entry already has.
        (
            '[{ source = "/logs/artifacts", service = "db" }]',
            [IMPLICIT, ("/logs/artifacts", SKIP_CLAIM_CONFLICT)],
        ),
        # Two sources, one destination: the first keeps it.
        (
            '[{ source = "/a", destination = "out" }, { source = "/b", destination = "out" }]',
            [IMPLICIT, ("/a", None), ("/b", SKIP_CLAIM_CONFLICT)],
        ),
        # Destinations nest in either direction.
        (
            '[{ source = "/a", destination = "out/sub" }, { source = "/b", destination = "out" }, '
            '{ source = "/c", destination = "out/sub/deeper" }]',
            [
                IMPLICIT,
                ("/a", None),
                ("/b", SKIP_CLAIM_CONFLICT),
                ("/c", SKIP_CLAIM_CONFLICT),
            ],
        ),
        # A destination equal to the place another entry's source mirrors to.
        (
            '["/app/out", { source = "/data", destination = "app/out" }]',
            [IMPLICIT, ("/app/out", None), ("/data", SKIP_CLAIM_CONFLICT)],
        ),
        (
            '[{ source = "/data", destination = "logs/artifacts/extra" }]',
            [IMPLICIT, ("/data", SKIP_CLAIM_CONFLICT)],
        ),
        # Only claims collide: nested sources with claims that do not nest
        # are all kept, in the task's order, whichever comes first.
        (
            '[{ source = "/app/sub", destination = "b" }, { source = "/app", destination = "a" }, '
            '{ source = "/application", destination = "c" }]',
            [IMPLICIT, ("/app/sub", None), ("/app", None), ("/application", None)],
        ),
        (
            '[{ source = "/app", exclude = ["sub"] }, '
            '{ source = "/app/sub", destination = "sub-copy" }]',
            [IMPLICIT, ("/app", None), ("/app/sub", None)],
        ),
        # Without destinations the claims are the sources, so nested or equal
        # sources collide, exclusions or not.
        (
            '[{ source = "/app", exclude = ["sub"] }, "/app/sub", "/app", "/data/x", "/data"]',
            [
                IMPLICIT,
                ("/app", None),
                ("/app/sub", SKIP_CLAIM_CONFLICT),
                ("/app", SKIP_CLAIM_CONFLICT),
                ("/data/x", None),
                ("/data", SKIP_CLAIM_CONFLICT),
            ],
        ),
        # A skipped entry claims nothing: "/" does not shadow what follows.
        (
            '["/", "/tests", { source = "/a", destination = "tests" }, "/tests/x"]',
            [
                IMPLICIT,
                ("/", SKIP_IS_ROOT),
                ("/tests", SKIP_OVERLAPS_TESTS),
                ("/a", None),
                ("/tests/x", SKIP_OVERLAPS_TESTS),
            ],
        ),
    ],
    ids=[
        "none",
        "normalised-and-protected",
        "explicit-convention-entry",
        "convention-entry-spelled-differently",
        "sidecar-convention-entry",
        "shared-destination",
        "nested-destinations",
        "destination-equals-mirrored-source",
        "destination-inside-convention-dir",
        "child-then-parent-sources-distinct-destinations",
        "parent-with-exclude-then-child-distinct-destinations",
        "equal-and-nested-source-claims",
        "skipped-entries-claim-nothing",
    ],
)
def test_planned_artifacts(
    tmp_path: Path, artifacts: str, expected: list[tuple[str, str | None]]
) -> None:
    """``/logs/artifacts`` leads; unsafe and colliding entries are marked skipped."""
    plan = _plan(_task(tmp_path, f"artifacts = {artifacts}\n{SEPARATE}"))
    assert [(a.source, a.skip_reason) for a in plan.artifacts] == expected


@pytest.mark.parametrize("value", ["7", '"overlaps /tests"'], ids=["int", "string"])
def test_task_cannot_set_an_artifact_skip_reason(tmp_path: Path, value: str) -> None:
    """A ``skip_reason`` key on a task's entry is not the plan's field."""
    toml = (
        f'artifacts = [{{ source = "/app", exclude = ["*.log"], skip_reason = {value} }}]\n'
        + SEPARATE
    )
    metadata = harbor_task_to_sample(_task(tmp_path, toml)).metadata or {}
    plan = VerifierPlan.model_validate(metadata[VERIFIER_PLAN_METADATA_KEY])

    kept = plan.artifacts[1]
    assert (kept.source, kept.exclude, kept.skip_reason) == ("/app", ["*.log"], None)
    assert kept.model_extra == {}


def test_explicit_convention_entry_keeps_its_exclusions(tmp_path: Path) -> None:
    """The task's own ``/logs/artifacts`` entry is used as written."""
    toml = (
        'artifacts = ["/app", { source = "/logs/artifacts/", exclude = ["*.log"], '
        'service = "main" }]\n' + SEPARATE
    )
    plan = _plan(_task(tmp_path, toml))

    assert [a.source for a in plan.artifacts] == ["/app", "/logs/artifacts"]
    kept = plan.artifacts[1]
    assert (kept.exclude, kept.service, kept.skip_reason) == (["*.log"], "main", None)
    assert plan.refusals == []


def test_plan_round_trips_through_sample_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stored plan is JSON, rebuilds equal, and holds no host values."""
    monkeypatch.setenv("VERIFIER_PLAN_TEST_KEY", "host-secret-value")
    monkeypatch.delenv("VERIFIER_PLAN_TEST_UNSET", raising=False)
    toml = "\n".join(
        [
            'artifacts = ["/app/out.json", { source = "/tests", exclude = ["*.pyc"] }]',
            "[environment]",
            "build_timeout_sec = 900",
            "[verifier]",
            "timeout_sec = 120",
            "user = 1000",
            'network_mode = "allowlist"',
            'allowed_hosts = ["api.example.com"]',
            "[verifier.env]",
            'JUDGE_KEY = "${VERIFIER_PLAN_TEST_KEY}"',
            "[verifier.environment]",
            "build_timeout_sec = 30",
            'workdir = "/tests/judge"',
            "memory_mb = 1024",
            "[verifier.environment.env]",
            'IMAGE_KEY = "${VERIFIER_PLAN_TEST_KEY}"',
            'MISSING = "${VERIFIER_PLAN_TEST_UNSET}"',
        ]
    )
    task = _task(tmp_path, toml, files={"tests/Dockerfile": "FROM scratch\n"})

    metadata = harbor_task_to_sample(
        task,
        override_cpus=3,
        host_env_allow=frozenset(
            {"VERIFIER_PLAN_TEST_KEY", "VERIFIER_PLAN_TEST_UNSET"}
        ),
    ).metadata
    assert metadata is not None
    stored = json.dumps(metadata[VERIFIER_PLAN_METADATA_KEY])
    plan = VerifierPlan.model_validate(json.loads(stored))

    assert plan == resolve_verifier_plan(task, override_cpus=3)
    assert json.loads(stored)["version"] == plan.version == VERIFIER_PLAN_VERSION == 1
    # No host value anywhere: not in the plan, nor in the rest of the metadata.
    assert "host-secret-value" not in stored
    assert "host-secret-value" not in json.dumps(metadata)
    assert plan.env_raw == {"JUDGE_KEY": "${VERIFIER_PLAN_TEST_KEY}"}
    assert plan.container_env_raw == {
        "IMAGE_KEY": "${VERIFIER_PLAN_TEST_KEY}",
        "MISSING": "${VERIFIER_PLAN_TEST_UNSET}",
    }
    assert plan.unenforced_allowlist_host_vars == [
        "VERIFIER_PLAN_TEST_KEY",
        "VERIFIER_PLAN_TEST_UNSET",
    ]
    assert "environment" not in _service(plan)
    assert (plan.user, plan.timeout_sec, plan.workdir) == ("1000", 120, "/tests/judge")
    # The start limit is the task environment's, not the verifier table's.
    assert plan.start_timeout_sec == 900
    assert (plan.cpus, plan.memory_mb) == (3.0, 6144)
    assert plan.allowlist_degraded is True
    assert plan.artifacts[2].skip_reason == SKIP_OVERLAPS_TESTS
    assert plan.artifacts[2].exclude == ["*.pyc"]


HEALTHCHECK = '[environment.healthcheck]\ncommand = "true"\n'


@pytest.mark.parametrize(
    "toml,files,source",
    [
        (
            HEALTHCHECK + '[verifier.environment.healthcheck]\ncommand = "true"\n',
            {"tests/Dockerfile": "FROM scratch\n"},
            VerifierImageSource.TESTS_BUILD,
        ),
        (HEALTHCHECK + SEPARATE, {}, VerifierImageSource.AGENT_ENVIRONMENT),
    ],
    ids=["B", "C"],
)
def test_verifier_service_has_no_healthcheck(
    tmp_path: Path, toml: str, files: dict[str, str], source: VerifierImageSource
) -> None:
    """A task.toml healthcheck gates the agent's service, never the verifier's."""
    task = _task(tmp_path, toml, files=files)
    plan = _plan(task)

    assert plan.source is source
    assert "healthcheck" not in _service(plan)
    assert "healthcheck" not in plan.model_dump()
    assert harbor_to_compose_config(task).services["main"].healthcheck is not None


@pytest.mark.parametrize(
    "toml,files,hashed",
    [
        # Shared mode with a prebuilt image: no tag is needed.
        ('[environment]\ndocker_image = "agent:1"\n', {}, []),
        # A: the image is named, so tests/ is not read.
        (
            '[verifier.environment]\ndocker_image = "grader:1"\n',
            {"tests/Dockerfile": "FROM scratch\n"},
            ["environment"],
        ),
        # B: one tag for the agent's build, one for the build from tests/.
        (SEPARATE, {"tests/Dockerfile": "FROM scratch\n"}, ["environment", "tests"]),
        # C with a prebuilt agent image: nothing is built.
        ('[environment]\ndocker_image = "agent:1"\n' + SEPARATE, {}, []),
        # C built from environment/: the agent's tag is reused, not recomputed.
        (SEPARATE, {}, ["environment"]),
        # A compose file alone in tests/ builds nothing, so tests/ is not
        # hashed (the plan carries a refusal).
        (
            SEPARATE,
            {"tests/docker-compose.yaml": "services:\n  main:\n    image: foo\n"},
            ["environment"],
        ),
    ],
    ids=["shared-image", "A", "B", "C-image", "C-build", "B-compose-only"],
)
def test_build_directory_is_hashed_only_for_an_image_that_is_built(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    toml: str,
    files: dict[str, str],
    hashed: list[str],
) -> None:
    """Loading hashes a build directory only to tag an image built from it."""
    calls: list[str] = []

    def counting_hash(environment_dir: Path, **kwargs: Any) -> str:
        calls.append(environment_dir.name)
        return environment_content_hash(environment_dir, **kwargs)

    monkeypatch.setattr(
        "inspect_harbor._harbor.converters.environment_content_hash", counting_hash
    )
    task = _task(tmp_path, toml, files=files)

    sample = harbor_task_to_sample(task)

    assert calls == hashed
    stored = (sample.metadata or {}).get(VERIFIER_PLAN_METADATA_KEY)
    if stored is not None:
        # The plan resolved alone, with no tag handed in, is the same plan.
        plan = VerifierPlan.model_validate(stored)
        assert plan == resolve_verifier_plan(task)
        # A service is given a content-hash image only with a build for it.
        service = _service(plan)
        assert ("build" in service) == (plan.image_tag is not None)
        assert service.get("image") == (plan.docker_image or plan.image_tag)


def _fail_hashing(
    task: HarborTask, monkeypatch: pytest.MonkeyPatch, directory: str, failure: str
) -> None:
    """Make hashing ``directory`` of ``task`` fail, for real where that is cheap.

    ``unreadable`` removes read permission from a file in it. ``bad-name``
    adds a file whose name is not valid UTF-8. ``too-large`` stands in for a
    file of 4 GiB or more, which the hash cannot encode.
    """
    if failure == "bad-name":
        try:
            # The name of the byte ``\xff`` on a POSIX host; a lone surrogate
            # on a Windows host, where names are UTF-16.
            (task.task_dir / directory / "bad\udcff.bin").write_bytes(b"x")
        except OSError:
            pytest.skip("the filesystem refuses a file name that is not UTF-8")
        return
    if failure == "unreadable":
        if not hasattr(os, "geteuid"):
            pytest.skip("a file's mode does not stop its owner reading it on Windows")
        if os.geteuid() == 0:
            pytest.skip("root reads files whatever their mode")
        blocked = task.task_dir / directory / "blocked.bin"
        blocked.write_bytes(b"x")
        blocked.chmod(0)
        return

    def hash_or_overflow(environment_dir: Path, **kwargs: Any) -> str:
        if environment_dir.name == directory:
            raise OverflowError("int too big to convert")
        return environment_content_hash(environment_dir, **kwargs)

    monkeypatch.setattr(
        "inspect_harbor._harbor.converters.environment_content_hash", hash_or_overflow
    )


@pytest.mark.parametrize("failure", ["unreadable", "bad-name", "too-large"])
@pytest.mark.parametrize(
    "toml,files,directory,other_refusals",
    [
        (SEPARATE, {"tests/Dockerfile": "FROM scratch\n"}, "tests", []),
        # C is reached without the agent hashing environment/ when the task's
        # own compose file names its image and the run grants that name.
        (
            SEPARATE,
            {
                "environment/docker-compose.yaml": "services:\n  main:\n    image: busybox\n"
            },
            "environment",
            [REFUSAL_VERIFIER_COMPOSE],
        ),
    ],
    ids=["B", "C"],
)
def test_build_directory_that_cannot_be_hashed_is_a_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    toml: str,
    files: dict[str, str],
    directory: str,
    other_refusals: list[str],
    failure: str,
) -> None:
    """The task still loads; its plan has no tag and says why."""
    task = _task(tmp_path, toml, files=files)
    _fail_hashing(task, monkeypatch, directory, failure)

    sample = harbor_task_to_sample(task, compose_allow=frozenset({"image-tags"}))
    plan = VerifierPlan.model_validate(
        (sample.metadata or {})[VERIFIER_PLAN_METADATA_KEY]
    )

    assert plan.build_dir == str(task.task_dir / directory)
    assert plan.image_tag is None
    assert "image" not in _service(plan)
    assert plan.refusals[:-1] == other_refusals
    assert plan.refusals[-1].startswith(REFUSAL_UNREADABLE_BUILD_DIR + ": ")
    assert plan == resolve_verifier_plan(task)


def test_verifier_cpus_too_large_for_a_float_is_a_refusal(tmp_path: Path) -> None:
    """The task loads without the value; an override replaces it."""
    huge = "1" + "0" * 309
    toml = f'[verifier.environment]\ndocker_image = "grader:1"\ncpus = {huge}\n'
    task = _task(tmp_path, toml)

    plan = _plan(task)
    assert plan.refusals == [REFUSAL_CPUS]
    assert plan.cpus is None
    assert harbor_task_to_sample(task).metadata is not None
    overridden = resolve_verifier_plan(task, override_cpus=2)
    assert overridden is not None
    assert (overridden.refusals, overridden.cpus) == ([], 2.0)


def test_agent_build_directory_that_cannot_be_hashed_still_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the plan turns the failure into a refusal, not the agent's config."""
    task = _task(tmp_path, SEPARATE)
    _fail_hashing(task, monkeypatch, "environment", "too-large")

    plan = _plan(task)
    assert plan.source is VerifierImageSource.AGENT_ENVIRONMENT
    assert plan.refusals == [REFUSAL_UNREADABLE_BUILD_DIR + ": a file is too large"]
    with pytest.raises(OverflowError):
        harbor_task_to_sample(task)
