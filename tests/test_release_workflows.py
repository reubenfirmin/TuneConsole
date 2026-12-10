"""Enforce the publication boundary across the reusable workflow graph."""
from pathlib import Path
from functools import cache
import json
import os
import subprocess

import pytest

import yaml

ROOT = Path(__file__).parents[1]


@cache
def workflow(name):
    return yaml.load((ROOT / f".github/workflows/{name}.yml").read_text(), Loader=yaml.BaseLoader)


def test_ordinary_ci_has_one_event_owner_and_cannot_cancel_tag_releases():
    for name in ("ci",):
        definition = workflow(name)
        assert "push" not in definition["on"]
        assert set(definition["on"]) == {"pull_request"}
        concurrency = definition["concurrency"]
        assert "github.event_name" in concurrency["group"]
        assert "github.event.pull_request.number || github.ref" in concurrency["group"]
        assert concurrency["cancel-in-progress"] == "true"
    assert workflow("release")["on"]["push"] == {"tags": ["v*"]}
    assert set(workflow("release")["on"]["workflow_dispatch"]["inputs"]) == {"tag", "source_run"}
    assert "concurrency" not in workflow("release")
    assert set(workflow("container")["on"]) == {"workflow_dispatch", "workflow_call"}


def test_only_coordinator_can_publish_and_every_required_platform_blocks_promotion():
    release = workflow("release")
    promote = release["jobs"]["promote"]
    assert set(promote["needs"]) == {"version", "preflight", "candidates"}
    for name in promote["needs"]:
        assert f"needs.{name}.result == 'success'" in promote["if"]
    candidates = release["jobs"]["candidates"]
    assert candidates["needs"] == "version"
    assert set(release["jobs"]["preflight"]["needs"]) == {"version", "candidates"}
    assert set(workflow("prepared-candidates")["jobs"]["provenance"]["needs"]) == {"wheel", "flatpak", "macos", "containers"}
    assert promote["concurrency"] == {"group": "release-production", "cancel-in-progress": "false"}
    for name in ("macos", "container", "flatpak"):
        definition = workflow(name)
        assert "workflow_call" in definition["on"]
        assert "tags" not in definition["on"].get("push", {})
        content = (ROOT / f".github/workflows/{name}.yml").read_text()
        assert "action-gh-release" not in content
        assert "pages deploy" not in content and ":latest" not in content


def test_release_does_not_restart_unit_or_browser_suites():
    jobs = workflow("release")["jobs"]
    assert all(job.get("uses") != "./.github/workflows/ci.yml" for job in jobs.values())
    assert all("pytest" not in step.get("run", "")
               for job in jobs.values() for step in job.get("steps", []))
    ci = workflow("ci")
    assert "push" not in ci["on"]
    assert "pull_request" in ci["on"]


def test_publication_retry_checks_the_original_builds_and_reuses_their_artifacts():
    release = workflow("release")
    inputs = release["on"]["workflow_dispatch"]["inputs"]
    assert inputs["tag"]["required"] == "true"
    assert inputs["source_run"]["required"] == "false"
    jobs = release["jobs"]
    for name in ("wheel", "flatpak", "macos", "containers"):
        assert name not in jobs
    checkout = jobs["version"]["steps"][0]
    assert checkout["with"]["ref"] == "${{ inputs.tag && format('refs/tags/{0}', inputs.tag) || github.ref }}"
    verify = next(step for step in jobs["candidates"]["steps"]
                  if "release_candidates.py" in step.get("run", ""))
    assert verify["env"]["SOURCE_RUN"] == "${{ inputs.source_run }}"
    assert verify["env"]["RELEASE_TAG"] == "${{ needs.version.outputs.tag }}"
    assert verify["env"]["RELEASE_REVISION"] == "${{ needs.version.outputs.revision }}"
    download = next(step for step in jobs["promote"]["steps"]
                    if step.get("uses", "").startswith("actions/download-artifact"))
    assert download["with"]["run-id"] == "${{ needs.candidates.outputs.source_run }}"
    assert download["with"]["artifact-ids"] == "${{ needs.candidates.outputs.artifact_ids }}"
    assert jobs["promote"]["concurrency"]["group"] == "release-production"


