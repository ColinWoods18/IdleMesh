"""The coordinator reads its llama.cpp backend digest from the build, as the agent does (S10.6, D-53)."""
import os

import pytest

from idlemesh_coord.runtime.llamacpp import digest_from_version, read_digest


def test_the_digest_is_the_first_seven_of_the_commit():
    text = "version: 1.2.0-dev (build 1651, commit 5f7397193)\nbuilt with GNU 13.3.0 for Linux x86_64\n"
    assert digest_from_version(text) == "llama.cpp-5f73971"


def test_v0_9_0_keeps_its_old_name():
    assert digest_from_version("version: 0.9.0-dev (build 1, commit cd959ba)") == "llama.cpp-v0.9.0"


def test_no_commit_gives_none():
    assert digest_from_version("llama-server: unknown option --version") is None
    assert digest_from_version("commit abc") is None


def test_a_missing_build_gives_none(tmp_path):
    assert read_digest(tmp_path) is None


@pytest.mark.skipif(os.name == "nt", reason="a shell script stands in for llama-server")
def test_the_build_is_asked(tmp_path):
    exe = tmp_path / "llama-server"
    exe.write_text("#!/bin/sh\necho 'version: 1.2.0-dev (build 1651, commit 5f7397193)' >&2\n")
    exe.chmod(0o755)
    assert read_digest(tmp_path) == "llama.cpp-5f73971"
