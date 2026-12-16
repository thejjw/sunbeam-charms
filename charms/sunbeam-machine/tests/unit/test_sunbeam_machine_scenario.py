#!/usr/bin/env python3

# Copyright 2025 Canonical Ltd.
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

"""ops.testing (state-transition) tests for sunbeam-machine.

sunbeam-machine is a simple machine charm with no mandatory relations
(only provides sunbeam-machine and optionally requires tracing).
It configures sysctl, installs packages, and manages /etc/environment
proxy settings.
"""

import io
from dataclasses import (
    replace,
)
from unittest.mock import (
    MagicMock,
    mock_open,
)

import charm
import pytest
from charmlibs.snap import Error as SnapError
from charmlibs.snap import (
    OptionNotFoundError,
)
from ops import (
    testing,
)
from ops_sunbeam.test_properties import (
    ReconciliationStability,
)
from ops_sunbeam.test_utils_scenario import (
    assert_unit_status,
)

# ---------------------------------------------------------------------------
# Tests: install event
# ---------------------------------------------------------------------------


class TestInstallEvent:
    """Install event should run without errors."""

    def test_install_event_runs(self, ctx):
        """Install event should not crash with mocked externals."""
        state_in = testing.State(leader=True)
        state_out = ctx.run(ctx.on.install(), state_in)
        assert state_out.unit_status.name in (
            "active",
            "blocked",
            "waiting",
            "maintenance",
        )


# ---------------------------------------------------------------------------
# Tests: config-changed reaches active
# ---------------------------------------------------------------------------


class TestConfigChanged:
    """Config-changed should reach active status (no mandatory relations)."""

    def test_config_changed_leader_active(self, ctx):
        """Leader with no relations should reach active."""
        state_in = testing.State(leader=True)
        state_out = ctx.run(ctx.on.config_changed(), state_in)
        assert_unit_status(state_out, "active")

    def test_config_changed_non_leader_active(self, ctx):
        """Non-leader should also reach active."""
        state_in = testing.State(leader=False)
        state_out = ctx.run(ctx.on.config_changed(), state_in)
        assert_unit_status(state_out, "active")


# ---------------------------------------------------------------------------
# Tests: start event
# ---------------------------------------------------------------------------


class TestStartEvent:
    """Start event should run cleanly."""

    def test_start_event(self, ctx):
        """Start event should not error."""
        state_in = testing.State(leader=True)
        state_out = ctx.run(ctx.on.start(), state_in)
        assert state_out.unit_status.name in (
            "active",
            "blocked",
            "waiting",
            "maintenance",
        )


# ---------------------------------------------------------------------------
# Tests: config options
# ---------------------------------------------------------------------------


class TestConfigOptions:
    """Config changes should be handled without errors."""

    def test_config_changed_with_debug(self, ctx):
        """Changing debug config should not crash."""
        state_in = testing.State(
            leader=True,
            config={"debug": True},
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)
        assert state_out.unit_status.name in (
            "active",
            "blocked",
            "waiting",
            "maintenance",
        )


# ---------------------------------------------------------------------------
# Tests: initial bootstrap (ported from test_charm.py)
# ---------------------------------------------------------------------------


class TestInitial:
    """Install event reads /etc/environment but does not write when no proxy is set."""

    def test_initial_no_write(self, ctx, monkeypatch):
        """config-changed with no proxy config should not write /etc/environment."""
        mock_file = mock_open(read_data="PATH=FAKEPATH")
        monkeypatch.setattr("builtins.open", mock_file)

        state_in = testing.State(leader=True)
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        mock_file().write.assert_not_called()
        assert_unit_status(state_out, "active")


# ---------------------------------------------------------------------------
# Tests: snapd parallel instances (LP#2147411)
# ---------------------------------------------------------------------------