def test_containers_smoke_only_on_prs_and_never_rebuild_for_publication():
    steps = workflow("container")["jobs"]["build"]["steps"]
    builds = [i for i, s in enumerate(steps) if s.get("uses", "").startswith("docker/build-push-action")]
    smoke = next(i for i, s in enumerate(steps) if "packaging/container/smoke.py" in s.get("run", ""))
    stage = next(i for i, s in enumerate(steps) if "docker push" in s.get("run", ""))
    assert len(builds) == 1 and builds[0] < smoke < stage
    assert steps[smoke]["if"] == "github.event_name == 'pull_request'"
    assert "packaging/container/receipt.py" in steps[stage]["run"]
    assert "RepoDigests" not in steps[stage]["run"]
    assert steps[builds[0]]["with"].get("push") != "true"


def test_all_platform_builds_use_the_coordinator_normalized_version():
    jobs = workflow("prepared-candidates")["jobs"]
    for name in ("containers", "macos"):
        assert jobs[name]["with"]["version"] == "${{ inputs.version }}"
    assert jobs["wheel"]["env"]["SETUPTOOLS_SCM_PRETEND_VERSION"] == "${{ inputs.version }}"
    assert jobs["flatpak"]["needs"] == "wheel"
    assert jobs["macos"]["with"]["tag"] == "${{ inputs.tag }}"


def test_pr_packaging_chooses_one_build_path_and_prepares_release_assets_in_ci():
    jobs = workflow("ci")["jobs"]
    assert jobs["checks"]["needs"] == ["plan", "unit", "browser", "coverage"]
    assert jobs["checks"]["if"] == "always()"
    for name in ("containers", "macos", "wheel", "flatpak", "release-candidate"):
        assert "checks" in jobs[name]["needs"]
    trust = jobs["release-version"]["if"]
    assert "head.repo.full_name == github.repository" in trust
    assert "user.login == github.repository_owner" in trust
    assert "base.ref == 'main'" in trust
    assert "needs.release-version.result == 'success'" in jobs["release-candidate"]["if"]
    for name in ("containers", "macos", "wheel"):
        assert "needs.release-version.result == 'skipped'" in jobs[name]["if"]
        assert "secrets" not in jobs[name]
    assert jobs["flatpak"]["needs"] == ["checks", "wheel"]
    assert jobs["release-candidate"]["uses"] == "./.github/workflows/prepared-candidates.yml"
    assert jobs["release-candidate"]["with"]["revision"] == "${{ github.sha }}"
    prepare = workflow("prepare-release")
    assert set(prepare["on"]) == {"workflow_dispatch"}
    assert prepare["jobs"]["version"]["if"] == "github.ref == 'refs/heads/main'"
    prepared = prepare["jobs"]["prepared"]
    assert prepared["needs"] == "version"
    assert prepared["uses"] == "./.github/workflows/prepared-candidates.yml"
    assert prepared["with"]["revision"] == "${{ needs.version.outputs.revision }}"
    for name in ("containers", "macos", "flatpak"):
        assert workflow("prepared-candidates")["jobs"][name]["with"]["revision"] == "${{ inputs.revision }}"
    # PRs use their merge revision; release builders receive the pinned tag revision.
    for name in ("container", "macos", "flatpak"):
        for job in workflow(name)["jobs"].values():
            for step in job.get("steps", []):
                if step.get("uses", "").startswith("actions/checkout@"):
                    assert step["with"]["ref"] == "${{ inputs.revision || github.sha }}"


def test_publisher_rehearsal_waits_for_pr_checks():
    jobs = workflow("ci")["jobs"]
    condition = jobs["publisher-contract"]["if"]
    assert "!cancelled()" in condition
    assert "needs.checks.result == 'success'" in condition


@pytest.mark.parametrize("result", ["success", "failure", "cancelled", "skipped"])
def test_source_check_aggregate_rejects_every_non_success(result):
    script = workflow("ci")["jobs"]["checks"]["steps"][0]["run"]
    completed = subprocess.run(
        ["bash", "-e", "-c", script], capture_output=True,
        env={**os.environ, "RESULTS": json.dumps({"plan": {"result": "success"},
                                                "unit": {"result": "success"},
                                                "coverage": {"result": "success"},
                                                "browser": {"result": result}}),
             "GITHUB_EVENT_NAME": "pull_request"},
    )
    assert (completed.returncode == 0) == (result == "success")


