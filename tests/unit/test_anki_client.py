import base64
import fnmatch
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from md2anki.anki_client import AnkiClient


@dataclass
class FakeParsed:
    source_file: str = "a.md"
    line_idx_h4: int | None = 1
    deck_full: str = "Deck::Parent"
    h4_heading_pure: str = "Question"
    anki_note_id: str | None = None
    delete_requested: bool = False
    no_anki: bool = False
    model_name: str = "Basic"
    front_md: str = "F"
    back_md: str = "B"


@dataclass
class FakeMedia:
    filename: str
    source_ref: str
    base64_data: str = "ZGF0YQ=="
    abs_path: str | None = None


@dataclass
class FakeRendered:
    parsed: FakeParsed
    front_html: str = "<p>F</p>"
    back_html_with_footer: str = "<p>B</p>"
    media_files: list[FakeMedia] = field(default_factory=list)
    obsidian_url: str | None = None

    @property
    def model_name(self) -> str:
        return self.parsed.model_name

    @property
    def anki_fields(self) -> dict[str, str]:
        if self.model_name == "Cloze":
            return {"Text": self.front_html, "Back Extra": self.back_html_with_footer}
        return {"Front": self.front_html, "Back": self.back_html_with_footer}


def _new_client(tmp_path: Path, apply_changes: bool = False) -> AnkiClient:
    client = AnkiClient(
        anki_connect_url="http://127.0.0.1:8765",
        sync_state_file=tmp_path / "sync_state.json",
        apply_changes=False,
    )
    client.apply_changes = apply_changes
    return client


def _media_api(action, media, **params):
    if action == "storeMediaFile":
        name = params["filename"]
        media[name] = (
            params["data"] if "data" in params
            else base64.b64encode(Path(params["path"]).read_bytes()).decode("ascii")
        )
        return True, name
    if action == "getMediaFilesNames":
        return True, sorted(name for name in media if fnmatch.fnmatchcase(name, params["pattern"]))
    if action == "retrieveMediaFile":
        return True, media.get(params["filename"], False)
    raise AssertionError(f"unexpected action: {action}")


def test_validate_model_contracts_accepts_exact_builtin_fields(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=True)
    calls: list[tuple[str, str]] = []

    def _invoke(action, **params):
        calls.append((action, params["modelName"]))
        fields = {
            "Basic": ["Front", "Back"],
            "Cloze": ["Text", "Back Extra"],
        }
        return True, fields[params["modelName"]]

    client.invoke = _invoke
    notes = [
        FakeRendered(parsed=FakeParsed(model_name="Basic")),
        FakeRendered(parsed=FakeParsed(model_name="Cloze", front_md="{{c1::x}}", back_md="")),
    ]

    errors = client.validate_model_contracts(notes)

    assert errors == []
    assert calls == [("modelFieldNames", "Basic"), ("modelFieldNames", "Cloze")]


def test_validate_model_contracts_rejects_remote_field_mismatch(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=True)
    client.invoke = lambda action, **params: (True, ["Text", "Extra"])
    note = FakeRendered(parsed=FakeParsed(model_name="Cloze", front_md="{{c1::x}}", back_md=""))

    errors = client.validate_model_contracts([note])

    assert len(errors) == 1
    assert "Cloze field contract mismatch" in errors[0]
    assert "Back Extra" in errors[0]


def test_validate_model_contracts_rejects_invalid_outbound_fields_before_remote_query(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=True)

    def _unexpected_invoke(*args, **kwargs):
        raise AssertionError("remote query must not run for an invalid local payload")

    client.invoke = _unexpected_invoke
    note = SimpleNamespace(model_name="Cloze", anki_fields={"Text": "{{c1::x}}", "Extra": "wrong"})

    errors = client.validate_model_contracts([note])

    assert len(errors) == 1
    assert "invalid outbound fields for Cloze" in errors[0]


def test_sync_dry_run_has_no_side_effects(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=False)

    def _unexpected_invoke(*args, **kwargs):
        raise AssertionError("invoke should not be called in dry-run")

    client.invoke = _unexpected_invoke

    notes = [
        FakeRendered(parsed=FakeParsed(anki_note_id=None)),
        FakeRendered(parsed=FakeParsed(anki_note_id="123", delete_requested=True)),
        FakeRendered(parsed=FakeParsed(no_anki=True)),
    ]

    result = client.sync(notes)

    assert result.added == 0
    assert result.updated == 0
    assert result.deleted == 0
    assert result.failed == 0
    assert result.skipped == 1
    assert {item["action"] for item in result.dry_run_actions} == {"would_add", "would_delete", "skip_noanki"}
    assert not (tmp_path / "sync_state.json").exists()


def test_save_state_retries_transient_permission_error(tmp_path: Path, monkeypatch):
    client = _new_client(tmp_path, apply_changes=True)
    client.state["items"]["123"] = {"content_hash": "abc"}
    real_replace = Path.replace
    replace_attempts = 0
    sleep_calls: list[float] = []

    def _flaky_replace(path: Path, target: Path):
        nonlocal replace_attempts
        replace_attempts += 1
        if replace_attempts < 3:
            raise PermissionError(5, "target is temporarily locked")
        return real_replace(path, target)

    monkeypatch.setattr(Path, "replace", _flaky_replace)
    monkeypatch.setattr("md2anki.anki_client.time.sleep", sleep_calls.append)

    client.save_state()

    assert replace_attempts == 3
    assert len(sleep_calls) == 2
    assert (tmp_path / "sync_state.json").exists()


