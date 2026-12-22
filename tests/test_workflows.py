"""The GitHub Actions workflows are plain data nobody runs until it matters, so a
mistake in one (a duplicated block, a permission that is too wide, an unpinned action in
the job that publishes) is found late. These tests read them as data."""

import pathlib
import re

import pytest
import yaml

WORKFLOWS = pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows"
FILES = sorted(WORKFLOWS.glob("*.yml"))
SHA = re.compile(r"^[0-9a-f]{40}$")


class Strict(yaml.SafeLoader):
    """A YAML loader that refuses a key defined twice in one mapping, which the
    default one accepts (the last wins) and GitHub rejects."""


def _no_duplicates(loader, node, deep=False):
    seen = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise yaml.constructor.ConstructorError(None, None, f"duplicate key {key!r}", key_node.start_mark)
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep)


Strict.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_duplicates)


def load(path):
    with open(path, encoding="utf-8") as f:
        return yaml.load(f, Loader=Strict)


def triggers(workflow):
    return workflow.get("on", workflow.get(True))  # YAML 1.1 reads a bare `on` as true


def steps_using(job):
    return [step["uses"] for step in job.get("steps", []) if "uses" in step]


def test_there_are_workflows():
    assert {p.name for p in FILES} >= {"tests.yml", "release.yml"}


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_a_workflow_is_one_valid_document_with_no_key_defined_twice(path):
    workflow = load(path)
    assert {"name", "jobs"} <= set(workflow) and triggers(workflow)
    assert path.read_text(encoding="utf-8").count("\njobs:") == 1


@pytest.fixture(scope="module")
def release():
    return load(WORKFLOWS / "release.yml")


def test_release_runs_on_a_published_release_or_by_hand(release):
    assert set(triggers(release)) == {"release", "workflow_dispatch"}
    assert triggers(release)["release"] == {"types": ["published"]}


def test_release_gives_no_permission_by_default(release):
    assert release["permissions"] == {}


def test_only_the_publish_jobs_may_mint_a_token(release):
    jobs = release["jobs"]
    assert set(jobs) == {"build", "publish-testpypi", "publish-pypi"}
    assert jobs["build"]["permissions"] == {"contents": "read"}
    for name in ("publish-testpypi", "publish-pypi"):
        assert jobs[name]["permissions"] == {"id-token": "write"}  # and nothing else
        assert jobs[name]["needs"] == "build"


def test_each_publish_job_has_its_own_environment_and_trigger(release):
    jobs = release["jobs"]
    assert jobs["publish-pypi"]["environment"]["name"] == "pypi"
    assert jobs["publish-pypi"]["if"] == "github.event_name == 'release'"
    assert jobs["publish-testpypi"]["environment"]["name"] == "testpypi"
    assert jobs["publish-testpypi"]["if"] == "github.event_name == 'workflow_dispatch'"


def test_the_publish_jobs_only_fetch_the_built_files_and_publish_them(release):
    for name in ("publish-testpypi", "publish-pypi"):
        steps = release["jobs"][name]["steps"]
        assert not [s for s in steps if "run" in s]  # no code of ours runs with the token
        assert len(steps) == 2 and steps[0]["uses"].startswith("actions/download-artifact@")
        publish = steps[1]
        assert publish["uses"].startswith("pypa/gh-action-pypi-publish@")
        assert publish["with"]["attestations"] is True
        assert not {"username", "password", "user"} & set(publish["with"])  # Trusted Publishing only


def test_testpypi_uploads_to_testpypi_and_pypi_to_pypi(release):
    assert release["jobs"]["publish-testpypi"]["steps"][1]["with"]["repository-url"] == "https://test.pypi.org/legacy/"
    assert "repository-url" not in release["jobs"]["publish-pypi"]["steps"][1]["with"]


def test_every_action_in_release_is_pinned_to_a_commit(release):
    used = [u for job in release["jobs"].values() for u in steps_using(job)]
    assert used
    for use in used:
        name, _, ref = use.partition("@")
        assert SHA.match(ref), f"{name} is pinned to {ref!r}, not a full commit SHA"


def test_the_build_checks_the_tag_against_the_version_and_does_not_keep_credentials(release):
    steps = release["jobs"]["build"]["steps"]
    guard = next(s for s in steps if s.get("name", "").startswith("The release tag"))
    assert guard["if"] == "github.event_name == 'release'"
    assert "tomllib" in guard["run"] and "github.event.release.tag_name" in guard["env"]["TAG"]
    checkout = next(s for s in steps if s.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["persist-credentials"] is False
    assert steps[-1]["uses"].startswith("actions/upload-artifact@") and steps[-1]["with"]["name"] == "release-dists"
