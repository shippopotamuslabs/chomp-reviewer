#!/usr/bin/env python3
"""Contract tests for .forge/verify.py fetch_file_at_ref (GitLab).

Bug context: verification evidence is the NET MR diff vs target, so a
fix that removes lines the same MR added shows no removal hunk (Stratum
MR169 M1: microIncrements was removed from the domain proposal in the
fix commit, but the MR had added it two commits earlier). The batched
verifier now grounds cited-code presence via fetch_diff mode=content,
which main wires to this fetcher (GitLab) or the GitHub equivalent;
content-mode behavior is covered in tests/test_verify_batched.py. The
old per-criterion final-state helpers were removed with the dead
per-criterion pipeline.

Run:  python3 -m unittest discover -s tests -v
"""
import importlib.util
import os
import unittest
import urllib.error
from unittest import mock


def _load_verify():
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "..", ".forge", "verify.py")
    spec = importlib.util.spec_from_file_location("verify", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


verify = _load_verify()

PROPOSAL = "core/domain/src/main/kotlin/com/stratum/domain/lift/EquipmentIncrementProposal.kt"


def _resp(text):
    m = mock.MagicMock()
    m.read.return_value = text.encode()
    m.__enter__.return_value = m
    return m


def _http_404():
    return urllib.error.HTTPError("http://x", 404, "Not Found", {}, None)


def _http_500():
    return urllib.error.HTTPError("http://x", 500, "Server Error", {}, None)


class FetchFileAtRefTest(unittest.TestCase):
    def test_present_returns_content(self):
        with mock.patch.object(
            verify.urllib.request, "urlopen", return_value=_resp("data class X")
        ):
            self.assertEqual(
                verify.fetch_file_at_ref("https://example.com/api", 1, PROPOSAL, "abc", "tok"),
                ("present", "data class X"),
            )

    def test_404_returns_absent(self):
        with mock.patch.object(
            verify.urllib.request, "urlopen", side_effect=_http_404()
        ):
            self.assertEqual(
                verify.fetch_file_at_ref("https://example.com/api", 1, PROPOSAL, "abc", "tok"),
                ("absent", ""),
            )

    def test_server_error_returns_unknown_not_absent(self):
        with mock.patch.object(
            verify.urllib.request, "urlopen", side_effect=_http_500()
        ):
            self.assertEqual(
                verify.fetch_file_at_ref("https://example.com/api", 1, PROPOSAL, "abc", "tok"),
                ("unknown", ""),
            )


if __name__ == "__main__":
    unittest.main()
