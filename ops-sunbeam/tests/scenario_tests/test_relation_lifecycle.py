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

"""Check the Juju relation lifecycle exercised by the shared tests."""

from contextlib import (
    closing,
)
from pathlib import (
    Path,
)
from unittest.mock import (
    Mock,
)

import jinja2
import ops
import pytest
from ops import (
    testing,
)
from ops_sunbeam.test_properties import (
    ScenarioUnit,
    _cache_templates,
    _primary_workload,
)


def test_template_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Cached bytecode must respect new render inputs and template edits."""
    _cache_templates(monkeypatch, tmp_path)
    source = tmp_path / "service.conf"

    def render(value: str) -> str:
        env = jinja2.Environment(loader=jinja2.FileSystemLoader(tmp_path))
        return env.get_template(source.name).render(value=value)

    source.write_text("endpoint={{ value }}")
    assert render("first") == "endpoint=first"
    assert render("second") == "endpoint=second"
    source.write_text("backend={{ value }}")
    assert render("second") == "backend=second"


def test_ambiguous_workload() -> None:
    """Never select a primary service by handler order."""
    charm = Mock(
        wsgi_container_name=None,
        service_name="api",
        pebble_handlers=[
            Mock(container_name="api", service_name=service)
            for service in ("worker", "server")
        ],
    )
    with pytest.raises(AssertionError, match="worker.*server"):
        _primary_workload(charm)


def test_replacement_hook_order() -> None:
    """Each joined unit gets changed before departure on its own relation."""
    meta = {
        "name": "consumer",
        "requires": {"backend": {"interface": "backend"}},
    }
    provider = testing.Relation(
        "backend", remote_units_data={2: {"ready": "yes"}}
    )
    state = testing.State(relations=[provider])
    with closing(testing.Context(ops.CharmBase, meta=meta)) as ctx:
        unit = ScenarioUnit(ctx, state, "backend")
        unit.connect(delayed=True)
        (first,) = unit.state.get_relations("backend")
        unit.disconnect()
        assert not unit.state.get_relations("backend")
        unit.connect()
        (second,) = unit.state.get_relations("backend")
        assert first.id != second.id
        assert [
            (
                event.handle.kind,
                event.relation.id,
                event.unit.name if event.unit else None,
            )
            for event in ctx.emitted_events
            if isinstance(event, ops.RelationEvent)
        ] == [
            ("backend_relation_created", first.id, None),
            ("backend_relation_joined", first.id, "remote/2"),
            ("backend_relation_changed", first.id, "remote/2"),
            ("backend_relation_changed", first.id, "remote/2"),
            ("backend_relation_departed", first.id, "remote/2"),
            ("backend_relation_broken", first.id, None),
            ("backend_relation_created", second.id, None),
            ("backend_relation_joined", second.id, "remote/2"),
            ("backend_relation_changed", second.id, "remote/2"),
        ]


def test_second_consumer_hook_order() -> None:
    """Depart each unit of the new consumer without losing the first one."""
    meta = {
        "name": "provider",
        "provides": {"backend": {"interface": "backend"}},
    }
    first = testing.Relation("backend", remote_app_name="first")
    second = testing.Relation(
        "backend", remote_app_name="second", remote_units_data={1: {}, 3: {}}
    )
    state = testing.State(relations=[first])
    with closing(testing.Context(ops.CharmBase, meta=meta)) as ctx:
        unit = ScenarioUnit(ctx, state, "backend", template=second)
        unit.connect()
        unit.disconnect()
        assert unit.state.get_relations("backend") == (first,)
        assert [
            (event.handle.kind, event.unit.name if event.unit else None)
            for event in ctx.emitted_events
            if isinstance(event, ops.RelationEvent)
        ] == [
            ("backend_relation_created", None),
            ("backend_relation_joined", "second/1"),
            ("backend_relation_changed", "second/1"),
            ("backend_relation_joined", "second/3"),
            ("backend_relation_changed", "second/3"),
            ("backend_relation_departed", "second/3"),
            ("backend_relation_departed", "second/1"),
            ("backend_relation_broken", None),
        ]