def test_sync_add_creates_note_and_state(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=False)
    client.apply_changes = True
    calls: list[str] = []
    add_payload = {}
    stored = {}

    def _invoke(action, **params):
        calls.append(action)
        if action == "createDeck":
            return True, None
        if action == "addNote":
            add_payload.update(params["note"])
            return True, 321
        return _media_api(action, stored, **params)

    client.invoke = _invoke
    note = FakeRendered(parsed=FakeParsed(), media_files=[FakeMedia(filename="a.png", source_ref="a.png")])

    result = client.sync([note])

    assert result.added == 1
    assert result.failed == 0
    assert result.bindings_to_writeback[0]["anki_note_id"] == "321"
    assert "321" in client.state["items"]
    assert (tmp_path / "sync_state.json").exists()
    assert calls == ["createDeck", "storeMediaFile", "getMediaFilesNames", "retrieveMediaFile", "addNote"]
    assert add_payload["modelName"] == "Basic"
    assert add_payload["fields"] == {"Front": "<p>F</p>", "Back": "<p>B</p>"}


def test_sync_uses_unchanged_media_name_returned_by_older_anki(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=True)
    add_payload: dict = {}
    media_name = "Pasted image.png"

    def _invoke(action, **params):
        if action == "createDeck":
            return True, None
        if action == "storeMediaFile":
            return True, params["filename"]
        if action == "getMediaFilesNames":
            return True, [media_name]
        if action == "retrieveMediaFile":
            assert params["filename"] == media_name
            return True, "ZGF0YQ=="
        if action == "addNote":
            add_payload.update(params["note"])
            return True, 322
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke
    note = FakeRendered(
        parsed=FakeParsed(),
        front_html=f'<img src="{media_name}">',
        media_files=[FakeMedia(filename=media_name, source_ref=media_name)],
    )

    result = client.sync([note])

    assert result.added == 1
    assert add_payload["fields"]["Front"] == f'<img src="{media_name}">'


@pytest.mark.parametrize("use_path", [False, True])
@pytest.mark.parametrize("returned_name", ["Pasted image.png", "pasted image.png"])
@pytest.mark.parametrize("stored_name", ["Pasted image.png", "pasted image.png"])
def test_store_media_uses_directory_case(
    tmp_path: Path, use_path: bool, returned_name: str, stored_name: str
):
    client = _new_client(tmp_path, apply_changes=True)
    calls: list[str] = []

    def _invoke(action, **params):
        calls.append(action)
        if action == "storeMediaFile":
            assert ("path" in params) == use_path
            return True, returned_name
        if action == "getMediaFilesNames":
            assert fnmatch.fnmatchcase(stored_name, params["pattern"])
            return True, [stored_name]
        if action == "retrieveMediaFile":
            assert params["filename"] == stored_name
            return True, "ZGF0YQ=="
        raise AssertionError(action)

    client.invoke = _invoke
    media = FakeMedia(
        filename="Pasted image.png",
        source_ref="Pasted image.png",
        abs_path="D:/image.png" if use_path else None,
    )

    ok, error, status, actual = client._store_media(media)

    assert ok and error is None
    assert actual == stored_name
    assert status == ("uploaded(path)" if use_path else "uploaded(data)")
    assert calls == ["storeMediaFile", "getMediaFilesNames", "retrieveMediaFile"]


def test_media_case_lookup_prefers_an_exact_directory_name(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=True)
    client.invoke = lambda action, **params: (True, ["image.png", "Image.png"])

    assert client._canonical_media_filename("Image.png") == ("Image.png", None)


def test_media_case_lookup_rejects_ambiguous_case_variants(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=True)
    client.invoke = lambda action, **params: (True, ["image.png", "Image.png"])

    actual, error = client._canonical_media_filename("IMAGE.png")

    assert actual is None
    assert "2 matching directory entries" in error


def test_media_case_query_failure_prevents_note_creation(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=True)
    calls: list[str] = []

    def _invoke(action, **params):
        calls.append(action)
        if action == "createDeck":
            return True, None
        if action == "storeMediaFile":
            return True, "Pasted image.png"
        if action == "getMediaFilesNames":
            return False, "directory query failed"
        raise AssertionError(action)

    client.invoke = _invoke
    note = FakeRendered(
        parsed=FakeParsed(),
        media_files=[FakeMedia(filename="Pasted image.png", source_ref="Pasted image.png")],
    )

    result = client.sync([note])

    assert result.failed == 1
    assert result.added == 0
    assert "directory query failed" in result.errors[0]
    assert "addNote" not in calls


def test_media_timeout_recovery_uses_directory_case(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=True)

    def _invoke(action, **params):
        if action == "storeMediaFile":
            return False, "Read timed out"
        if action == "retrieveMediaFile":
            return True, "ZGF0YQ=="
        if action == "getMediaFilesNames":
            return True, ["pasted image.png"]
        raise AssertionError(action)

    client.invoke = _invoke
    ok, error, status, actual = client._store_media(
        FakeMedia(filename="Pasted image.png", source_ref="Pasted image.png")
    )

    assert ok and error is None
    assert status == "uploaded(verified)"
    assert actual == "pasted image.png"


def test_sync_add_uses_builtin_cloze_model_and_fields(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=True)
    add_payload = {}

    def _invoke(action, **params):
        if action == "createDeck":
            return True, None
        if action == "addNote":
            add_payload.update(params["note"])
            return True, 654
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke
    note = FakeRendered(
        parsed=FakeParsed(model_name="Cloze", front_md="Q {{c1::A}}", back_md="Extra"),
        front_html="<p>Q {{c1::A}}</p>",
        back_html_with_footer="<p>Extra</p><div>source</div>",
    )

    result = client.sync([note])

    assert result.added == 1
    assert add_payload["modelName"] == "Cloze"
    assert add_payload["fields"] == {
        "Text": "<p>Q {{c1::A}}</p>",
        "Back Extra": "<p>Extra</p><div>source</div>",
    }