class TestSnapdParallelInstances:
    """snapd experimental parallel instances should be enabled early."""

    def _mock_snap(self, monkeypatch, current) -> MagicMock:
        mock_snap = MagicMock()
        mock_snap.Error = SnapError
        mock_snap.OptionNotFoundError = OptionNotFoundError
        mock_snap.get_one.return_value = current
        monkeypatch.setattr(charm, "snap", mock_snap)
        return mock_snap

    def test_parallel_instances_enabled_when_not_set(self, ctx, monkeypatch):
        """Snap set system should be called when feature is not enabled."""
        mock_snap = self._mock_snap(monkeypatch, False)
        mock_snap.get_one.side_effect = OptionNotFoundError(
            "not set", kind="option-not-found", value=None
        )

        state_in = testing.State(leader=True)
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        mock_snap.set.assert_called_once_with(
            "system", {"experimental.parallel-instances": True}
        )
        assert_unit_status(state_out, "active")

    def test_parallel_instances_already_enabled_typed(self, ctx, monkeypatch):
        """Snap set system should not be called when already enabled."""
        mock_snap = self._mock_snap(monkeypatch, True)

        state_in = testing.State(leader=True)
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        mock_snap.set.assert_not_called()
        assert_unit_status(state_out, "active")

    def test_parallel_instances_already_enabled_string(self, ctx, monkeypatch):
        """Snap set system should not be called when enabled via CLI."""
        mock_snap = self._mock_snap(monkeypatch, "true")

        state_in = testing.State(leader=True)
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        mock_snap.set.assert_not_called()
        assert_unit_status(state_out, "active")

    def test_parallel_instances_set_failure_blocks(self, ctx, monkeypatch):
        """Charm should be blocked if snap set system fails."""
        mock_snap = self._mock_snap(monkeypatch, False)
        mock_snap.get_one.side_effect = OptionNotFoundError(
            "not set", kind="option-not-found", value=None
        )
        mock_snap.set.side_effect = SnapError("snapd failed")

        state_in = testing.State(leader=True)
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert state_out.unit_status.name == "blocked"


# ---------------------------------------------------------------------------
# Tests: proxy settings (ported from test_charm.py)
# ---------------------------------------------------------------------------


class TestProxySettings:
    """Proxy config changes should update /etc/environment correctly."""

    @pytest.mark.parametrize(
        "env_content,config,expected_content",
        [
            pytest.param(
                {"PATH": "FAKEPATH"},
                {
                    "http_proxy": "http://proxyserver:3128",
                    "https_proxy": "http://proxyserver:3128",
                },
                {
                    "PATH": "FAKEPATH",
                    "HTTP_PROXY": "http://proxyserver:3128",
                    "HTTPS_PROXY": "http://proxyserver:3128",
                },
                id="set-http-https-proxy",
            ),
            pytest.param(
                {
                    "PATH": "FAKEPATH",
                    "HTTP_PROXY": "http://proxyserver:3128",
                    "HTTPS_PROXY": "http://proxyserver:3128",
                },
                {
                    "http_proxy": "http://proxyserver:3128",
                    "https_proxy": "http://proxyserver:3128",
                    "no_proxy": "localhost,127.0.0.1",
                },
                {
                    "PATH": "FAKEPATH",
                    "HTTP_PROXY": "http://proxyserver:3128",
                    "HTTPS_PROXY": "http://proxyserver:3128",
                    "NO_PROXY": "localhost,127.0.0.1",
                },
                id="add-no-proxy",
            ),
            pytest.param(
                {
                    "PATH": "FAKEPATH",
                    "HTTP_PROXY": "http://proxyserver:3128",
                    "HTTPS_PROXY": "http://proxyserver:3128",
                    "NO_PROXY": "localhost,127.0.0.1",
                },
                {
                    "http_proxy": "http://proxyserver:3120",
                    "https_proxy": "http://proxyserver:3128",
                    "no_proxy": "localhost,127.0.0.1",
                },
                {
                    "PATH": "FAKEPATH",
                    "HTTP_PROXY": "http://proxyserver:3120",
                    "HTTPS_PROXY": "http://proxyserver:3128",
                    "NO_PROXY": "localhost,127.0.0.1",
                },
                id="update-http-proxy",
            ),
            pytest.param(
                {
                    "PATH": "FAKEPATH",
                    "HTTP_PROXY": "http://proxyserver:3120",
                    "HTTPS_PROXY": "http://proxyserver:3128",
                    "NO_PROXY": "localhost,127.0.0.1",
                },
                {
                    "http_proxy": "http://proxyserver:3120",
                    "https_proxy": "http://proxyserver:3128",
                    "no_proxy": "",
                },
                {
                    "PATH": "FAKEPATH",
                    "HTTP_PROXY": "http://proxyserver:3120",
                    "HTTPS_PROXY": "http://proxyserver:3128",
                },
                id="reset-no-proxy",
            ),
        ],
    )
    def test_proxy_settings(
        self, ctx, monkeypatch, env_content, config, expected_content
    ):
        """Proxy config changes should update /etc/environment."""
        env_file_str = "\n".join(f"{k}={v}" for k, v in env_content.items())
        expected_str = "\n".join(
            f"{k}={v}" for k, v in expected_content.items()
        )

        mock_file = mock_open(read_data=env_file_str)
        monkeypatch.setattr("builtins.open", mock_file)

        state_in = testing.State(leader=True, config=config)
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        mock_file().write.assert_called_with(expected_str)
        assert_unit_status(state_out, "active")


