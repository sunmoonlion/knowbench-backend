"""Installation resolves immutable public sources and never executes archive files."""

import io
import stat
import zipfile
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.skill_installation import (
    RepositoryInput,
    metadata,
    repository_packages,
)
from app.infrastructure.workbench.skill_sources import GitHubSkills, RevisionNotFound

COMMIT = "a" * 40
CONTENT = "---\nname: notice\ndescription: >\n  Prepare a notice\n  and validate recipients.\n---\nRead references/guide.md before drafting.\n"


def archive(files=None, *, commit=COMMIT):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as target:
        target.comment = commit.encode("ascii")
        for name, value in (
            files
            or {
                "repo/skills/notice/SKILL.md": CONTENT,
                "repo/skills/notice/references/guide.md": "FULL_REFERENCE",
                "repo/skills/notice/scripts/helper.py": "raise RuntimeError('MUST_NOT_RUN')",
            }
        ).items():
            target.writestr(name, value)
    return data.getvalue()


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/a/b",
        "https://github.com.evil.test/a/b",
        "https://user:secret@github.com/a/b",
        "https://github.com/a/b?token=x",
        "https://github.com/a/b/tree/main/%2e%2e",
        "https://github.com/a/..git",
        "https://github.com/a/...git",
        "https://github.com/a/%2e%2e.git/tree/main",
        "https://127.0.0.1/a/b",
    ],
)
def test_install_source_rejects_credentials_and_untrusted_urls(url):
    with pytest.raises(ValidationError):
        RepositoryInput(kind="repository", url=url)


def test_import_and_restoring_history_warn_about_the_same_inert_files():
    from datetime import UTC, datetime
    from uuid import uuid4

    from app.application.workbench.skill_versions import history

    expected = ["check.cjs", "lib.COm", "scripts/helpers/verify", "verify.wasm"]
    [(item, _)] = repository_packages(
        archive(
            {
                "repo/SKILL.md": CONTENT,
                "repo/notes.md": "Never executable",
                **{"repo/" + p: "DO NOT RUN" for p in expected},
            }
        ),
        "",
        commit=COMMIT,
    )
    assert item["scripts"] == expected
    key = str(uuid4())
    row = dict(
        id=key,
        current_id=key,
        installation_id=key,
        installation_revision=1,
        name="previous",
        created_at=datetime.now(UTC),
        source_url=None,
        detail={**item, "version": "1", "imported_from": "zip"},
    )
    [prior] = history([row])["editions"]
    assert prior["scripts"] == item["scripts"]


def test_complete_package_is_reproducible_and_keeps_scripts_inert():
    packages = repository_packages(archive(), "skills", commit=COMMIT)
    candidate, encoded = packages[0]
    assert candidate["name"] == "notice" and len(candidate["files"]) == 3
    assert (
        candidate["scripts"] == ["scripts/helper.py"]
        and "validate recipients" in candidate["description"]
    )
    assert (
        repository_packages(archive(), "skills", commit=COMMIT, only="skills/notice")
        == packages
    )
    assert repository_packages(archive(), "different", commit=COMMIT) == []
    from app.domain.workbench.skill_package import unpack_skill

    package = unpack_skill(encoded)
    assert set(package["resources"]) == {
        "SKILL.md",
        "references/guide.md",
        "scripts/helper.py",
    }


@pytest.mark.parametrize(
    "path",
    [
        "repo/skills/notice/../escape",
        "repo/skills/notice/C:/escape",
        "/absolute",
        "repo/skills/notice/a\\b",
    ],
)
def test_repository_traversal_is_rejected(path):
    with pytest.raises(CapabilityError):
        repository_packages(
            archive({"repo/skills/notice/SKILL.md": CONTENT, path: "bad"}),
            commit=COMMIT,
        )


def test_symlinks_and_yaml_aliases_are_rejected():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as target:
        target.comment = COMMIT.encode("ascii")
        target.writestr("repo/SKILL.md", CONTENT)
        link = zipfile.ZipInfo("repo/secret")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        target.writestr(link, "/etc/passwd")
    with pytest.raises(CapabilityError):
        repository_packages(data.getvalue(), commit=COMMIT)
    with pytest.raises(CapabilityError):
        metadata("---\nname: &x notice\ndescription: *x\n---\nbody", repository=True)


@pytest.mark.parametrize("marker", ["", "b" * 40, "a" * 39])
def test_archive_requires_matching_commit_even_if_files_match(marker):
    with pytest.raises(CapabilityError, match="requested commit"):
        repository_packages(archive(commit=marker), commit=COMMIT)


async def test_full_commit_never_resolves_a_branch_inside_the_directory():
    remote = GitHubSkills()
    remote.download = AsyncMock(return_value=archive())
    source = await remote.fetch(
        f"https://github.com/owner/repo/blob/{COMMIT.upper()}/skills/notice/SKILL.md"
    )
    assert source["prefix"] == "skills/notice" and source["commit"] == COMMIT
    remote.download.assert_awaited_once_with(
        f"https://codeload.github.com/owner/repo/zip/{COMMIT}", limit=20 * 1024 * 1024
    )


@pytest.mark.parametrize("payload", [b"[]", b"null", b"{}", b'{"sha":"main"}'])
async def test_invalid_commit_reply_never_reinterprets_a_shorter_ref(payload):
    remote = GitHubSkills()
    remote.download = AsyncMock(return_value=payload)
    with pytest.raises(CapabilityError, match="immutable commit"):
        await remote.fetch("https://github.com/owner/repo/tree/main/skills")
    remote.download.assert_awaited_once()


async def test_download_pins_preview_commit_and_uses_no_client_supplied_download_url():
    remote = GitHubSkills()
    remote.download = AsyncMock(
        side_effect=[
            RevisionNotFound("absent"),
            ('{"sha":"' + COMMIT + '"}').encode(),
            archive(),
        ]
    )
    result = await remote.fetch("https://github.com/owner/repo/tree/main/skills")
    assert result["commit"] == COMMIT and result["prefix"] == "skills"
    assert [call.args[0] for call in remote.download.await_args_list] == [
        "https://api.github.com/repos/owner/repo/commits/main%2Fskills",
        "https://api.github.com/repos/owner/repo/commits/main",
        f"https://codeload.github.com/owner/repo/zip/{COMMIT}",
    ]


async def test_repository_branch_with_slash_prefers_the_longest_revision():
    remote = GitHubSkills()
    remote.download = AsyncMock(
        side_effect=[
            RevisionNotFound("not a revision"),
            ('{"sha":"' + COMMIT + '"}').encode(),
            archive(),
        ]
    )
    source = await remote.fetch(
        "https://github.com/o/r/blob/feature/topic/skills/SKILL.md"
    )
    assert source["prefix"] == "skills" and source["commit"] == COMMIT
    assert (
        remote.download.await_args_list[1].args[0].endswith("/commits/feature%2Ftopic")
    )
