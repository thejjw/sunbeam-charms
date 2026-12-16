#!/usr/bin/env python3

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

"""Test charms for unit tests."""

import dataclasses
import re

import pytest
from ops import (
    testing,
)
from ops_sunbeam.test_utils_scenario import (
    logging_relation_complete,
)

from . import scenario_utils as utils
from . import (
    test_fixtures,
)


class TestOSBaseOperatorCharmScenarios:
    """Check unit status with and without mandatory relations."""

    @pytest.mark.parametrize("leader", (True, False))
    def test_no_relations(self, leader):
        """Check charm with no relations becomes active."""
        state = testing.State(leader=leader, config={}, containers=[])
        ctx = testing.Context(
            test_fixtures.MyCharm,
            meta=test_fixtures.MyCharm_Metadata,
        )
        out = ctx.run(ctx.on.install(), state)
        assert out.unit_status == testing.MaintenanceStatus(
            "(bootstrap) Service not bootstrapped"
        )
        out = ctx.run(ctx.on.config_changed(), state)
        assert out.unit_status == testing.ActiveStatus("")

    @pytest.mark.parametrize("leader", (True, False))
    @pytest.mark.parametrize(
        "relations",
        utils.missing_relation(test_fixtures.MyCharmMulti_Metadata),
    )
    def test_relation_missing(self, relations, leader):
        """Check charm with a missing relation is blocked."""
        ctx = testing.Context(
            test_fixtures.MyCharmMulti,
            meta=test_fixtures.MyCharmMulti_Metadata,
        )
        secret = utils.get_keystone_secret_definition(relations)
        state = testing.State(
            leader=leader,
            config={},
            containers=[],
            relations=list(relations),
            secrets=[secret] if secret else [],
        )
        out = ctx.run(ctx.on.config_changed(), state)
        assert out.unit_status.name == "blocked"
        assert re.match(r".*integration missing", out.unit_status.message)

    @pytest.mark.parametrize("leader", (True, False))
    @pytest.mark.parametrize(
        "relations",
        utils.incomplete_relation(test_fixtures.MyCharmMulti_Metadata),
    )
    def test_relation_incomplete(self, relations, leader):
        """Check charm with an incomplete relation is waiting."""
        ctx = testing.Context(
            test_fixtures.MyCharmMulti,
            meta=test_fixtures.MyCharmMulti_Metadata,
        )
        secret = utils.get_keystone_secret_definition(relations)
        state = testing.State(
            leader=leader,
            config={},
            containers=[],
            relations=list(relations),
            secrets=[secret] if secret else [],
        )
        out = ctx.run(ctx.on.config_changed(), state)
        assert out.unit_status.name == "waiting"
        assert re.match(
            r".*Not all relations are ready", out.unit_status.message
        )

    @pytest.mark.parametrize("leader", (True, False))
    @pytest.mark.parametrize(
        "relations",
        utils.complete_relation(test_fixtures.MyCharmMulti_Metadata),
    )
    def test_relations_complete(self, relations, leader):
        """Check charm with complete relations is active."""
        ctx = testing.Context(
            test_fixtures.MyCharmMulti,
            meta=test_fixtures.MyCharmMulti_Metadata,
        )
        secret = utils.get_keystone_secret_definition(relations)
        state = testing.State(
            leader=leader,
            config={},
            containers=[],
            relations=list(relations),
            secrets=[secret] if secret else [],
        )
        out = ctx.run(ctx.on.config_changed(), state)
        assert out.unit_status == testing.ActiveStatus("")