def test_sync_update_uses_model_specific_fields(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=True)
    update_payload = {}
    note = FakeRendered(
        parsed=FakeParsed(
            anki_note_id="655",
            model_name="Cloze",
            front_md="Q {{c1::updated}}",
            back_md="Extra",
        ),
        front_html="<p>Q {{c1::updated}}</p>",
        back_html_with_footer="<p>Extra</p><div>source</div>",
    )
    client.state["items"]["655"] = {
        "content_hash": "stale",
        "deck_full": "Deck::Parent",
        "obsidian_url": None,
    }

    def _invoke(action, **params):
        if action in {"createDeck", "updateNoteFields"}:
            if action == "updateNoteFields":
                update_payload.update(params["note"])
            return True, None
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke

    result = client.sync([note])

    assert result.updated == 1
    assert update_payload == {
        "id": 655,
        "fields": {
            "Text": "<p>Q {{c1::updated}}</p>",
            "Back Extra": "<p>Extra</p><div>source</div>",
        },
    }


def test_finalize_added_cloze_note_uses_text_and_extra_fields(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=True)
    client.state["items"]["656"] = {"obsidian_url": None}
    update_payload = {}
    note = FakeRendered(
        parsed=FakeParsed(anki_note_id="656", model_name="Cloze", front_md="Q {{c1::A}}", back_md=""),
        front_html="<p>Q {{c1::A}}</p>",
        back_html_with_footer='<div><a href="obsidian://open">open in Obsidian</a></div>',
        obsidian_url="obsidian://open",
    )

    def _invoke(action, **params):
        assert action == "updateNoteFields"
        update_payload.update(params["note"])
        return True, None

    client.invoke = _invoke
    client.save_state = lambda: (_ for _ in ()).throw(
        AssertionError("footer finalization must not save state per note")
    )

    success, error = client.finalize_added_note_url("656", note)

    assert success is True
    assert error is None
    assert update_payload == {
        "id": 656,
        "fields": {
            "Text": "<p>Q {{c1::A}}</p>",
            "Back Extra": '<div><a href="obsidian://open">open in Obsidian</a></div>',
        },
    }
    assert client.state["items"]["656"]["obsidian_url"] == note.obsidian_url


def test_content_hash_uses_markdown_semantics_not_rendered_html(tmp_path: Path):
    client = _new_client(tmp_path)
    parsed = FakeParsed(model_name="Cloze", front_md="Q {{c1::A}}", back_md="Extra")
    first = FakeRendered(parsed=parsed, front_html="<p>first view</p>", back_html_with_footer="first footer")
    second = FakeRendered(parsed=parsed, front_html="<p>restyled view</p>", back_html_with_footer="new footer")

    assert client.compute_content_hash(first) == client.compute_content_hash(second)


def test_sync_skips_when_hash_unchanged(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=False)
    client.apply_changes = True
    note = FakeRendered(parsed=FakeParsed(anki_note_id="555"))
    digest = client.compute_content_hash(note)
    client.state["items"]["555"] = {
        "content_hash": digest,
        "deck_full": "Deck::Parent",  # matches note.parsed.deck_full → fully skipped
        "obsidian_url": None,  # matches note.obsidian_url (also None) → no URL drift
        "updated_ts": "2026-03-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Question",
    }

    def _unexpected_invoke(*args, **kwargs):
        raise AssertionError("invoke should not be called when hash unchanged")

    client.invoke = _unexpected_invoke

    result = client.sync([note])

    assert result.skipped == 1
    assert result.updated == 0


def test_sync_delete_success_removes_state_and_returns_writeback(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=False)
    client.apply_changes = True
    client.state["items"]["777"] = {
        "content_hash": "old",
        "updated_ts": "2026-03-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Question",
    }

    def _delete_ok(note_id: str):
        assert note_id == "777"
        return True, None

    client.delete_note = _delete_ok
    note = FakeRendered(parsed=FakeParsed(anki_note_id="777", delete_requested=True, line_idx_h4=10))

    result = client.sync([note])

    assert result.deleted == 1
    assert "777" not in client.state["items"]
    assert result.deletions_to_writeback == [{"source_file": "a.md", "line_idx_h4": 10, "anki_note_id": "777"}]


def test_sync_delete_missing_id_reports_failure(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=False)
    client.apply_changes = True
    note = FakeRendered(parsed=FakeParsed(anki_note_id=None, delete_requested=True))

    result = client.sync([note])

    assert result.failed == 1
    assert any("delete requested but missing anki_note_id" in err for err in result.errors)


def test_sync_media_upload_is_deduplicated_across_notes(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=True)
    calls: list[str] = []
    stored = {}

    def _invoke(action, **params):
        calls.append(action)
        if action == "createDeck":
            return True, None
        if action == "addNote":
            return True, 1000 + len([x for x in calls if x == "addNote"])
        return _media_api(action, stored, **params)

    client.invoke = _invoke

    shared_media = FakeMedia(filename="same.png", source_ref="same.png", base64_data="ZGF0YQ==")
    note1 = FakeRendered(parsed=FakeParsed(h4_heading_pure="Q1"), media_files=[shared_media])
    note2 = FakeRendered(parsed=FakeParsed(h4_heading_pure="Q2"), media_files=[shared_media])

    result = client.sync([note1, note2])

    assert result.added == 2
    assert calls.count("storeMediaFile") == 1


def test_sync_fail_fast_stops_after_first_failure(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=True)
    client.fail_fast = True

    def _invoke(action, **params):
        if action == "createDeck":
            return True, None
        if action == "addNote":
            return False, "simulated add failure"
        return True, None

    client.invoke = _invoke

    notes = [
        FakeRendered(parsed=FakeParsed(h4_heading_pure="Q1")),
        FakeRendered(parsed=FakeParsed(h4_heading_pure="Q2")),
    ]
    result = client.sync(notes)

    assert result.failed == 1
    assert result.added == 0
    assert len(result.errors) == 1


def test_invoke_retries_on_timeout(monkeypatch, tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=True)
    client.max_retries = 2
    client.retry_backoff_seconds = 0
    client.request_timeout_seconds = 1

    attempts = {"count": 0}

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"error": None, "result": 123}

    def _post(*args, **kwargs):
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise requests.exceptions.Timeout("timeout")
        return _Resp()

    monkeypatch.setattr("md2anki.anki_client.requests.post", _post)

    ok, result = client.invoke("deckNamesAndIds")

    assert ok is True
    assert result == 123
    assert attempts["count"] == 3


