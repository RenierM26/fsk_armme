"""Check the user-facing manifest, release requirement and translations."""

from importlib.metadata import version
import json
from pathlib import Path

from packaging.requirements import Requirement
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components/fsk_armme"


def test_manifest_and_translations() -> None:
    """Check Core and SDK compatibility, integration metadata and English strings."""
    repository = json.loads((ROOT / "hacs.json").read_text())
    manifest = json.loads((COMPONENT / "manifest.json").read_text())
    assert Version(version("homeassistant")) >= Version(repository["homeassistant"])
    assert manifest["name"] == repository["name"]
    assert manifest["domain"] == COMPONENT.name
    assert manifest["iot_class"] == "cloud_polling"
    (requirement,) = map(Requirement, manifest["requirements"])
    assert requirement.name == "pyfskelec" and requirement.extras == {"async", "mqtt"}
    assert version("pyfskelec") in requirement.specifier
    assert json.loads((COMPONENT / "strings.json").read_text()) == json.loads(
        (COMPONENT / "translations/en.json").read_text()
    )
