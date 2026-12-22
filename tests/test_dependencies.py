"""install.py installs faster-whisper with --no-deps, so its version limits must be copied
into requirements.txt by hand. This catches them drifting apart (e.g. tokenizers 1.x)."""

from importlib.metadata import PackageNotFoundError, requires, version

import pytest

packaging = pytest.importorskip("packaging.requirements")
from packaging.requirements import Requirement  # noqa: E402

SKIPPED = {"onnxruntime"}  # only needed for faster-whisper's VAD filter, which is off


def test_installed_versions_satisfy_faster_whisper():
    problems = []
    for spec in requires("faster-whisper") or []:
        req = Requirement(spec)
        if req.marker and not req.marker.evaluate({"extra": ""}):
            continue  # optional extras
        if req.name in SKIPPED:
            continue
        try:
            installed = version(req.name)
        except PackageNotFoundError:
            problems.append(f"{req.name} is not installed")
            continue
        if not req.specifier.contains(installed, prereleases=True):
            problems.append(f"{req.name} {installed} is outside {req.specifier}")
    assert not problems, "; ".join(problems)


def test_faster_whisper_tokenizer_works():
    """The exact call that failed with tokenizers 1.0."""
    import tokenizers
    tok = tokenizers.Tokenizer(tokenizers.models.WordLevel({"a": 0, "[UNK]": 1}, unk_token="[UNK]"))
    assert tok.token_to_id("a") == 0