def test_prewarm_then_sync_skips_store_media(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=True)
    calls: list[str] = []
    stored = {}

    def _invoke(action, **params):
        calls.append(action)
        if action == "createDeck":
            return True, None
        if action == "addNote":
            return True, 888
        return _media_api(action, stored, **params)

    client.invoke = _invoke

    media = FakeMedia(filename="x.png", source_ref="x.png", base64_data="AAAA")
    note = FakeRendered(parsed=FakeParsed(), media_files=[media])

    prewarm = client.prewarm_media([note])
    result = client.sync([note])

    assert prewarm.uploaded == 1
    assert prewarm.failed == 0
    assert result.added == 1
    assert calls.count("storeMediaFile") == 1


def test_media_upload_prefers_path_when_available(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=True)
    captured_params = {}
    stored = {}

    def _invoke(action, **params):
        if action == "storeMediaFile":
            captured_params.update(params)
        return _media_api(action, stored, **params)

    client.invoke = _invoke

    path = tmp_path / "big.gif"
    path.write_bytes(b"\0\0\0")
    media = FakeMedia(filename=path.name, source_ref=path.name, base64_data="AAAA", abs_path=str(path))
    result = client.prewarm_media([FakeRendered(parsed=FakeParsed(), media_files=[media])])

    assert result.uploaded == 1
    assert captured_params.get("path") == str(path)
    assert "data" not in captured_params


def test_media_upload_falls_back_to_data_when_path_fails(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=True)
    store_calls: list[dict] = []
    stored = {}

    def _invoke(action, **params):
        if action == "storeMediaFile":
            store_calls.append(params)
            if "path" in params:
                return False, "path failed"
        return _media_api(action, stored, **params)

    client.invoke = _invoke

    media = FakeMedia(filename="big.gif", source_ref="big.gif", base64_data="AAAA", abs_path="D:/x/big.gif")
    result = client.prewarm_media([FakeRendered(parsed=FakeParsed(), media_files=[media])])

    assert result.uploaded == 1
    assert len(store_calls) == 2
    assert "path" in store_calls[0]
    assert "data" in store_calls[1]


@pytest.mark.parametrize("stored_bytes_match", [True, False])
def test_media_timeout_requires_matching_readback(tmp_path: Path, stored_bytes_match: bool):
    client = _new_client(tmp_path, apply_changes=True)

    def _invoke(action, **params):
        if action == "storeMediaFile":
            return False, "Read timed out. (read timeout=30.0)"
        if action == "retrieveMediaFile":
            return True, "AAAA" if stored_bytes_match else "R0lGODlh"
        if action == "getMediaFilesNames":
            return True, ["big.gif"]
        return True, None

    client.invoke = _invoke

    media = FakeMedia(filename="big.gif", source_ref="big.gif", base64_data="AAAA", abs_path="D:/x/big.gif")
    result = client.prewarm_media([FakeRendered(parsed=FakeParsed(), media_files=[media])])

    assert result.failed == int(not stored_bytes_match)
    assert result.uploaded == int(stored_bytes_match)
    if not stored_bytes_match:
        assert "uploaded bytes do not match source" in result.errors[0]


def test_prewarm_progress_reports_upload_mode(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=True)
    statuses: list[str] = []
    stored = {}

    def _progress(stage, current, total, name, status):
        if stage == "media":
            statuses.append(status)

    client.invoke = lambda action, **params: _media_api(action, stored, **params)

    path = tmp_path / "ok.png"
    path.write_bytes(b"\0\0\0")
    media = FakeMedia(filename=path.name, source_ref=path.name, base64_data="AAAA", abs_path=str(path))
    result = client.prewarm_media([FakeRendered(parsed=FakeParsed(), media_files=[media])], progress_callback=_progress)

    assert result.uploaded == 1
    assert statuses == ["uploaded(path)"]


# ---------------------------------------------------------------------------
# Media fingerprint persistence: cross-run dedup
# ---------------------------------------------------------------------------


def test_media_fingerprint_persisted_after_prewarm(tmp_path: Path):
    """After prewarm, uploaded_media is saved to sync_state.json."""
    client = _new_client(tmp_path, apply_changes=True)

    stored = {}
    client.invoke = lambda action, **params: _media_api(action, stored, **params)

    media = FakeMedia(filename="img.png", source_ref="img.png")
    client.prewarm_media([FakeRendered(parsed=FakeParsed(), media_files=[media])])

    import json as _json
    state = _json.loads((tmp_path / "sync_state.json").read_text())
    assert "img.png" in state.get("uploaded_media", {})


def test_prewarm_skips_media_already_uploaded_in_previous_run(tmp_path: Path):
    """Second run: media with same fingerprint is skipped (storeMediaFile not called again)."""
    store_count = {"n": 0}
    stored = {}

    def _invoke(action, **params):
        if action == "storeMediaFile":
            store_count["n"] += 1
        return _media_api(action, stored, **params)

    # First run: upload
    client1 = _new_client(tmp_path, apply_changes=True)
    client1.invoke = _invoke
    media = FakeMedia(filename="img.png", source_ref="img.png")
    client1.prewarm_media([FakeRendered(parsed=FakeParsed(), media_files=[media])])

    assert store_count["n"] == 1

    # Second run: new client loads persisted state → should skip upload
    client2 = _new_client(tmp_path, apply_changes=True)
    client2.invoke = _invoke
    client2.prewarm_media([FakeRendered(parsed=FakeParsed(), media_files=[media])])

    assert store_count["n"] == 1  # still 1, not re-uploaded


