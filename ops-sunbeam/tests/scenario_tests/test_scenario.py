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

import re

import pytest
from ops import (
    testing,
)
from ops_sunbeam.test_utils_scenario import (
    cleanup_database_requires_events,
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

    def test_mandatory_database_removal(self):
        """Reconcile the missing database during the broken hook."""
        stopped = []

        class DatabaseCharm(test_fixtures.MyCharm):
            mandatory_relations = {"database"}

            def stop_services(self, relation=None):
                stopped.append(relation)

        meta = {
            **test_fixtures.MyCharm_Metadata,
            "requires": {
                "database": {"interface": "mysql_client", "limit": 1}
            },
        }
        ctx = testing.Context(DatabaseCharm, meta=meta)
        database = testing.Relation(**utils.default_relations["database"])
        state = testing.State(
            leader=True,
            relations=[database],
            secrets=utils.get_secrets_for_relations([database]),
        )
        try:
            state = ctx.run(ctx.on.config_changed(), state)
            assert state.unit_status.name == "active"
            assert not stopped
            cleanup_database_requires_events()
            database = state.get_relation(database)
            out = ctx.run(ctx.on.relation_broken(database), state)
        finally:
            cleanup_database_requires_events()
        assert out.unit_status.name == "blocked"
        assert stopped == [{"database"}]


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