class TestOSBaseOperatorCharmK8SScenarios:
    """Check readiness for a charm with two workload containers."""

    @pytest.mark.parametrize("leader", (True, False))
    @pytest.mark.parametrize(
        "relations", utils.missing_relation(test_fixtures.MyCharmK8S_Metadata)
    )
    def test_relation_missing(self, tmp_path, relations, leader):
        """Check k8s charm with a missing relation is blocked."""
        ctx = testing.Context(
            test_fixtures.MyCharmK8S,
            meta=test_fixtures.MyCharmK8S_Metadata,
        )
        p1 = tmp_path / "c1"
        p2 = tmp_path / "c2"
        secret = utils.get_keystone_secret_definition(relations)
        state = testing.State(
            leader=leader,
            config={},
            containers=[
                testing.Container(
                    name="container1",
                    can_connect=True,
                    mounts={
                        "local": testing.Mount(location="/etc", source=p1)
                    },
                ),
                testing.Container(
                    name="container2",
                    can_connect=True,
                    mounts={
                        "local": testing.Mount(location="/etc", source=p2)
                    },
                ),
            ],
            relations=list(relations),
            secrets=[secret] if secret else [],
        )
        out = ctx.run(ctx.on.config_changed(), state)
        assert re.match(r".*integration missing", out.unit_status.message)
        assert out.unit_status.name == "blocked"

    @pytest.mark.parametrize("leader", (True, False))
    @pytest.mark.parametrize(
        "relations",
        utils.incomplete_relation(test_fixtures.MyCharmK8S_Metadata),
    )
    def test_relation_incomplete(self, tmp_path, relations, leader):
        """Check k8s charm with an incomplete relation is waiting."""
        ctx = testing.Context(
            test_fixtures.MyCharmK8S,
            meta=test_fixtures.MyCharmK8S_Metadata,
        )
        p1 = tmp_path / "c1"
        p2 = tmp_path / "c2"
        secret = utils.get_keystone_secret_definition(relations)
        state = testing.State(
            leader=leader,
            config={},
            containers=[
                testing.Container(
                    name="container1",
                    can_connect=True,
                    mounts={
                        "local": testing.Mount(location="/etc", source=p1)
                    },
                ),
                testing.Container(
                    name="container2",
                    can_connect=True,
                    mounts={
                        "local": testing.Mount(location="/etc", source=p2)
                    },
                ),
            ],
            relations=list(relations),
            secrets=[secret] if secret else [],
        )
        out = ctx.run(ctx.on.config_changed(), state)
        assert out.unit_status.name == "waiting"
        assert re.match(
            r".*Not all relations are ready", out.unit_status.message
        )

    @pytest.mark.parametrize("leader", (True, False))
    @pytest.mark.parametrize(
        "relations", utils.complete_relation(test_fixtures.MyCharmK8S_Metadata)
    )
    def test_relation_container_not_ready(self, tmp_path, relations, leader):
        """Check k8s charm with container is cannot connect to it waiting ."""
        ctx = testing.Context(
            test_fixtures.MyCharmK8S,
            meta=test_fixtures.MyCharmK8S_Metadata,
        )
        p1 = tmp_path / "c1"
        p2 = tmp_path / "c2"
        secret = utils.get_keystone_secret_definition(relations)
        state = testing.State(
            leader=leader,
            config={},
            containers=[
                testing.Container(
                    name="container1",
                    can_connect=False,
                    mounts={
                        "local": testing.Mount(location="/etc", source=p1)
                    },
                ),
                testing.Container(
                    name="container2",
                    can_connect=True,
                    mounts={
                        "local": testing.Mount(location="/etc", source=p2)
                    },
                ),
            ],
            relations=list(relations),
            secrets=[secret] if secret else [],
        )
        out = ctx.run(ctx.on.config_changed(), state)
        assert out.unit_status.name == "waiting"
        assert re.match(
            r".*Payload container not ready", out.unit_status.message
        )

    @pytest.mark.parametrize("leader", (True, False))
    @pytest.mark.parametrize(
        "relations", utils.complete_relation(test_fixtures.MyCharmK8S_Metadata)
    )
    def test_relation_all_complete(self, tmp_path, relations, leader):
        """Check k8s charm with complete rels & ready containers is active."""
        ctx = testing.Context(
            test_fixtures.MyCharmK8S,
            meta=test_fixtures.MyCharmK8S_Metadata,
        )
        p1 = tmp_path / "c1"
        p2 = tmp_path / "c2"
        secret = utils.get_keystone_secret_definition(relations)
        state = testing.State(
            leader=leader,
            config={},
            containers=[
                testing.Container(
                    name="container1",
                    can_connect=True,
                    mounts={
                        "local": testing.Mount(location="/etc", source=p1)
                    },
                ),
                testing.Container(
                    name="container2",
                    can_connect=True,
                    mounts={
                        "local": testing.Mount(location="/etc", source=p2)
                    },
                ),
            ],
            relations=list(relations),
            secrets=[secret] if secret else [],
        )
        out = ctx.run(ctx.on.config_changed(), state)
        assert out.unit_status == testing.ActiveStatus("")


