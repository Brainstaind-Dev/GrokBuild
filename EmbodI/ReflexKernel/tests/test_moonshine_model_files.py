"""Moonshine Base readiness and model files for moonshine-voice 0.1.6."""
import importlib.metadata
import sys
import types

import pytest

from reflexkernel.perception import stream_b_speech as sb

ORT_FILES = ("encoder_model.ort", "decoder_model_merged.ort", "tokenizer.bin")
OLD_ONNX_FILES = ("encoder_model.onnx", "decoder_model_merged.onnx", "tokenizer.bin")


@pytest.fixture
def fake_moonshine(monkeypatch):
    calls = []

    class Transcriber:
        def __init__(self, model_path, model_arch):
            calls.append((model_path, model_arch))

        def close(self):
            pass

    module = types.ModuleType("moonshine_voice")
    module.Transcriber = Transcriber
    module.ModelArch = types.SimpleNamespace(BASE=1)
    monkeypatch.setitem(sys.modules, "moonshine_voice", module)
    return calls


def write_files(directory, files):
    for name in files:
        (directory / name).write_bytes(b"model")


def test_old_onnx_files_are_not_ready(tmp_path, fake_moonshine):
    write_files(tmp_path, OLD_ONNX_FILES)
    assert not sb.moonshine_model_ready(tmp_path)
    dec = sb.MoonshineBaseDecoder(model_dir=tmp_path)
    with pytest.raises(sb.DecoderUnavailableError, match="encoder_model.ort"):
        dec._ensure_loaded()
    assert fake_moonshine == []


def test_all_ort_files_are_ready(tmp_path, fake_moonshine):
    write_files(tmp_path, ORT_FILES)
    assert sb.moonshine_model_ready(tmp_path)
    dec = sb.MoonshineBaseDecoder(model_dir=tmp_path)
    try:
        dec._ensure_loaded()
    finally:
        dec.close()
    assert fake_moonshine == [(str(tmp_path), 1)]


@pytest.mark.parametrize("missing", ORT_FILES)
@pytest.mark.parametrize("replacement", ["absent", "directory"])
def test_every_ort_file_must_exist(tmp_path, fake_moonshine, missing, replacement):
    write_files(tmp_path, [name for name in ORT_FILES if name != missing])
    if replacement == "directory":
        (tmp_path / missing).mkdir()
    assert not sb.moonshine_model_ready(tmp_path)
    dec = sb.MoonshineBaseDecoder(model_dir=tmp_path)
    with pytest.raises(sb.DecoderUnavailableError) as exc:
        dec._ensure_loaded()
    assert missing in str(exc.value)
    assert fake_moonshine == []


def test_required_files_match_installed_moonshine_manifest():
    try:
        version = importlib.metadata.version("moonshine-voice")
    except importlib.metadata.PackageNotFoundError:
        pytest.skip("optional moonshine-voice is not installed")
    mv = pytest.importorskip("moonshine_voice")
    from moonshine_voice.download import find_model_info, get_components_for_model_info

    info = find_model_info("en", mv.ModelArch.BASE)
    expected = get_components_for_model_info(info)
    assert set(sb.MOONSHINE_BASE_REQUIRED_FILES) == set(expected), version


def test_missing_or_empty_model_directory_is_not_ready(tmp_path, fake_moonshine):
    assert not sb.moonshine_model_ready(None)
    assert not sb.moonshine_model_ready(tmp_path / "absent")
    assert not sb.moonshine_model_ready(tmp_path)