def test_media_reuploaded_when_fingerprint_changes(tmp_path: Path):
    """If base64_data changes (file updated), fingerprint changes → re-uploaded."""
    store_count = {"n": 0}
    stored = {}

    def _invoke(action, **params):
        if action == "storeMediaFile":
            store_count["n"] += 1
        return _media_api(action, stored, **params)

    media_v1 = FakeMedia(filename="img.png", source_ref="img.png", base64_data="djE=")
    media_v2 = FakeMedia(filename="img.png", source_ref="img.png", base64_data="djI=")

    client1 = _new_client(tmp_path, apply_changes=True)
    client1.invoke = _invoke
    client1.prewarm_media([FakeRendered(parsed=FakeParsed(), media_files=[media_v1])])
    assert store_count["n"] == 1

    client2 = _new_client(tmp_path, apply_changes=True)
    client2.invoke = _invoke
    client2.prewarm_media([FakeRendered(parsed=FakeParsed(), media_files=[media_v2])])
    assert store_count["n"] == 2  # re-uploaded because fingerprint differs


# ---------------------------------------------------------------------------
# Deck move: state schema
# ---------------------------------------------------------------------------


def test_sync_add_stores_deck_full_in_state(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=True)

    def _invoke(action, **params):
        if action == "createDeck":
            return True, None
        if action == "addNote":
            return True, 500
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke
    note = FakeRendered(parsed=FakeParsed(deck_full="MyDeck::Chapter1"))

    result = client.sync([note])

    assert result.added == 1
    assert client.state["items"]["500"]["deck_full"] == "MyDeck::Chapter1"


def test_sync_update_stores_deck_full_in_state(tmp_path: Path):
    client = _new_client(tmp_path, apply_changes=True)
    note = FakeRendered(parsed=FakeParsed(anki_note_id="600", deck_full="MyDeck::Chapter1"))
    # pre-populate state with a different hash so update branch fires, same deck
    client.state["items"]["600"] = {
        "content_hash": "stale",
        "deck_full": "MyDeck::Chapter1",
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
    }

    def _invoke(action, **params):
        if action in {"createDeck", "updateNoteFields"}:
            return True, None
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke
    result = client.sync([note])

    assert result.updated == 1
    assert client.state["items"]["600"]["deck_full"] == "MyDeck::Chapter1"


# ---------------------------------------------------------------------------
# Deck move: skip condition
# ---------------------------------------------------------------------------


def test_sync_skip_unchanged_when_deck_full_matches_state(tmp_path: Path):
    """Hash unchanged + deck matches state → card is skipped."""
    client = _new_client(tmp_path, apply_changes=True)
    note = FakeRendered(parsed=FakeParsed(anki_note_id="700", deck_full="Deck::A"))
    digest = client.compute_content_hash(note)
    client.state["items"]["700"] = {
        "content_hash": digest,
        "deck_full": "Deck::A",
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
    }

    def _unexpected_invoke(*args, **kwargs):
        raise AssertionError("invoke should not be called")

    client.invoke = _unexpected_invoke
    result = client.sync([note])

    assert result.skipped == 1
    assert result.updated == 0


def test_sync_deck_only_move_for_legacy_state_without_deck_full(tmp_path: Path):
    """Legacy state without deck_full: content unchanged but deck-only move is triggered."""
    client = _new_client(tmp_path, apply_changes=True)
    note = FakeRendered(parsed=FakeParsed(anki_note_id="701", deck_full="Deck::A"))
    digest = client.compute_content_hash(note)
    client.state["items"]["701"] = {
        "content_hash": digest,
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
        # no "deck_full" key → legacy
    }

    calls: list[tuple] = []

    def _invoke(action, **params):
        calls.append((action, params))
        if action == "createDeck":
            return True, None
        if action == "notesInfo":
            return True, [{"cards": [9001]}]
        if action == "changeDeck":
            return True, None
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke
    result = client.sync([note])

    assert result.updated == 1
    assert result.skipped == 0
    action_names = [c[0] for c in calls]
    assert "updateNoteFields" not in action_names
    assert "changeDeck" in action_names
    assert client.state["items"]["701"]["deck_full"] == "Deck::A"


# ---------------------------------------------------------------------------
# Deck move: happy path
# ---------------------------------------------------------------------------


def test_sync_update_moves_deck_when_deck_changed(tmp_path: Path):
    """Deck changes → notesInfo + changeDeck invoked; state updated with new deck."""
    client = _new_client(tmp_path, apply_changes=True)
    note = FakeRendered(parsed=FakeParsed(anki_note_id="800", deck_full="Deck::NewParent"))
    new_hash = client.compute_content_hash(note)
    client.state["items"]["800"] = {
        "content_hash": "stale",
        "deck_full": "Deck::OldParent",
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
    }

    calls: list[tuple] = []

    def _invoke(action, **params):
        calls.append((action, params))
        if action == "createDeck":
            return True, None
        if action == "updateNoteFields":
            return True, None
        if action == "notesInfo":
            return True, [{"cards": [1001, 1002]}]
        if action == "changeDeck":
            assert params["cards"] == [1001, 1002]
            assert params["deck"] == "Deck::NewParent"
            return True, None
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke
    result = client.sync([note])

    assert result.updated == 1
    assert result.failed == 0
    assert result.errors == []
    action_names = [c[0] for c in calls]
    assert "notesInfo" in action_names
    assert "changeDeck" in action_names
    assert client.state["items"]["800"]["deck_full"] == "Deck::NewParent"


def test_sync_update_no_deck_move_when_deck_unchanged(tmp_path: Path):
    """State has same deck as current note → changeDeck must NOT be called."""
    client = _new_client(tmp_path, apply_changes=True)
    note = FakeRendered(parsed=FakeParsed(anki_note_id="801", deck_full="Deck::Same"))
    client.state["items"]["801"] = {
        "content_hash": "stale",
        "deck_full": "Deck::Same",
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
    }

    calls: list[str] = []

    def _invoke(action, **params):
        calls.append(action)
        if action in {"createDeck", "updateNoteFields"}:
            return True, None
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke
    result = client.sync([note])

    assert result.updated == 1
    assert "changeDeck" not in calls
    assert "notesInfo" not in calls