def test_platform_ci_exercises_release_build_and_packaged_smoke_on_both_architectures():
    for name, arches in (("macos", {"arm64", "x86_64"}),
                         ("flatpak", {"aarch64", "x86_64"})):
        job = workflow(name)["jobs"]["build"]
        assert {entry["arch"] for entry in job["strategy"]["matrix"]["include"]} == arches
        commands = "\n".join(step.get("run", "") for step in job["steps"])
        if name == "macos":
            assert {entry["arch"]: entry["runner"]
                    for entry in job["strategy"]["matrix"]["include"]} == {
                        "arm64": "macos-15", "x86_64": "macos-15-intel"}
            assert 'test "$(uname -m)" = "${{ matrix.arch }}"' in commands
            build = next(step for step in job["steps"]
                         if "packaging/macos/build.sh --build-only" in step.get("run", ""))
            assert build["if"] == "inputs.tag == ''"
            signed = next(step for step in job["steps"]
                          if "packaging/macos/build-release.sh" in step.get("run", ""))
            assert signed["if"] == "inputs.tag != ''"
            assert "bin/sign_update" in commands
            assert "packaging/macos/smoke.sh" in commands
        else:
            assert {entry["arch"]: entry["runner"] for entry in job["strategy"]["matrix"]["include"]} == {
                "x86_64": "ubuntu-24.04", "aarch64": "ubuntu-24.04-arm"}
            assert "flatpak-builder" in commands and "--install-deps-from=flathub" in commands
            assert "flatpak install --user" in commands and 'python3 smoke.py "$VERSION"' in commands
        smoke = next(step for step in job["steps"] if "smoke." in step.get("run", ""))
        assert smoke["if"] == "github.event_name == 'pull_request'"
    smoke = next(step for step in workflow("container")["jobs"]["build"]["steps"]
                 if "packaging/container/smoke.py" in step.get("run", ""))
    assert smoke["if"] == "github.event_name == 'pull_request'"
    assert workflow("ci")["permissions"] == {"contents": "read"}
    assert "secrets" not in workflow("ci")["jobs"]["flatpak"]
    assert "permissions" not in workflow("container")["jobs"]["build"]
    assert workflow("prepared-candidates")["jobs"]["provenance"]["runs-on"] == "ubuntu-24.04"
    assert workflow("release")["jobs"]["promote"]["runs-on"] == "ubuntu-24.04"


@pytest.mark.parametrize("tag", ["", "v1.2.3"])
def test_only_untagged_macos_build_starts_without_an_apple_identity(tmp_path, tag):
    macos = tmp_path / "packaging/macos"
    prepared = macos / ".build-venv/bin"
    prepared.mkdir(parents=True)
    (prepared / "activate").write_text("printf 'prepared environment loaded\\n'\nexit 0\n")
    script = macos / "build.sh"
    script.write_bytes((ROOT / "packaging/macos/build.sh").read_bytes())
    completed = subprocess.run(["bash", script, "--build-only"], capture_output=True, text=True,
                               env={"PATH": os.environ["PATH"], "RELEASE_TAG": tag,
                                    "SPARKLE_PUBLIC_ED_KEY": "configured"})
    if tag:
        assert completed.returncode != 0
        assert "Tagged builds require Developer ID signing" in completed.stderr
        assert not completed.stdout
        return
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == "prepared environment loaded\n"