class TestScenarioProperties(ReconciliationStability):
    """Check sunbeam-machine across repeated Scenario events."""

    @pytest.fixture()
    def complete_state(self):
        """Start with a configured machine."""
        return testing.State(leader=True)

    def observe(self, state):
        """Keep sysctls stable without restarting an already configured snapd."""
        charm.snap.set.assert_not_called()
        config = charm.sysctl.Config.return_value.configure.call_args.kwargs
        return config["config"], state.unit_status, state.opened_ports

    @pytest.mark.parametrize(
        "failures, repeats, enabled",
        [(0, 1, True), (3, 3, "true")],
    )
    def test_enable_parallel_instances_once(
        self, ctx, complete_state, failures, repeats, enabled
    ):
        """Retry failed writes and stop restarting snapd after success."""
        snap = charm.snap
        snap.get_one.return_value = False
        snap.set.reset_mock()
        snap.set.side_effect = [
            SnapError("snapd unavailable") for _ in range(failures)
        ] + [None]
        state = complete_state
        for _ in range(failures):
            state = ctx.run(ctx.on.config_changed(), state)
            assert state.unit_status.name == "blocked"
        state = ctx.run(ctx.on.config_changed(), state)
        assert state.unit_status.name == "active"
        snap.set.assert_called_with(
            "system", {"experimental.parallel-instances": True}
        )
        snap.get_one.return_value = enabled
        for _ in range(repeats):
            state = ctx.run(ctx.on.config_changed(), state)
            assert state.unit_status.name == "active"
        assert snap.set.call_count == failures + 1

    @pytest.mark.parametrize("remove", ["http_proxy", "https_proxy"])
    def test_proxy_removal(
        self, ctx, complete_state, monkeypatch, tmp_path, remove
    ):
        """Clearing one proxy preserves the other proxy and unrelated entries."""
        environment = tmp_path / "environment"
        monkeypatch.setattr(charm, "ETC_ENVIRONMENT", str(environment))
        monkeypatch.setattr(charm, "open", io.open, raising=False)

        environment.write_text("PATH=/usr/bin\n")
        proxies = {
            "http_proxy": "http://proxy.example:3128",
            "https_proxy": "http://proxy.example:3129",
        }
        state = complete_state
        for key in (None, remove):
            if key is not None:
                del proxies[key]
            state = ctx.run(
                ctx.on.config_changed(),
                replace(state, config=dict(proxies)),
            )
            expected = {
                "PATH": "/usr/bin",
                **{k.upper(): v for k, v in proxies.items()},
            }
            assert (
                dict(
                    line.split("=", 1)
                    for line in environment.read_text().splitlines()
                )
                == expected
            )
