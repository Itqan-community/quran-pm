"""Shelves: community package sources (`quran-pm shelf ...`, `quran-pm add <owner>/<shelf>/<slug>`)."""

import json
from pathlib import Path

from click.testing import CliRunner
import pytest
import responses
from responses import matchers

from quran_pm import browse
from quran_pm.client import CatalogPackage
from quran_pm.exceptions import QuranPmError, UnknownFieldError
from quran_pm.lockfile import (
    AssetLockfile,
    LockfileEntry,
    LockfileState,
    evaluate_lockfile_state,
    parse_lockfile_content,
    serialize_lockfile,
)
from quran_pm.main import cli
from quran_pm.manifest import parse_manifest_content
from quran_pm.shelves import add_shelf, parse_address, remove_shelf, split_package

REGISTRY = "https://api.itqan.dev/api"
SHELF = "tafsir-center/notes"

NOTES = {
    "slug": "tafsir-notes",
    "name": "Tafsir Notes",
    "category": "text",
    "is_open_access": True,
    "access": "open",
    "shelf": SHELF,
    "languages": [{"language": "ar", "is_source": True, "latest_version": "1.2.0"}],
}
OFFICIAL = {**NOTES, "slug": "tafsir-muyassar", "name": "Tafsir Muyassar", "shelf": None}

BASE = 'schema_version: 1\n\n# Downloads go here.\nassets_dir: "assets"\n\nassets:\n  tafsir-muyassar:\n    version: "^1.0.0"\n'


