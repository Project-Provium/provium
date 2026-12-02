"""Artifact transfer retains integrity and immutable references."""

from pathlib import Path

import pytest

from provium_cloud.artifacts import open_artifacts
from provium_cloud.deployment import BackendConfiguration


def test_upload_survives_input_removal_and_fetch_does_not_overwrite(tmp_path, document):
    with open_artifacts(
        BackendConfiguration(
            backend="file", options={"location": str(tmp_path / "store")}
        )
    ) as store:
        reference = store.put(str(document))
        original = document.read_bytes()
        document.unlink()
        destination = tmp_path / "fetched.pa"
        store.fetch(reference, str(destination))
        assert destination.read_bytes() == original
        destination.write_text("unrelated")
        with pytest.raises(FileExistsError):
            store.fetch(reference, str(destination))


def test_corruption_is_detected(tmp_path, document):
    with open_artifacts(
        BackendConfiguration(
            backend="file", options={"location": str(tmp_path / "store")}
        )
    ) as store:
        reference = store.put(str(document))
        from urllib.parse import urlparse

        Path(urlparse(reference["location"]).path).write_text("corrupted")
        with pytest.raises((ValueError, EOFError)):
            store.verify(
                {"source": reference},
                {"source": reference["fingerprint"]["provenance"]},
            )


def test_backend_options_and_unknown_backend_are_validated(tmp_path):
    with pytest.raises(ValueError):
        open_artifacts(BackendConfiguration(backend="unknown"))
    with pytest.raises(ValueError):
        open_artifacts(
            BackendConfiguration(
                backend="file", options={"location": str(tmp_path), "typo": True}
            )
        )


def test_backend_location_mismatch_and_custom_factory(tmp_path, monkeypatch):
    from types import SimpleNamespace

    for backend, location in [("file", "s3://bucket/path"), ("s3", str(tmp_path))]:
        with pytest.raises(ValueError, match="location"):
            open_artifacts(
                BackendConfiguration(backend=backend, options={"location": location})
            )
    sentinel = object()
    monkeypatch.setattr(
        "provium_cloud.artifacts.entry_points",
        lambda **kwargs: [SimpleNamespace(load=lambda: lambda options: sentinel)],
    )
    assert open_artifacts(BackendConfiguration(backend="custom")) is sentinel


def test_managed_artifact_can_be_bound_again_without_copy(tmp_path, document):
    with open_artifacts(
        BackendConfiguration(
            backend="file", options={"location": str(tmp_path / "store")}
        )
    ) as store:
        uploaded = store.put(str(document))
        assert store.put(uploaded["location"]) == uploaded
        assert len(list((tmp_path / "store").rglob("*.pa"))) == 1


def test_external_file_under_cache_directory_is_pinned(tmp_path, document):
    cache = tmp_path / "store"
    with open_artifacts(
        BackendConfiguration(backend="file", options={"location": str(cache)})
    ) as store:
        incoming = cache / "artifacts" / "incoming.pa"
        incoming.parent.mkdir()
        document.rename(incoming)
        reference = store.put(str(incoming))
        incoming.unlink()
        assert Path(store.materialize(reference)).is_file()


def test_remote_verification_releases_downloads_in_long_running_controller(
    tmp_path, document, monkeypatch
):
    from shutil import copyfile
    from unittest.mock import Mock

    monkeypatch.setattr("boto3.client", lambda *a, **kw: sdk)
    sdk = Mock()
    sdk.download_file.side_effect = lambda bucket, key, dest: copyfile(document, dest)
    with open_artifacts(
        BackendConfiguration(
            backend="s3",
            options={
                "location": "s3://bucket/cache",
                "scratch_directory": str(tmp_path),
            },
        )
    ) as backend:
        reference = backend.inspect(str(document))
        reference["location"] = "s3://bucket/cache/file.pa"
        backend.verify(
            {"output": reference}, {"output": reference["fingerprint"]["provenance"]}
        )
        assert not list(tmp_path.glob("provium-downloads-*/download-*.pa"))


def test_cache_verification_handles_older_pipeline_s3_errors(tmp_path, monkeypatch):
    from botocore.exceptions import ClientError

    def missing(*args):
        raise ClientError({"Error": {"Code": "404"}}, "HeadObject")

    with open_artifacts(
        BackendConfiguration(backend="file", options={"location": str(tmp_path)})
    ) as backend:
        # provium-pipeline 2.4.0 exposes the SDK error directly.
        monkeypatch.setattr("provium_pipeline.store.ArtifactStore.verify", missing)
        with pytest.raises(FileNotFoundError):
            backend.verify({}, {})