class TestOSBaseOperatorCharmK8SAPIScenarios:
    """Check readiness for a single-container API charm."""

    def test_last_logging_relation_removed(self):
        """Stop forwarding logs when the last Loki provider goes away."""
        meta = test_fixtures.MyCharmK8SAPI_Metadata
        (relations,) = utils.complete_relation(meta)
        url = "http://loki.example:3100/loki/api/v1/push"
        logging = logging_relation_complete(url=url)
        ctx = testing.Context(
            test_fixtures.MyCharmK8SAPI,
            meta={
                **meta,
                "requires": {
                    **meta["requires"],
                    "logging": {
                        "interface": "loki_push_api",
                        "optional": True,
                    },
                },
            },
        )
        state = testing.State(
            leader=True,
            containers=[
                testing.Container(name="my-service", can_connect=True)
            ],
            relations=[*relations, logging],
            secrets=utils.get_secrets_for_relations(relations),
        )
        state = ctx.run(ctx.on.relation_changed(logging), state)
        plan = state.get_container("my-service").plan.to_dict()
        target = plan["log-targets"]["loki/0"]
        assert target["location"] == url
        assert target["services"] == ["all"]

        state = ctx.run(
            ctx.on.relation_departed(
                state.get_relation(logging), remote_unit=0, departing_unit=0
            ),
            state,
        )
        empty = dataclasses.replace(
            state.get_relation(logging), remote_units_data={}
        )
        state = dataclasses.replace(
            state,
            relations=[
                empty if r.id == logging.id else r for r in state.relations
            ],
        )
        out = ctx.run(ctx.on.relation_broken(empty), state)
        plan = out.get_container("my-service").plan.to_dict()
        targets = plan.get("log-targets", {})
        assert "loki/0" not in targets or targets["loki/0"]["services"] == [
            "-all"
        ]

    @pytest.mark.parametrize("leader", (True, False))
    @pytest.mark.parametrize(
        "relations",
        utils.missing_relation(test_fixtures.MyCharmK8SAPI_Metadata),
    )
    def test_relation_missing(self, tmp_path, relations, leader):
        """Check k8s API charm with a missing relation is blocked."""
        ctx = testing.Context(
            test_fixtures.MyCharmK8SAPI,
            meta=test_fixtures.MyCharmK8SAPI_Metadata,
        )
        p1 = tmp_path / "c1"
        secret = utils.get_keystone_secret_definition(relations)
        state = testing.State(
            leader=leader,
            config={},
            containers=[
                testing.Container(
                    name="my-service",
                    can_connect=True,
                    mounts={
                        "local": testing.Mount(location="/etc", source=p1)
                    },
                )
            ],
            relations=list(relations),
            secrets=[secret] if secret else [],
        )
        out = ctx.run(ctx.on.config_changed(), state)
        assert re.match(r".*integration missing", out.unit_status.message)
        assert out.unit_status.name == "blocked"

    @pytest.mark.parametrize("leader", (True, False))
    @pytest.mark.parametrize(
        "relations",
        utils.incomplete_relation(test_fixtures.MyCharmK8SAPI_Metadata),
    )
    def test_relation_incomplete(self, tmp_path, relations, leader):
        """Check k8s API charm with an incomplete relation is waiting."""
        ctx = testing.Context(
            test_fixtures.MyCharmK8SAPI,
            meta=test_fixtures.MyCharmK8SAPI_Metadata,
        )
        p1 = tmp_path / "c1"
        secret = utils.get_keystone_secret_definition(relations)
        state = testing.State(
            leader=leader,
            config={},
            containers=[
                testing.Container(
                    name="my-service",
                    can_connect=True,
                    mounts={
                        "local": testing.Mount(location="/etc", source=p1)
                    },
                )
            ],
            relations=list(relations),
            secrets=[secret] if secret else [],
        )
        out = ctx.run(ctx.on.config_changed(), state)
        assert out.unit_status.name == "waiting"
        assert re.match(
            r".*Not all relations are ready", out.unit_status.message
        )

    @pytest.mark.parametrize("leader", (True, False))
    @pytest.mark.parametrize(
        "relations",
        utils.complete_relation(test_fixtures.MyCharmK8SAPI_Metadata),
    )
    def test_relation_container_not_ready(self, tmp_path, relations, leader):
        """Check k8s API charm with stopped container is waiting."""
        ctx = testing.Context(
            test_fixtures.MyCharmK8SAPI,
            meta=test_fixtures.MyCharmK8SAPI_Metadata,
        )
        p1 = tmp_path / "c1"
        secret = utils.get_keystone_secret_definition(relations)
        state = testing.State(
            leader=leader,
            config={},
            containers=[
                testing.Container(
                    name="my-service",
                    can_connect=False,
                    mounts={
                        "local": testing.Mount(location="/etc", source=p1)
                    },
                )
            ],
            relations=list(relations),
            secrets=[secret] if secret else [],
        )
        out = ctx.run(ctx.on.config_changed(), state)
        assert out.unit_status.name == "waiting"
        assert re.match(
            r".*Payload container not ready", out.unit_status.message
        )

    @pytest.mark.parametrize("leader", (True, False))
    @pytest.mark.parametrize(
        "relations",
        utils.complete_relation(test_fixtures.MyCharmK8SAPI_Metadata),
    )
    def test_relation_all_complete(self, tmp_path, relations, leader):
        """Check k8s API charm all rels and containers are ready."""
        ctx = testing.Context(
            test_fixtures.MyCharmK8SAPI,
            meta=test_fixtures.MyCharmK8SAPI_Metadata,
        )
        p1 = tmp_path / "c1"
        secret = utils.get_keystone_secret_definition(relations)
        state = testing.State(
            leader=leader,
            config={},
            containers=[
                testing.Container(
                    name="my-service",
                    can_connect=True,
                    mounts={
                        "local": testing.Mount(location="/etc", source=p1)
                    },
                )
            ],
            relations=list(relations),
            secrets=[secret] if secret else [],
        )
        out = ctx.run(ctx.on.config_changed(), state)
        assert out.unit_status == testing.ActiveStatus("")