def test_apple_credentials_reach_both_signed_candidate_entry_points_only():
    secrets = {"MACOS_CERTIFICATE_P12", "MACOS_CERTIFICATE_PASSWORD",
               "MACOS_NOTARY_APPLE_ID", "MACOS_NOTARY_APP_PASSWORD"}
    for name, job in (("ci", "release-candidate"), ("prepare-release", "prepared"),
                      ("prepared-candidates", "macos")):
        forwarded = workflow(name)["jobs"][job]["secrets"]
        assert all(forwarded[key] == "${{ secrets." + key + " }}" for key in secrets)
    for name in ("prepared-candidates", "macos"):
        assert secrets.issubset(workflow(name)["on"]["workflow_call"]["secrets"])
    steps = workflow("macos")["jobs"]["build"]["steps"]
    signed = next(step for step in steps if "packaging/macos/build-release.sh" in step.get("run", ""))
    assert all(signed["env"][key] == "${{ secrets." + key + " }}" for key in secrets)
    assert signed["env"]["MACOS_TEAM_ID"] == "${{ vars.MACOS_TEAM_ID }}"
    assert signed["env"]["MACOS_SIGNING_IDENTITY"] == "${{ vars.MACOS_SIGNING_IDENTITY }}"
    feed = next(step for step in steps if "bin/generate_appcast" in step.get("run", ""))
    assert steps.index(signed) < steps.index(feed)
    assert feed["env"]["SPARKLE_PRIVATE_ED_KEY"] == "${{ secrets.SPARKLE_PRIVATE_ED_KEY }}"
    assert secrets.isdisjoint(workflow("macos")["jobs"]["build"]["env"])