def test_sync_update_triggers_deck_move_when_legacy_state_has_no_deck(tmp_path: Path):
    """Content changed + legacy state without deck_full → fields updated AND deck move triggered."""
    client = _new_client(tmp_path, apply_changes=True)
    # old hash was computed with OldParent deck; new note has NewParent (hash will differ)
    old_note = FakeRendered(parsed=FakeParsed(anki_note_id="802", deck_full="Deck::OldParent"))
    old_hash = client.compute_content_hash(old_note)
    client.state["items"]["802"] = {
        "content_hash": old_hash,  # stale → will trigger update
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
        # no deck_full key → legacy; old_deck will be None → triggers move
    }

    note = FakeRendered(parsed=FakeParsed(anki_note_id="802", deck_full="Deck::NewParent"))
    calls: list[str] = []

    def _invoke(action, **params):
        calls.append(action)
        if action in {"createDeck", "updateNoteFields"}:
            return True, None
        if action == "notesInfo":
            return True, [{"cards": [8001]}]
        if action == "changeDeck":
            return True, None
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke
    result = client.sync([note])

    assert result.updated == 1
    assert result.failed == 0
    assert "changeDeck" in calls
    assert client.state["items"]["802"]["deck_full"] == "Deck::NewParent"


# ---------------------------------------------------------------------------
# Deck move: failure handling and retry
# ---------------------------------------------------------------------------


def test_sync_deck_move_failure_retains_old_deck_in_state(tmp_path: Path):
    """changeDeck failure → state keeps old deck_full so next sync can retry."""
    client = _new_client(tmp_path, apply_changes=True)
    note = FakeRendered(parsed=FakeParsed(anki_note_id="900", deck_full="Deck::New"))
    client.state["items"]["900"] = {
        "content_hash": "stale",
        "deck_full": "Deck::Old",
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
    }

    def _invoke(action, **params):
        if action in {"createDeck", "updateNoteFields"}:
            return True, None
        if action == "notesInfo":
            return True, [{"cards": [2001]}]
        if action == "changeDeck":
            return False, "AnkiConnect timeout"
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke
    client.sync([note])

    assert client.state["items"]["900"]["deck_full"] == "Deck::Old"


def test_sync_deck_move_failure_reports_error_but_counts_as_updated(tmp_path: Path):
    """changeDeck failure → updated counter still incremented, error appended."""
    client = _new_client(tmp_path, apply_changes=True)
    note = FakeRendered(parsed=FakeParsed(anki_note_id="901", deck_full="Deck::New"))
    client.state["items"]["901"] = {
        "content_hash": "stale",
        "deck_full": "Deck::Old",
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
    }

    def _invoke(action, **params):
        if action in {"createDeck", "updateNoteFields"}:
            return True, None
        if action == "notesInfo":
            return True, [{"cards": [2002]}]
        if action == "changeDeck":
            return False, "deck move error"
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke
    result = client.sync([note])

    assert result.updated == 1
    assert result.failed == 0
    assert len(result.errors) == 1
    assert "changeDeck failed" in result.errors[0]
    assert "Deck::Old" in result.errors[0]
    assert "Deck::New" in result.errors[0]


def test_sync_deck_move_failure_triggers_retry_on_next_sync(tmp_path: Path):
    """After a failed move (state: new hash + old deck), next sync is NOT skipped and retries."""
    client = _new_client(tmp_path, apply_changes=True)
    note = FakeRendered(parsed=FakeParsed(anki_note_id="902", deck_full="Deck::New"))
    new_hash = client.compute_content_hash(note)

    # Simulate state left by a previous sync where move failed:
    # content_hash was updated (fields are correct) but deck is still old.
    client.state["items"]["902"] = {
        "content_hash": new_hash,
        "deck_full": "Deck::Old",  # move failed previously
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
    }

    calls: list[str] = []

    def _invoke(action, **params):
        calls.append(action)
        if action in {"createDeck", "updateNoteFields"}:
            return True, None
        if action == "notesInfo":
            return True, [{"cards": [3001]}]
        if action == "changeDeck":
            return True, None
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke
    result = client.sync([note])

    assert result.skipped == 0
    assert result.updated == 1
    # deck-only move path: no updateNoteFields needed (content unchanged)
    assert "updateNoteFields" not in calls
    assert "changeDeck" in calls
    assert client.state["items"]["902"]["deck_full"] == "Deck::New"


# ---------------------------------------------------------------------------
# Deck-only move: new code path (content unchanged, deck changed)
# ---------------------------------------------------------------------------


def test_sync_deck_only_move_when_content_unchanged_but_deck_changed(tmp_path: Path):
    """Hash unchanged but deck changed → only changeDeck, no updateNoteFields."""
    client = _new_client(tmp_path, apply_changes=True)
    note = FakeRendered(parsed=FakeParsed(anki_note_id="850", deck_full="Deck::NewParent"))
    digest = client.compute_content_hash(note)
    client.state["items"]["850"] = {
        "content_hash": digest,
        "deck_full": "Deck::OldParent",
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
    }

    calls: list[str] = []

    def _invoke(action, **params):
        calls.append(action)
        if action == "createDeck":
            return True, None
        if action == "notesInfo":
            return True, [{"cards": [5001]}]
        if action == "changeDeck":
            return True, None
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke
    result = client.sync([note])

    assert result.updated == 1
    assert result.skipped == 0
    assert "updateNoteFields" not in calls
    assert "changeDeck" in calls
    assert client.state["items"]["850"]["deck_full"] == "Deck::NewParent"


