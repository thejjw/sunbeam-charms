# Copyright 2023 Canonical Ltd.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for Openstack hypervisor utils."""

import base64
import gzip
import json
import random
import unittest
from unittest import (
    mock,
)

import utils


class TestOpenstackHypervisorUtils(unittest.TestCase):
    """Tests for Openstack hypervisor utils."""

    @mock.patch("subprocess.run")
    def test_get_systemd_unit_status_not_found(self, mock_run):
        """Test retrieving inexistent systemd unit status."""
        mock_run.return_value.stdout = "[]"

        self.assertIsNone(utils.get_systemd_unit_status("test.service"))

    @mock.patch("subprocess.run")
    def test_get_systemd_unit_status(self, mock_run):
        """Test retrieving systemd unit status."""
        mock_run.return_value.stdout = (
            '[{"unit":"ovs-vswitchd.service","load":"masked",'
            '"active":"inactive","sub":"dead",'
            '"description":"ovs-vswitchd.service"}]'
        )

        exp_out = {
            "name": "ovs-vswitchd.service",
            "load_state": "masked",
            "active_state": "inactive",
            "substate": "dead",
            "description": "ovs-vswitchd.service",
        }
        out = utils.get_systemd_unit_status("ovs-vswitchd.service")

        self.assertEqual(exp_out, out)
        mock_run.assert_called_once_with(
            [
                "systemctl",
                "list-units",
                "--all",
                "-o",
                "json",
                "--no-pager",
                "ovs-vswitchd.service",
            ],
            capture_output=True,
            text=True,
            check=True,
        )


class TestCompressLargeJson(unittest.TestCase):
    """Tests for compress_large_json, used by action set_results."""

    def test_small_json_returned_plain_under_key(self):
        """Payloads within the argv limit are compacted and set under the key."""
        payload = json.dumps(
            {"nics": ["eth0", "eth1"], "candidate": "eth2"}, indent=4
        )
        self.assertGreater(
            len(payload),
            len(json.dumps({"nics": ["eth0", "eth1"], "candidate": "eth2"})),
        )
        out = utils.compress_large_json(payload)
        expected = json.dumps(
            {"nics": ["eth0", "eth1"], "candidate": "eth2"},
            separators=(",", ":"),
        )
        self.assertEqual({"result": expected}, out)

    def test_compacted_payload_right_at_limit_returned_plain(self):
        """A payload compacting to exactly the limit is not compressed."""
        filler_len = utils.PLAIN_ARGV_LIMIT - len(
            json.dumps({"k": ""}, separators=(",", ":"))
        )
        payload = json.dumps({"k": "v" * filler_len})
        compact = json.dumps(json.loads(payload), separators=(",", ":"))
        self.assertEqual(len(compact), utils.PLAIN_ARGV_LIMIT)
        out = utils.compress_large_json(payload)
        self.assertEqual({"result": compact}, out)

    def test_compressed_payload_round_trips(self):
        """Over-limit payloads are gzip+base64 encoded and recoverable."""
        value = "x" * (utils.PLAIN_ARGV_LIMIT + 1)
        payload = json.dumps({"k": value})
        # Compact JSON exceeds the plain argv limit, so the compressed
        # branch must be taken.
        compact = json.dumps(json.loads(payload), separators=(",", ":"))
        self.assertGreater(len(compact), utils.PLAIN_ARGV_LIMIT)
        out = utils.compress_large_json(payload)
        self.assertEqual(set(out), {"result", "result-gz"})
        self.assertIn(
            f"output too large for plain result ({len(compact)} bytes)",
            out["result"],
        )
        self.assertIn("result-gz", out["result"])
        recovered = json.loads(
            gzip.decompress(base64.b64decode(out["result-gz"]))
        )
        self.assertEqual(recovered, json.loads(payload))

    def test_compressed_payload_uses_custom_key(self):
        """The compressed value is stored under '<key>-gz' and the note under '<key>'."""
        value = "x" * (utils.PLAIN_ARGV_LIMIT + 1)
        payload = json.dumps({"gpus": [value]})
        out = utils.compress_large_json(payload, key="gpus-result")
        self.assertEqual(set(out), {"gpus-result", "gpus-result-gz"})
        self.assertIn("gpus-result-gz", out["gpus-result"])
        recovered = json.loads(
            gzip.decompress(base64.b64decode(out["gpus-result-gz"]))
        )
        self.assertEqual(recovered, json.loads(payload))

    def test_invalid_json_raises_value_error(self):
        """Non-JSON input raises ValueError."""
        with self.assertRaises(ValueError):
            utils.compress_large_json("not a valid json")

    def test_incompressible_payload_above_limit_raises(self):
        """Payloads that exceed the limit even compressed raise."""
        # Incompressible (pseudo-random) data that still exceeds the limit
        # after gzip+base64: ~70 KiB of entropy compresses to ~70 KiB,
        # which base64-encodes to ~93 KiB, over the 90 KiB argv limit.
        random_data = random.Random(42).randbytes(70_000)
        payload = json.dumps(
            {"data": base64.b64encode(random_data).decode("ascii")}
        )
        compact = json.dumps(json.loads(payload), separators=(",", ":"))
        self.assertGreater(len(compact), utils.PLAIN_ARGV_LIMIT)
        self.assertGreater(
            len(base64.b64encode(gzip.compress(compact.encode(), 9))),
            utils.PLAIN_ARGV_LIMIT,
        )

        with self.assertRaises(utils.ActionResultTooLargeError) as exc:
            utils.compress_large_json(payload)
        self.assertIn("result too large even compressed", str(exc.exception))
        self.assertIn(str(utils.PLAIN_ARGV_LIMIT), str(exc.exception))
