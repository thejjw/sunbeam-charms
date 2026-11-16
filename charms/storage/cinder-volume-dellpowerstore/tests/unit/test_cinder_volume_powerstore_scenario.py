#!/usr/bin/env python3

# Copyright 2026 Canonical Ltd.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""ops.testing (state-transition) tests for cinder-volume-dellpowerstore.

This charm is a subordinate charm.  The mandatory relation is
cinder-volume (requires, container scope).
"""

import dataclasses


class TestAllRelations:
    """Config-changed with all mandatory relations present."""

    def test_all_relations(self, ctx, complete_state):
        """With all mandatory relations, charm should proceed past relation checks."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)

        status = state_out.unit_status
        if status.name == "blocked":
            assert "integration missing" not in status.message, (
                f"Charm blocked on missing integration despite all "
                f"mandatory relations present: {status.message}"
            )


class TestSanIpSecretMigration:
    """Migration path for `san-ip` no longer being a secret."""

    def test_stale_secret_uri_blocks(self, ctx, complete_state):
        """A leftover secret URI in `san-ip` blocks the unit with guidance.

        Before the change `san-ip` was a `secret` option, so its stored value
        was a secret URI. After upgrade, an operator who has not reconfigured
        it still has that URI as the plain value. The charm must block and tell
        them to set a plain-text IP.

        The migration check runs while rendering the backend configuration,
        which only happens once the cinder-volume relation is ready, so the
        relation-changed event is used to drive the charm past the
        "Volume not ready" gate.
        """
        config = dict(complete_state.config)
        config["san-ip"] = "secret:cvh0abc1234567890def"
        state_in = dataclasses.replace(complete_state, config=config)

        relation = next(iter(state_in.relations))
        state_out = ctx.run(ctx.on.relation_changed(relation), state_in)

        status = state_out.unit_status
        assert status.name == "blocked"
        assert "`san-ip` is no longer a secret" in status.message
        assert "juju config <app> san-ip=<ip>" in status.message

    def test_plain_ip_does_not_block_on_migration(self, ctx, complete_state):
        """A plain-text `san-ip` must not trigger the migration block."""
        relation = next(iter(complete_state.relations))
        state_out = ctx.run(ctx.on.relation_changed(relation), complete_state)

        status = state_out.unit_status
        if status.name == "blocked":
            assert "`san-ip` is no longer a secret" not in status.message