def test_sync_deck_only_move_failure_keeps_old_deck_and_appends_error(tmp_path: Path):
    """Deck-only move failure: old deck kept in state, error appended, updated not incremented."""
    client = _new_client(tmp_path, apply_changes=True)
    note = FakeRendered(parsed=FakeParsed(anki_note_id="851", deck_full="Deck::NewParent"))
    digest = client.compute_content_hash(note)
    client.state["items"]["851"] = {
        "content_hash": digest,
        "deck_full": "Deck::OldParent",
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
    }

    def _invoke(action, **params):
        if action == "createDeck":
            return True, None
        if action == "notesInfo":
            return True, [{"cards": [5002]}]
        if action == "changeDeck":
            return False, "network timeout"
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke
    result = client.sync([note])

    assert result.updated == 0
    assert result.failed == 0
    assert len(result.errors) == 1
    assert "changeDeck failed" in result.errors[0]
    assert client.state["items"]["851"]["deck_full"] == "Deck::OldParent"


def test_sync_dry_run_records_would_move_deck_when_hash_unchanged(tmp_path: Path):
    """Dry-run: hash unchanged but deck differs → would_move_deck action recorded."""
    client = _new_client(tmp_path, apply_changes=False)
    note = FakeRendered(parsed=FakeParsed(anki_note_id="960", deck_full="Deck::New"))
    digest = client.compute_content_hash(note)
    client.state["items"]["960"] = {
        "content_hash": digest,
        "deck_full": "Deck::Old",
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
    }

    result = client.sync([note])

    assert len(result.dry_run_actions) == 1
    action = result.dry_run_actions[0]
    assert action["action"] == "would_move_deck"
    assert action["deck_move"] is True
    assert action["old_deck"] == "Deck::Old"
    assert action["new_deck"] == "Deck::New"


# ---------------------------------------------------------------------------
# Deck move: _move_note_to_deck unit test
# ---------------------------------------------------------------------------


def test_move_note_to_deck_calls_notesinfo_then_changedeck(tmp_path: Path):
    """_move_note_to_deck fetches card IDs via notesInfo then calls changeDeck."""
    client = _new_client(tmp_path, apply_changes=True)
    calls: list[tuple] = []

    def _invoke(action, **params):
        calls.append((action, params))
        if action == "createDeck":
            return True, None
        if action == "notesInfo":
            return True, [{"cards": [456, 789]}]
        if action == "changeDeck":
            return True, None
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke
    ok, err = client._move_note_to_deck("123", "Deck::Target")

    assert ok is True
    assert err is None
    action_names = [c[0] for c in calls]
    assert action_names == ["createDeck", "notesInfo", "changeDeck"]
    notes_info_params = calls[1][1]
    assert notes_info_params["notes"] == [123]
    change_deck_params = calls[2][1]
    assert change_deck_params["cards"] == [456, 789]
    assert change_deck_params["deck"] == "Deck::Target"


# ---------------------------------------------------------------------------
# Deck move: dry-run reporting
# ---------------------------------------------------------------------------


def test_sync_dry_run_records_deck_move_in_action(tmp_path: Path):
    """Dry-run would_update action includes deck_move=True when deck changed."""
    client = _new_client(tmp_path, apply_changes=False)
    note = FakeRendered(parsed=FakeParsed(anki_note_id="950", deck_full="Deck::New"))
    new_hash = client.compute_content_hash(note)
    # Deck differs from state even though hash is stale (content also changed for simplicity)
    client.state["items"]["950"] = {
        "content_hash": "stale",
        "deck_full": "Deck::Old",
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
    }

    result = client.sync([note])

    assert len(result.dry_run_actions) == 1
    action = result.dry_run_actions[0]
    assert action["action"] == "would_update"
    assert action["deck_move"] is True
    assert action["old_deck"] == "Deck::Old"
    assert action["new_deck"] == "Deck::New"


def test_sync_dry_run_no_deck_move_flag_when_deck_unchanged(tmp_path: Path):
    """Dry-run would_update action has deck_move=False when deck unchanged."""
    client = _new_client(tmp_path, apply_changes=False)
    note = FakeRendered(parsed=FakeParsed(anki_note_id="951", deck_full="Deck::Same"))
    client.state["items"]["951"] = {
        "content_hash": "stale",
        "deck_full": "Deck::Same",
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
    }

    result = client.sync([note])

    assert len(result.dry_run_actions) == 1
    action = result.dry_run_actions[0]
    assert action["deck_move"] is False
    assert action["old_deck"] is None
    assert action["new_deck"] is None


# ---------------------------------------------------------------------------
# obsidian_url: state persistence and URL drift
# ---------------------------------------------------------------------------


def test_sync_add_stores_obsidian_url_none_in_state(tmp_path: Path):
    """New note: state records obsidian_url=None so second sync can detect URL drift."""
    client = _new_client(tmp_path, apply_changes=True)

    def _invoke(action, **params):
        if action == "createDeck":
            return True, None
        if action == "addNote":
            return True, 600
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke
    note = FakeRendered(parsed=FakeParsed(), obsidian_url="obsidian://open?vault=V&file=a")

    result = client.sync([note])

    assert result.added == 1
    assert client.state["items"]["600"]["obsidian_url"] is None


def test_sync_update_stores_obsidian_url_in_state(tmp_path: Path):
    """Updated note: state records the rendered obsidian_url."""
    client = _new_client(tmp_path, apply_changes=True)
    url = "obsidian://open?vault=V&file=a%23%5Eanki-601"
    note = FakeRendered(parsed=FakeParsed(anki_note_id="601", deck_full="Deck::Parent"), obsidian_url=url)
    client.state["items"]["601"] = {
        "content_hash": "stale",
        "deck_full": "Deck::Parent",
        "obsidian_url": None,
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
    }

    def _invoke(action, **params):
        if action in {"createDeck", "updateNoteFields"}:
            return True, None
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke
    result = client.sync([note])

    assert result.updated == 1
    assert client.state["items"]["601"]["obsidian_url"] == url