@pytest.mark.parametrize("arch", ["arm64", "x86_64"])
@pytest.mark.parametrize("tag", ["", "v1.2.3"])
def test_staging_keeps_the_stapled_download_and_arm64_alias_identical(tmp_path, arch, tag):
    dist = tmp_path / "packaging/macos/dist"
    dist.mkdir(parents=True)
    (dist / "TuneConsole-1.2.3.dmg").write_bytes(b"original unstapled image")
    download = tmp_path / f"TuneConsole-macos-{arch}.dmg"
    if tag:
        download.write_bytes(b"signed and stapled image")
    stage = next(step for step in workflow("macos")["jobs"]["build"]["steps"]
                 if step.get("name") == "Stage architecture-specific downloads")
    completed = subprocess.run(["bash", "-e", "-c", stage["run"].replace("${{ matrix.arch }}", arch)],
                               cwd=tmp_path, env={**os.environ, "RELEASE_TAG": tag}, capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    assert download.read_bytes() == (b"signed and stapled image" if tag else b"original unstapled image")
    alias = tmp_path / "TuneConsole-macos.dmg"
    assert alias.read_bytes() == download.read_bytes() if arch == "arm64" else not alias.exists()


def test_notarization_receipts_survive_artifact_upload():
    steps = workflow("macos")["jobs"]["build"]["steps"]
    diagnostic = next(step for step in steps if step.get("name") == "Retain Apple notarization diagnostics")
    assert diagnostic["if"] == "always() && inputs.tag != ''"
    assert "TuneConsole-macos-*.notary-log.json" in diagnostic["with"]["path"]
    uploads = [step for step in steps
               if step.get("with", {}).get("name", "").startswith("release-macos-")]
    assert uploads
    assert all("macos-notarization-*.json" in step["with"]["path"] for step in uploads)


def test_publisher_rehearsal_is_trusted_isolated_and_cleans_up_after_failure():
    job = workflow("ci")["jobs"]["publisher-contract"]
    assert job["needs"] == "checks"
    assert job["permissions"] == {"contents": "write", "packages": "write"}
    assert "github.event_name == 'pull_request'" in job["if"]
    assert "github.event.pull_request.head.repo.full_name == github.repository" in job["if"]
    assert "github.event_name == 'push'" not in job["if"]
    assert any(step.get("run") == "python3 packaging/release_services.py registry"
               for step in job["steps"])
    assert job["steps"][-1]["if"] == "always()"
    assert "--cleanup-only" in job["steps"][-1]["run"]
    preflight = workflow("release")["jobs"]["preflight"]
    assert preflight["permissions"] == {"contents": "write", "packages": "write"}
    assert all("rehearse_publisher.py" not in step.get("run", "")
               and "--rehearsal-tag" not in step.get("run", "")
               for step in preflight["steps"])
    assert "preflight" not in workflow("prepared-candidates")["jobs"]
    promotion_steps = workflow("release")["jobs"]["promote"]["steps"]
    promote = next(i for i, s in enumerate(promotion_steps) if "packaging/promote_release.py" in s.get("run", ""))
    public = next(i for i, s in enumerate(promotion_steps) if "release_services.py public" in s.get("run", ""))
    assert promote < public


def test_publication_retry_reuses_validated_artifacts_without_platform_builds():
    jobs = workflow("release")["jobs"]
    assert set(jobs) == {"version", "preflight", "candidates", "promote", "summary"}
    assert all("uses" not in job for job in jobs.values())
    download = next(s for s in jobs["promote"]["steps"] if s.get("uses", "").startswith("actions/download-artifact"))
    assert download["with"]["run-id"] == "${{ needs.candidates.outputs.source_run }}"
    assert download["with"]["artifact-ids"] == "${{ needs.candidates.outputs.artifact_ids }}"
    assert jobs["summary"]["if"] == "always()"
    for name in ("flatpak", "macos"):
        steps = workflow(name)["jobs"]["build"]["steps"]
        assert any("ci_stage.py --timeout" in s.get("run", "") for s in steps)
        assert any(s.get("if") == "always()" and "upload-artifact" in s.get("uses", "") for s in steps)


def test_release_timing_reuses_the_selected_candidates_exact_status_on_retry():
    jobs = workflow("release")["jobs"]
    steps = jobs["summary"]["steps"]
    download = next(step for step in steps if step.get("with", {}).get("path") == "evidence/candidates")
    assert jobs["candidates"]["outputs"]["status_artifact"] == "${{ steps.evidence.outputs.artifact-id }}"
    assert download["with"]["artifact-ids"] == "${{ needs.candidates.outputs.status_artifact }}"
    assert download["with"]["merge-multiple"] == "true"
    timing = next(step for step in steps if "packaging/release_timing.py" in step.get("run", ""))
    assert timing["if"] == "needs.candidates.outputs.release_started_at != ''"


def test_prepared_candidates_workflow_builds_all_platforms_without_legacy_recovery():
    prepare = workflow("prepare-release")
    assert set(prepare["on"]["workflow_dispatch"]["inputs"]) == {"tag"}
    candidates_wf = workflow("prepared-candidates")
    assert set(candidates_wf["on"]["workflow_call"]["inputs"]) == {"version", "tag", "revision"}
    jobs = candidates_wf["jobs"]
    for name in ("containers", "macos", "wheel", "flatpak"):
        assert "if" not in jobs[name]
    assert jobs["flatpak"]["needs"] == "wheel"
    assert jobs["provenance"]["needs"] == ["wheel", "containers", "macos", "flatpak"]
    assert all("--recover" not in step.get("run", "") and "--repair" not in step.get("run", "")
               for step in jobs["provenance"]["steps"])


def test_serial_shards_keep_minimum_runtime_resolution_checks_and_diagnostics(tmp_path, monkeypatch):
    jobs = workflow("ci")["jobs"]
    for name, count in (("unit", 8), ("browser", 4)):
        job = jobs[name]
        assert job["strategy"]["fail-fast"] == "false"
        assert job["strategy"]["matrix"]["shard"] == [str(index) for index in range(1, count + 1)]
        assert job["env"]["SHARD_TOTAL"] == str(count)
        commands = "\n".join(step.get("run", "") for step in job["steps"])
        assert "--ci-shard=${{ matrix.shard }}/$SHARD_TOTAL" in commands
        assert "--junitxml=evidence/junit.xml" in commands
        assert " -n " not in commands
        assert '--ci-runner-capacities' not in commands
        assert 'ci_runner_capacity.py' not in commands
        artifact = job["steps"][-1]
        assert artifact["if"] == "always()"
        assert "matrix.shard" in artifact["with"]["name"]
        setup = next(step for step in job["steps"] if step.get("uses", "").startswith("astral-sh/setup-uv"))
        assert setup["with"]["enable-cache"] == "false"
        baseline = next(step for step in job["steps"] if step.get("with", {}).get("path") == "shard-baseline")
        assert baseline["with"]["artifact-ids"] == "${{ needs.plan.outputs.timing_artifact }}"
        assert baseline["with"]["merge-multiple"] == "true"
    assert jobs["unit"]["env"]["UV_PYTHON"] == "3.12"
    verification = next(step for step in jobs["unit"]["steps"] if step.get("name") == "Verify packaged resolutions")
    assert verification["if"] == "matrix.shard == 1"
    from types import SimpleNamespace
    from ci_test_shards import pytest_configure

    # Runner start order and stray artifacts cannot change the common plan.
    assert not (ROOT / 'ci_runner_capacity.py').exists()
    def forbidden(*args, **kwargs):
        raise AssertionError('Shard setup must not make network requests')
    monkeypatch.setattr('urllib.request.urlopen', forbidden)
    monkeypatch.setenv('GITHUB_SHA', 'current-revision')
    capacities = tmp_path / 'runner-capacity' / 'all'
    capacities.mkdir(parents=True)
    for index in range(1, 8):
        (capacities / f'{index}.json').write_text(json.dumps({'index': index}))
    nodes = [f'tests/probe_{file}.py::test_case[{case}]' for file in range(16) for case in range(2)]
    plans, selected = [], []
    for index in range(1, 9):
        if index == 8:
            (capacities / '8.json').write_text(json.dumps({'index': 8}))
        options = {'ci_shard': f'{index}/8', 'ci_shard_report': tmp_path / f'shard-{index}.json',
                   'ci_suite': 'unit', 'ci_duration_baseline': ROOT / '.github/test-durations.json',
                   'ci_source_report': None}
        plugins = []
        config = SimpleNamespace(getoption=options.__getitem__, pluginmanager=SimpleNamespace(
            register=lambda plugin, name: plugins.append(plugin)),
            hook=SimpleNamespace(pytest_deselected=lambda **kwargs: None))
        pytest_configure(config)
        shard = plugins[0]
        items = [SimpleNamespace(nodeid=node) for node in nodes]
        collection = shard.pytest_collection_modifyitems(config, items)
        next(collection)
        with pytest.raises(StopIteration):
            next(collection)
        assert shard.report['revision'] == 'current-revision'
        assert 'runner_capacities' not in shard.report
        assert items
        plans.append(shard.report['file_owners'])
        selected.extend(item.nodeid for item in items)
    assert all(plan == plans[0] for plan in plans)
    assert len(selected) == len(set(selected)) == len(nodes)
    assert set(selected) == set(nodes)
    assert any(step.get("uses", "").startswith("actions/setup-node") for step in jobs["unit"]["steps"])
    assert "--screenshot=only-on-failure" in "\n".join(step.get("run", "") for step in jobs["browser"]["steps"])


def test_browser_image_matches_locked_playwright_and_avoids_per_shard_os_installation():
    import tomllib

    jobs = workflow("ci")["jobs"]
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    version = next(package["version"] for package in lock["package"] if package["name"] == "playwright")
    assert jobs["browser"]["container"]["image"] == f"mcr.microsoft.com/playwright/python:v{version}-noble"
    assert "--ipc=host" in jobs["browser"]["container"]["options"]
    assert not any("playwright install" in step.get("run", "") for step in jobs["browser"]["steps"])


def test_pr_browser_shards_report_timings_without_a_runtime_limit():
    browser = workflow("ci")["jobs"]["browser"]
    command = next(step["run"] for step in browser["steps"] if step.get("name") == "Run the live-browser suite")
    assert "--ci-shard-report=" in command
    assert "--test-time-limit" not in command


def test_tests_and_measurements_can_only_run_on_prs():
    definition = workflow("ci")
    assert set(definition["on"]) == {"pull_request"}
    jobs = definition["jobs"]
    for name in ("unit", "browser", "coverage", "metrics", "publisher-contract"):
        assert "github.event_name == 'pull_request'" in jobs[name]["if"]
    assert jobs["metrics"]["needs"] == ["plan", "coverage", "checks"]
    assert "always()" in jobs["metrics"]["if"]
    verification = jobs["coverage"]["steps"][-2]["run"].splitlines()
    assert verification == [
        'uv run python ci_test_shards.py evidence unit --total="$UNIT_SHARD_TOTAL"',
        'uv run python ci_test_shards.py evidence browser --total="$BROWSER_SHARD_TOTAL"',
    ]
    assert jobs["coverage"]["env"]["UNIT_SHARD_TOTAL"] == "8"
    assert jobs["coverage"]["env"]["BROWSER_SHARD_TOTAL"] == "4"
    # The reporting job must never become a prerequisite of the gate it measures.
    assert "metrics" not in jobs["checks"]["needs"]


@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped"])
def test_aggregate_cannot_ignore_failed_or_missing_shard_coverage(result):
    script = workflow("ci")["jobs"]["checks"]["steps"][0]["run"]
    completed = subprocess.run(["bash", "-e", "-c", script], capture_output=True, env={
        **os.environ, "GITHUB_EVENT_NAME": "pull_request",
        "RESULTS": json.dumps({name: {"result": result if name == "coverage" else "success"}
                               for name in ("plan", "unit", "browser", "coverage")}),
    })
    assert completed.returncode != 0


def test_directly_executed_workflow_scripts_are_executable():
    import re

    checked = set()
    for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        data = workflow(path.stem)
        for job in data.get("jobs", {}).values():
            for step in job.get("steps", []):
                run = step.get("run", "")
                for line in run.splitlines():
                    for match in re.finditer(r"(?:^|\s--\s|\s&&\s|\s)(packaging/[^\s'\"]+\.sh|scripts/[^\s'\"]+\.sh)\b", line):
                        rel = match.group(1)
                        # Skip shell invocations that pass the script as an argument to bash/sh.
                        prefix = line[:match.start(1)].rstrip()
                        if prefix.endswith(("bash", "sh")):
                            continue
                        target = ROOT / rel
                        assert target.is_file(), rel
                        assert os.access(target, os.X_OK), f"{rel} is executed directly in {path.name} but lacks +x"
                        checked.add(rel)
    assert {"packaging/macos/build.sh", "packaging/macos/build-release.sh", "packaging/macos/smoke.sh"} <= checked


def test_packaging_smoke_probes_import_existing_yt_playlist_symbols():
    import ast
    import importlib
    import re

    checked = 0
    for rel in ("packaging/container/smoke.py", "packaging/flatpak/smoke.py"):
        source = (ROOT / rel).read_text(encoding="utf-8")
        for line in source.splitlines():
            stripped = line.strip()
            if not re.match(r"^(?:from|import)\s+yt_playlist\b", stripped):
                continue
            node = ast.parse(stripped).body[0]
            if isinstance(node, ast.ImportFrom):
                module = importlib.import_module(node.module)
                for alias in node.names:
                    checked += 1
                    if not hasattr(module, alias.name):
                        importlib.import_module(f"{node.module}.{alias.name}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    checked += 1
                    importlib.import_module(alias.name)
    assert checked >= 10


def test_locked_macos_dependencies_have_prebuilt_wheels_for_both_architectures():
    import tomllib
    from urllib.parse import unquote, urlsplit
    from packaging.markers import default_environment
    from packaging.requirements import Requirement
    from packaging.tags import compatible_tags, cpython_tags, mac_platforms
    from packaging.utils import canonicalize_name, parse_wheel_filename

    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    exported = subprocess.run(
        ["uv", "export", "--frozen", "--no-dev", "--group", "build", "--group", "macos",
         "--no-emit-project", "--no-hashes", "--no-header", "--no-annotate"],
        cwd=ROOT, check=True, capture_output=True, text=True,
    ).stdout
    packages = {(canonicalize_name(p["name"]), p["version"]): p
                for p in lock["package"] if "version" in p}
    for arch in ("arm64", "x86_64"):
        env = {**default_environment(), "sys_platform": "darwin", "os_name": "posix",
               "platform_system": "Darwin", "platform_machine": arch,
               "implementation_name": "cpython", "platform_python_implementation": "CPython",
               "python_version": "3.12", "python_full_version": "3.12.0", "extra": ""}
        platforms = list(mac_platforms((15, 0), arch))
        tags = set(cpython_tags((3, 12), platforms=platforms))
        tags.update(compatible_tags((3, 12), interpreter="cp312", platforms=platforms))
        missing = []
        for line in exported.splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            req = Requirement(line)
            if req.marker and not req.marker.evaluate(env):
                continue
            version = next(iter(req.specifier)).version
            pkg = packages[(canonicalize_name(req.name), version)]
            matched = False
            for wheel in pkg.get("wheels", []):
                filename = unquote(Path(urlsplit(wheel["url"]).path).name)
                _, _, _, wheel_tags = parse_wheel_filename(filename)
                if tags.intersection(wheel_tags):
                    matched = True
                    break
            if not matched:
                missing.append(f"{req.name}=={version}")
        assert not missing, f"No prebuilt macOS 15 {arch} wheel in uv.lock for: {missing}"


def test_macos_pyinstaller_spec_collect_submodules_skips_uninstalled_optional_packages():
    import ast
    from collections import deque
    import importlib
    import pkgutil

    spec_path = ROOT / "packaging/macos/yt-playlist.spec"
    tree = ast.parse(spec_path.read_text(encoding="utf-8"), filename=str(spec_path))
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "collect_submodules"
    ]
    assert calls, "Expected collect_submodules calls in yt-playlist.spec"

    collected_by_root = {}
    for call in calls:
        pkg = ast.literal_eval(call.args[0])
        filter_fn = lambda _name: True
        for kw in call.keywords:
            if kw.arg == "filter":
                filter_fn = eval(compile(ast.Expression(kw.value), str(spec_path), "eval"), {})
        todo = deque([pkg])
        collected = set()
        while todo:
            name = todo.popleft()
            if name in collected:
                continue
            try:
                module = importlib.import_module(name)
            except ImportError:
                if pkg == "mcp":
                    raise
                continue
            collected.add(name)
            pkg_path = getattr(module, "__path__", None)
            if not pkg_path:
                continue
            for info in pkgutil.iter_modules(pkg_path, prefix=f"{name}."):
                if not filter_fn(info.name):
                    continue
                if info.ispkg:
                    todo.append(info.name)
                else:
                    collected.add(info.name)
        collected_by_root[pkg] = collected

    assert "mcp" in collected_by_root
    mcp_mods = collected_by_root["mcp"]
    assert "mcp.server" in mcp_mods
    assert "mcp.server.mcpserver" in mcp_mods
    assert "mcp.types" in mcp_mods
    assert "mcp.cli" not in mcp_mods
    assert "mcp.server.fastmcp" not in mcp_mods
    assert not any(m.startswith("mcp.cli.") for m in mcp_mods)


@pytest.mark.parametrize("tag,expected", [
    ("v0.1.22", "0.1.22"),
    ("v0.1.22-rc.1", "0.1.22rc1"),
    ("0.1.22", None),
])
def test_macos_manual_dispatch_supports_signed_builds_and_extended_timeout(tmp_path, tag, expected):
    macos = workflow("macos")
    dispatch_inputs = macos["on"]["workflow_dispatch"]["inputs"]
    assert set(dispatch_inputs) == {"tag", "version"}
    for name in ("tag", "version"):
        assert dispatch_inputs[name]["required"] == "false"
        assert dispatch_inputs[name]["default"] == ""

    steps = macos["jobs"]["build"]["steps"]
    resolve = next(step for step in steps if step.get("name") == "Resolve version from manual release tag")
    prepare = next(step for step in steps if "build.sh --prepare-only" in step.get("run", ""))
    signed = next(step for step in steps if "packaging/macos/build-release.sh" in step.get("run", ""))
    assert steps.index(resolve) < steps.index(prepare) < steps.index(signed)
    assert resolve["if"] == "inputs.tag != '' && inputs.version == ''"
    assert int(signed["timeout-minutes"]) >= 40

    github_env = tmp_path / "github_env"
    completed = subprocess.run(
        ["bash", "-e", "-c", resolve["run"]],
        cwd=ROOT,
        env={**os.environ, "RELEASE_TAG": tag, "GITHUB_ENV": str(github_env)},
        capture_output=True,
        text=True,
    )
    if expected is None:
        assert completed.returncode != 0
        assert not github_env.exists()
    else:
        assert completed.returncode == 0, completed.stderr
        assert github_env.read_text(encoding="utf-8") == f"SETUPTOOLS_SCM_PRETEND_VERSION={expected}\n"