@pytest.fixture(autouse=True)
def _no_saved_key(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("QURAN_PM_API_KEY", raising=False)
    monkeypatch.setenv("QURAN_PM_CONFIG_DIR", str(tmp_path / "config"))


def _run(project: Path, *args: str, registry: bool = True):
    extra = ["--registry-url", REGISTRY] if registry else []
    return CliRunner().invoke(cli, [*args, "-m", str(project / "quran-assets.yaml"), *extra])


def _manifest(project: Path):
    return parse_manifest_content((project / "quran-assets.yaml").read_bytes())


def _mock_catalog(*packages: dict, search: str, shelf: str | None = None) -> None:
    params = {"page_size": "50", "search": search}
    if shelf:
        params["shelf"] = shelf
    responses.add(
        responses.GET,
        f"{REGISTRY}/packages/",
        json={"results": list(packages), "count": len(packages)},
        status=200,
        match=[matchers.query_param_matcher(params)],
    )


def _mock_shelf(status: int = 200, body: dict | None = None) -> None:
    responses.add(
        responses.GET,
        f"{REGISTRY}/packages/shelves/tafsir-center/notes/",
        json=body
        or {
            "address": SHELF,
            "owner": "tafsir-center",
            "slug": "notes",
            "name": "Notes",
            "description": "",
            "publisher_name": "Tafsir Center",
        },
        status=status,
    )


# --- addresses and manifest text ---


def test_parse_address_where_not_two_parts_should_raise():
    # Arrange / Act / Assert
    assert parse_address(" tafsir-center/notes/ ") == SHELF
    with pytest.raises(QuranPmError):
        parse_address("tafsir-center")


def test_split_package_where_three_parts_should_return_shelf_and_slug():
    # Arrange / Act / Assert
    assert split_package("tafsir-center/notes/tafsir-notes") == (SHELF, "tafsir-notes")
    assert split_package("tafsir-muyassar") == (None, "tafsir-muyassar")
    with pytest.raises(QuranPmError):
        split_package("tafsir-center/tafsir-notes")


def test_add_shelf_where_no_shelves_key_should_add_it_above_assets_keeping_comments():
    # Arrange / Act
    updated = add_shelf(BASE, SHELF)

    # Assert
    assert '# Downloads go here.\nassets_dir: "assets"\n\nshelves:\n  - "tafsir-center/notes"\n\nassets:' in updated
    assert parse_manifest_content(updated.encode()).shelves == (SHELF,)


def test_add_shelf_where_block_list_exists_should_append_and_skip_duplicates():
    # Arrange
    content = add_shelf(BASE, "a/b")

    # Act
    updated = add_shelf(add_shelf(content, SHELF), SHELF)

    # Assert
    assert parse_manifest_content(updated.encode()).shelves == ("a/b", SHELF)


def test_add_shelf_where_flow_list_should_rewrite_it():
    # Arrange
    content = BASE.replace("assets:\n", 'shelves: ["a/b"]\nassets:\n')

    # Act
    updated = add_shelf(content, SHELF)

    # Assert
    assert 'shelves: ["a/b", "tafsir-center/notes"]' in updated


def test_remove_shelf_where_last_one_should_drop_the_key():
    # Arrange
    content = add_shelf(BASE, SHELF)

    # Act
    updated = remove_shelf(content, SHELF)

    # Assert
    assert updated == BASE


def test_remove_shelf_where_others_remain_should_keep_them():
    # Arrange
    content = add_shelf(add_shelf(BASE, "a/b"), SHELF)

    # Act
    updated = remove_shelf(content, "a/b")

    # Assert
    assert parse_manifest_content(updated.encode()).shelves == (SHELF,)


# --- manifest and lockfile ---


def test_parse_manifest_where_entry_has_shelf_should_send_it_to_the_registry():
    # Arrange
    content = add_shelf(BASE, SHELF) + f'  tafsir-notes:\n    shelf: "{SHELF}"\n    version: "^1.0.0"\n'

    # Act
    manifest = parse_manifest_content(content.encode())

    # Assert
    assert manifest.assets["tafsir-notes"].shelf == SHELF
    assert manifest.registry_requests["tafsir-notes"] == {"version": "^1.0.0", "shelf": SHELF}
    assert manifest.registry_requests["tafsir-muyassar"] == {"version": "^1.0.0"}


@pytest.mark.parametrize(
    "extra",
    [
        'shelves: "a/b"\n',
        "shelves:\n  - nope\n",
        'shelves:\n  - "a/b"\n  - "a/b"\n',
    ],
)
def test_parse_manifest_where_shelves_malformed_should_raise(extra: str):
    # Arrange
    content = BASE.replace("assets:\n", extra + "assets:\n")

    # Act / Assert
    with pytest.raises(Exception):
        parse_manifest_content(content.encode())


def test_parse_manifest_where_entry_shelf_malformed_should_raise():
    # Arrange
    content = BASE + '  tafsir-notes:\n    shelf: "a/b/c"\n    version: "^1.0.0"\n'

    # Act / Assert
    with pytest.raises(UnknownFieldError):
        parse_manifest_content(content.encode())


def test_lockfile_where_entry_has_shelf_should_round_trip_after_language():
    # Arrange
    lockfile = AssetLockfile(
        lockfile_version=1,
        manifest_schema_version=1,
        assets={"tafsir-notes": LockfileEntry("tafsir-notes", "^1.0.0", "1.2.0", language="en", shelf=SHELF)},
    )

    # Act
    raw = serialize_lockfile(lockfile)

    # Assert
    assert b'    language: "en"\n    shelf: "tafsir-center/notes"\n    constraint:' in raw
    assert parse_lockfile_content(raw) == lockfile


def test_evaluate_lockfile_state_where_lockfile_lacks_entry_shelf_should_be_stale(tmp_path: Path):
    # Arrange
    manifest = tmp_path / "quran-assets.yaml"
    manifest.write_text(BASE + f'  tafsir-notes:\n    shelf: "{SHELF}"\n    version: "^1.0.0"\n')
    lockfile = tmp_path / "quran-assets.lock"
    entries = {
        "tafsir-muyassar": LockfileEntry("tafsir-muyassar", "^1.0.0", "1.0.0"),
        "tafsir-notes": LockfileEntry("tafsir-notes", "^1.0.0", "1.2.0"),
    }
    lockfile.write_bytes(serialize_lockfile(AssetLockfile(1, 1, entries)))

    # Act
    state, _, _ = evaluate_lockfile_state(manifest, lockfile)

    # Assert
    assert state == LockfileState.STALE


# --- commands ---


@responses.activate
def test_shelf_add_command_where_shelf_exists_should_add_it(tmp_path: Path):
    # Arrange
    (tmp_path / "quran-assets.yaml").write_text(BASE)
    _mock_shelf()

    # Act
    result = _run(tmp_path, "shelf", "add", SHELF)

    # Assert
    assert result.exit_code == 0, result.output
    assert "not reviewed by Itqan" in result.output
    assert _manifest(tmp_path).shelves == (SHELF,)


@responses.activate
def test_shelf_add_command_where_shelf_suspended_should_fail_with_reason(tmp_path: Path):
    # Arrange
    (tmp_path / "quran-assets.yaml").write_text(BASE)
    _mock_shelf(410, {"error_name": "shelf_suspended", "message": "The shelf was taken down by Itqan: altered text"})

    # Act
    result = _run(tmp_path, "shelf", "add", SHELF)

    # Assert
    assert result.exit_code != 0
    assert "altered text" in result.output
    assert _manifest(tmp_path).shelves == ()


def test_shelf_remove_command_where_entries_use_it_should_refuse(tmp_path: Path):
    # Arrange
    content = add_shelf(BASE, SHELF) + f'  tafsir-notes:\n    shelf: "{SHELF}"\n    version: "^1.0.0"\n'
    (tmp_path / "quran-assets.yaml").write_text(content)

    # Act
    result = _run(tmp_path, "shelf", "remove", SHELF, registry=False)

    # Assert
    assert result.exit_code != 0
    assert "tafsir-notes" in result.output
    assert _manifest(tmp_path).shelves == (SHELF,)


def test_shelf_remove_command_where_unused_should_remove_it(tmp_path: Path):
    # Arrange
    (tmp_path / "quran-assets.yaml").write_text(add_shelf(BASE, SHELF))

    # Act
    result = _run(tmp_path, "shelf", "remove", SHELF, registry=False)

    # Assert
    assert result.exit_code == 0, result.output
    assert (tmp_path / "quran-assets.yaml").read_text() == BASE


@responses.activate
def test_shelf_list_command_should_show_manifest_shelves_with_entry_counts(tmp_path: Path):
    # Arrange
    content = add_shelf(BASE, SHELF) + f'  tafsir-notes:\n    shelf: "{SHELF}"\n    version: "^1.0.0"\n'
    (tmp_path / "quran-assets.yaml").write_text(content)
    _mock_shelf()

    # Act
    result = _run(tmp_path, "shelf", "list")

    # Assert
    assert result.exit_code == 0, result.output
    assert "tafsir-center/notes  1        Notes  Tafsir Center  ok" in result.output


@responses.activate
def test_add_command_where_shelf_package_named_should_add_entry_and_shelf(tmp_path: Path):
    # Arrange
    (tmp_path / "quran-assets.yaml").write_text(BASE)
    _mock_catalog(NOTES, search="tafsir-notes", shelf=SHELF)

    # Act
    result = _run(tmp_path, "add", f"{SHELF}/tafsir-notes", "--no-install")

    # Assert
    assert result.exit_code == 0, result.output
    manifest = _manifest(tmp_path)
    assert manifest.shelves == (SHELF,)
    assert (manifest.assets["tafsir-notes"].shelf, manifest.assets["tafsir-notes"].version) == (SHELF, "^1.2.0")
    assert "Community package(s): tafsir-center/notes/tafsir-notes" in result.output


@responses.activate
def test_add_command_where_bare_name_only_on_a_manifest_shelf_should_use_it(tmp_path: Path):
    # Arrange
    (tmp_path / "quran-assets.yaml").write_text(add_shelf(BASE, SHELF))
    _mock_catalog(search="tafsir-notes")
    _mock_catalog(NOTES, search="tafsir-notes", shelf=SHELF)

    # Act
    result = _run(tmp_path, "add", "tafsir-notes", "--no-install")

    # Assert
    assert result.exit_code == 0, result.output
    assert _manifest(tmp_path).assets["tafsir-notes"].shelf == SHELF


@responses.activate
def test_add_command_where_bare_name_is_official_should_not_look_on_shelves(tmp_path: Path):
    # Arrange
    (tmp_path / "quran-assets.yaml").write_text(add_shelf(BASE, SHELF).replace("tafsir-muyassar", "other"))
    _mock_catalog(OFFICIAL, search="tafsir-muyassar")

    # Act
    result = _run(tmp_path, "add", "tafsir-muyassar", "--no-install")

    # Assert
    assert result.exit_code == 0, result.output
    assert _manifest(tmp_path).assets["tafsir-muyassar"].shelf is None
    assert len(responses.calls) == 1


@responses.activate
def test_install_command_where_community_package_should_label_it_and_lock_its_shelf(tmp_path: Path):
    # Arrange
    content = add_shelf(BASE, SHELF).replace(
        "assets:\n  tafsir-muyassar:\n    version",
        'assets:\n  tafsir-notes:\n    shelf: "tafsir-center/notes"\n    version',
    )
    (tmp_path / "quran-assets.yaml").write_text(content)
    responses.add(
        responses.POST,
        f"{REGISTRY}/packages/resolve/manifest/",
        json={
            "results": [
                {
                    "slug": "tafsir-notes",
                    "asset_version_id": 1,
                    "resolved_version": "1.2.0",
                    "asset_name": "Tafsir Notes",
                    "download_url": "https://cdn.itqan.dev/notes.csv",
                    "shelf": SHELF,
                }
            ]
        },
        match=[matchers.json_params_matcher({"assets": {"tafsir-notes": {"version": "^1.0.0", "shelf": SHELF}}})],
    )
    responses.add(responses.GET, "https://cdn.itqan.dev/notes.csv", body=b"surah,ayah,text\n")

    # Act
    result = CliRunner().invoke(
        cli,
        [
            "install",
            "-m",
            str(tmp_path / "quran-assets.yaml"),
            "-l",
            str(tmp_path / "quran-assets.lock"),
            "--registry-url",
            REGISTRY,
            "--no-progress",
        ],
    )

    # Assert
    assert result.exit_code == 0, result.output
    assert "tafsir-notes [1.2.0] (community: tafsir-center/notes)" in result.output
    assert "not reviewed by Itqan" in result.output
    lock = parse_lockfile_content((tmp_path / "quran-assets.lock").read_bytes())
    assert lock.assets["tafsir-notes"].shelf == SHELF


# --- shelves with formats ---

NOTES_WITH_FORMATS = {**NOTES, "formats": ["csv", "json", "sqlite"]}


@responses.activate
def test_add_command_where_shelf_package_with_format_should_record_shelf_and_format(tmp_path: Path):
    # Arrange
    (tmp_path / "quran-assets.yaml").write_text(BASE)
    _mock_catalog(NOTES_WITH_FORMATS, search="tafsir-notes", shelf=SHELF)
    responses.add(
        responses.POST,
        f"{REGISTRY}/packages/resolve/manifest/",
        json={
            "results": [
                {
                    "slug": "tafsir-muyassar",
                    "asset_version_id": 1,
                    "resolved_version": "1.0.0",
                    "asset_name": "Tafsir Muyassar",
                    "download_url": "https://cdn.itqan.dev/muyassar.csv",
                },
                {
                    "slug": "tafsir-notes",
                    "asset_version_id": 2,
                    "resolved_version": "1.2.0",
                    "asset_name": "Tafsir Notes",
                    "download_url": "https://cdn.itqan.dev/notes.json",
                    "shelf": SHELF,
                    "format": "json",
                },
            ]
        },
        match=[
            matchers.json_params_matcher(
                {
                    "assets": {
                        "tafsir-muyassar": {"version": "^1.0.0"},
                        "tafsir-notes": {"version": "^1.2.0", "shelf": SHELF, "format": "json"},
                    }
                }
            )
        ],
    )
    responses.add(responses.GET, "https://cdn.itqan.dev/muyassar.csv", body=b"surah,ayah,text\n")
    responses.add(responses.GET, "https://cdn.itqan.dev/notes.json", body=b"[]")

    # Act
    result = CliRunner().invoke(
        cli,
        [
            "add",
            f"{SHELF}/tafsir-notes",
            "--format",
            "JSON",
            "-m",
            str(tmp_path / "quran-assets.yaml"),
            "-l",
            str(tmp_path / "quran-assets.lock"),
            "--registry-url",
            REGISTRY,
        ],
    )

    # Assert
    assert result.exit_code == 0, result.output
    manifest = _manifest(tmp_path)
    assert manifest.shelves == (SHELF,)
    entry = manifest.assets["tafsir-notes"]
    assert (entry.shelf, entry.format, entry.version) == (SHELF, "json", "^1.2.0")
    assert (
        '    shelf: "tafsir-center/notes"\n    format: "json"\n    version: "^1.2.0"\n'
        in (tmp_path / "quran-assets.yaml").read_text()
    )
    raw_lock = (tmp_path / "quran-assets.lock").read_bytes()
    assert b'    shelf: "tafsir-center/notes"\n    format: "json"\n    constraint:' in raw_lock
    locked = parse_lockfile_content(raw_lock).assets["tafsir-notes"]
    assert (locked.shelf, locked.format, locked.version) == (SHELF, "json", "1.2.0")
    state, _, _ = evaluate_lockfile_state(tmp_path / "quran-assets.yaml", tmp_path / "quran-assets.lock")
    assert state == LockfileState.FRESH


@pytest.mark.parametrize(
    ("lock_shelf", "lock_format"),
    [(None, "json"), (SHELF, None), (SHELF, "sqlite")],
    ids=["lock-lacks-shelf", "lock-lacks-format", "lock-has-other-format"],
)
def test_evaluate_lockfile_state_where_shelf_entry_with_format_differs_should_be_stale(
    tmp_path: Path, lock_shelf: str | None, lock_format: str | None
):
    # Arrange
    manifest = tmp_path / "quran-assets.yaml"
    manifest.write_text(
        add_shelf(
            'schema_version: 1\nassets:\n  tafsir-notes:\n    shelf: "tafsir-center/notes"\n'
            '    format: "json"\n    version: "^1.0.0"\n',
            SHELF,
        )
    )
    lockfile = tmp_path / "quran-assets.lock"
    lockfile.write_bytes(
        serialize_lockfile(
            AssetLockfile(
                lockfile_version=1,
                manifest_schema_version=1,
                assets={
                    "tafsir-notes": LockfileEntry(
                        "tafsir-notes", "^1.0.0", "1.2.0", shelf=lock_shelf, format=lock_format
                    )
                },
            )
        )
    )

    # Act
    state, _, _ = evaluate_lockfile_state(manifest, lockfile)

    # Assert
    assert state == LockfileState.STALE


@responses.activate
def test_browse_command_where_manifest_has_shelf_should_list_its_packages_with_formats(tmp_path: Path):
    # Arrange
    (tmp_path / "quran-assets.yaml").write_text(add_shelf(BASE, SHELF))
    _mock_catalog({**OFFICIAL, "formats": ["csv", "json"]}, search="tafsir")
    _mock_catalog(NOTES_WITH_FORMATS, search="tafsir", shelf=SHELF)

    # Act
    table = _run(tmp_path, "browse", "tafsir", "--no-interactive")
    as_json = _run(tmp_path, "browse", "tafsir", "--json")

    # Assert
    assert table.exit_code == 0, table.output
    rows = {line.split()[0].lstrip("* "): line for line in table.output.splitlines() if "tafsir" in line}
    assert "FORMATS" in table.output.splitlines()[0]
    assert "csv,json,sqlite" in rows[f"{SHELF}/tafsir-notes"]
    assert as_json.exit_code == 0, as_json.output
    listed = {(item["shelf"], item["slug"]): item["formats"] for item in json.loads(as_json.output)}
    assert listed[(SHELF, "tafsir-notes")] == ["csv", "json", "sqlite"]
    assert listed[(None, "tafsir-muyassar")] == ["csv", "json"]


def test_choice_description_where_shelf_package_has_formats_should_show_both():
    # Arrange
    package = CatalogPackage(
        slug="tafsir-notes",
        name="Tafsir Notes",
        category="text",
        is_open_access=True,
        languages=(),
        shelf=SHELF,
        formats=("csv", "json"),
    )

    # Act
    description = browse.choice_description(package, has_api_key=False)

    # Assert
    assert "community package from tafsir-center/notes" in description
    assert "formats: csv, json" in description