def test_sync_skips_when_hash_deck_and_url_all_unchanged(tmp_path: Path):
    """Hash + deck + url all match state → skip entirely."""
    client = _new_client(tmp_path, apply_changes=True)
    url = "obsidian://open?vault=V&file=a%23%5Eanki-700"
    note = FakeRendered(parsed=FakeParsed(anki_note_id="700", deck_full="Deck::A"), obsidian_url=url)
    digest = client.compute_content_hash(note)
    client.state["items"]["700"] = {
        "content_hash": digest,
        "deck_full": "Deck::A",
        "obsidian_url": url,
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
    }

    def _unexpected(*args, **kwargs):
        raise AssertionError("invoke should not be called")

    client.invoke = _unexpected
    result = client.sync([note])

    assert result.skipped == 1
    assert result.updated == 0


def test_sync_url_drift_triggers_update_when_hash_unchanged(tmp_path: Path):
    """Hash and deck match, but obsidian_url differs → updateNoteFields called, URL updated in state."""
    client = _new_client(tmp_path, apply_changes=True)
    old_url = None
    new_url = "obsidian://open?vault=V&file=a%23%5Eanki-800"
    note = FakeRendered(parsed=FakeParsed(anki_note_id="800", deck_full="Deck::A"), obsidian_url=new_url)
    digest = client.compute_content_hash(note)
    client.state["items"]["800"] = {
        "content_hash": digest,
        "deck_full": "Deck::A",
        "obsidian_url": old_url,
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
    }

    calls: list[str] = []

    def _invoke(action, **params):
        calls.append(action)
        if action in {"createDeck", "updateNoteFields"}:
            return True, None
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke
    result = client.sync([note])

    assert result.updated == 1
    assert result.skipped == 0
    assert "updateNoteFields" in calls
    assert "changeDeck" not in calls
    assert client.state["items"]["800"]["obsidian_url"] == new_url


def test_sync_legacy_state_without_obsidian_url_key_triggers_drift(tmp_path: Path):
    """Legacy state has no obsidian_url key → treated as None → drifts vs rendered URL → forced update."""
    client = _new_client(tmp_path, apply_changes=True)
    new_url = "obsidian://open?vault=V&file=notes%23%5Eanki-900"
    note = FakeRendered(parsed=FakeParsed(anki_note_id="900", deck_full="Deck::A"), obsidian_url=new_url)
    digest = client.compute_content_hash(note)
    client.state["items"]["900"] = {
        "content_hash": digest,
        "deck_full": "Deck::A",
        # no obsidian_url key → legacy state
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
    }

    calls: list[str] = []

    def _invoke(action, **params):
        calls.append(action)
        if action in {"createDeck", "updateNoteFields"}:
            return True, None
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke
    result = client.sync([note])

    assert result.updated == 1
    assert result.skipped == 0
    assert "updateNoteFields" in calls
    assert client.state["items"]["900"]["obsidian_url"] == new_url


def test_sync_url_drift_failure_does_not_update_state(tmp_path: Path):
    """If updateNoteFields fails for URL drift, state obsidian_url is not changed."""
    client = _new_client(tmp_path, apply_changes=True)
    new_url = "obsidian://open?vault=V&file=a%23%5Eanki-910"
    note = FakeRendered(parsed=FakeParsed(anki_note_id="910", deck_full="Deck::A"), obsidian_url=new_url)
    digest = client.compute_content_hash(note)
    client.state["items"]["910"] = {
        "content_hash": digest,
        "deck_full": "Deck::A",
        "obsidian_url": None,
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
    }

    def _invoke(action, **params):
        if action == "createDeck":
            return True, None
        if action == "updateNoteFields":
            return False, "AnkiConnect error"
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke
    result = client.sync([note])

    assert result.failed == 1
    assert result.updated == 0
    assert client.state["items"]["910"]["obsidian_url"] is None


def test_sync_dry_run_records_would_update_url_on_url_drift(tmp_path: Path):
    """Dry-run: hash unchanged, URL drifted → would_update_url action recorded."""
    client = _new_client(tmp_path, apply_changes=False)
    new_url = "obsidian://open?vault=V&file=a%23%5Eanki-950"
    note = FakeRendered(parsed=FakeParsed(anki_note_id="950", deck_full="Deck::A"), obsidian_url=new_url)
    digest = client.compute_content_hash(note)
    client.state["items"]["950"] = {
        "content_hash": digest,
        "deck_full": "Deck::A",
        "obsidian_url": None,
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
    }

    result = client.sync([note])

    assert len(result.dry_run_actions) == 1
    action = result.dry_run_actions[0]
    assert action["action"] == "would_update_url"
    assert action["old_url"] is None
    assert action["new_url"] == new_url
    assert action["deck_move"] is False


def test_sync_url_drift_with_deck_change_does_both(tmp_path: Path):
    """Hash unchanged, URL drifted + deck changed → updateNoteFields + changeDeck, both updated in state."""
    client = _new_client(tmp_path, apply_changes=True)
    new_url = "obsidian://open?vault=V&file=a%23%5Eanki-960"
    note = FakeRendered(parsed=FakeParsed(anki_note_id="960", deck_full="Deck::New"), obsidian_url=new_url)
    digest = client.compute_content_hash(note)
    client.state["items"]["960"] = {
        "content_hash": digest,
        "deck_full": "Deck::Old",
        "obsidian_url": None,
        "updated_ts": "2026-01-01T00:00:00Z",
        "source_file": "a.md",
        "h4_heading_pure": "Q",
    }

    calls: list[str] = []

    def _invoke(action, **params):
        calls.append(action)
        if action in {"createDeck", "updateNoteFields"}:
            return True, None
        if action == "notesInfo":
            return True, [{"cards": [9601]}]
        if action == "changeDeck":
            return True, None
        raise AssertionError(f"unexpected action: {action}")

    client.invoke = _invoke
    result = client.sync([note])

    assert result.updated == 1
    assert result.failed == 0
    assert "updateNoteFields" in calls
    assert "changeDeck" in calls
    assert client.state["items"]["960"]["obsidian_url"] == new_url
    assert client.state["items"]["960"]["deck_full"] == "Deck::New"
