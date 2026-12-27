"""Verify the installed Salute packages and the private diagnostics bundle."""

from __future__ import annotations

import hashlib
import json
import tomllib
from importlib import import_module
from importlib.metadata import distribution
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2] / "custom_components" / "sber_mqtt_bridge"
"""Integration directory shipped in the HACS archive."""


def test_vendored_diagnostics_match_the_wheel() -> None:
    """Check that the selected diagnostics files still match their release."""
    folder = ROOT / "_salute_diagnostics"
    receipt = json.loads((folder / "WHEEL.json").read_text())
    assert receipt["package"] == "salute-diagnostics"
    assert receipt["version"]
    assert receipt["files"]
    assert {file.name for file in folder.glob("*.py")} == {name for name in receipt["files"] if name.endswith(".py")}
    for filename, digest in receipt["files"].items():
        assert hashlib.sha256((folder / filename).read_bytes()).hexdigest() == digest, filename


def test_bridge_consumes_the_same_contract_as_mqtt() -> None:
    """Use one set of C2C models and tables across the adapters."""
    from salute_c2c_spec import sber_models, tables
    from salute_c2c_spec._generated import EVENT_ONLY_FEATURES
    from salute_mapper import tables as mapper_tables
    from salute_mapper.capabilities import DeviceProfile
    from salute_mqtt_client import publication

    from custom_components.sber_mqtt_bridge import sber_publisher
    from custom_components.sber_mqtt_bridge.devices import profile
    from custom_components.sber_mqtt_bridge.schema_validator import EVENT_ONLY_FEATURES as events

    assert mapper_tables is tables
    assert profile.DeviceProfile is DeviceProfile
    assert sber_publisher.Snapshot is publication.Snapshot
    assert EVENT_ONLY_FEATURES == events
    assert sber_models.SberDevice is publication.SberDevice
    assert sber_models.SberStatusPayload is publication.SberStatusPayload
    assert not list(ROOT.glob("_mapper_*.py"))
    assert not list((ROOT / "_generated").rglob("*.py"))
    assert not (ROOT.parents[1] / "tools/codegen.py").exists()
    assert not (ROOT.parents[1] / "tools/fetch_sber_schemas.py").exists()


def test_development_and_home_assistant_requirements_agree() -> None:
    """Install the same dependencies in CI and Home Assistant."""
    requirements = json.loads((ROOT / "manifest.json").read_text())["requirements"]
    project = tomllib.loads((ROOT.parents[1] / "pyproject.toml").read_text())["project"]
    assert sorted(requirements) == sorted(project["dependencies"])


@pytest.mark.parametrize("module_name", ["salute_c2c_spec", "salute_mapper", "salute_mqtt_client"])
def test_package_is_installed_once_at_the_manifest_version(module_name: str) -> None:
    """Load each public module from the exact distribution required by the manifest."""
    name = module_name.replace("_", "-")
    package = distribution(name)
    requirements = json.loads((ROOT / "manifest.json").read_text())["requirements"]
    assert [r for r in requirements if r.startswith(name)] == [f"{name}=={package.version}"]
    module = import_module(module_name)
    assert Path(module.__file__).samefile(package.locate_file(f"{module_name}/__init__.py"))
    assert not (ROOT / f"_{module_name}" / "__init__.py").exists()
