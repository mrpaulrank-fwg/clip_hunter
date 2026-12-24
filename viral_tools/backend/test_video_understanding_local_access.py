import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))

from video_understanding.local_access import (
    is_direct_loopback_request,
    trusted_video_authorization,
)


def _request(peer, *, headers=None, authorization=None):
    return SimpleNamespace(
        client=SimpleNamespace(host=peer),
        headers=headers or {},
        state=SimpleNamespace(video_understanding_authorization=authorization),
    )


class LocalVideoAccessTests(unittest.TestCase):
    def test_direct_loopback_gets_local_owner_authorization(self):
        request = _request("127.0.0.1")

        self.assertTrue(is_direct_loopback_request(request))
        self.assertEqual(
            trusted_video_authorization(request).principal_id,
            "local-owner",
        )

    def test_non_loopback_or_forwarded_requests_are_not_local_owner(self):
        remote = _request("203.0.113.7")
        forwarded = _request(
            "127.0.0.1",
            headers={"x-forwarded-for": "203.0.113.7"},
        )

        self.assertFalse(is_direct_loopback_request(remote))
        self.assertIsNone(trusted_video_authorization(remote))
        self.assertFalse(is_direct_loopback_request(forwarded))
        self.assertIsNone(trusted_video_authorization(forwarded))

    def test_server_middleware_identity_is_preserved(self):
        trusted = object()
        request = _request("203.0.113.7", authorization=trusted)

        self.assertIs(trusted_video_authorization(request), trusted)


if __name__ == "__main__":
    unittest.main()
