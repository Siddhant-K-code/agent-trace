"""Rebuild ``schema.json`` from the OCSF schema server. Needs the network.

    python tests/fixtures/ocsf/build_schema.py

It takes the version and the profiles from ``agent_trace.ocsf_export`` and
keeps, for each class the export writes and each object under it, every
attribute name with its type, whether it is a list, whether it is required,
its profiles and its enum values. Descriptions are left out.
"""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "src"))

from agent_trace.ocsf_export import _CLASSES, OCSF_VERSION, PROFILES  # noqa: E402

URL = f"https://schema.ocsf.io/{OCSF_VERSION}/api"
CLASS_NAMES = {1001: "file_activity", 1007: "process_activity", 6003: "api_activity"}
# The objects the export writes. An attribute of any other object type is
# listed, and test_ocsf_export.py fails if the export writes one.
OBJECTS = (
    "actor", "ai_agent", "ai_capability", "ai_model", "api", "application", "device", "file",
    "http_request", "key_value_object", "metadata", "network_endpoint", "process", "product",
    "request", "service", "session", "url", "user",
)


def fetch(path: str) -> dict:
    with urllib.request.urlopen(f"{URL}/{path}", timeout=60) as response:
        return json.load(response)


def compact(item: dict) -> dict:
    attributes = {}
    for name, attribute in sorted(item["attributes"].items()):
        profiles = attribute.get("profiles") or []
        if profiles and not set(profiles) & set(PROFILES):
            continue
        entry = {"type": attribute.get("object_type") or attribute["type"]}
        if attribute.get("is_array"):
            entry["list"] = True
        if attribute.get("requirement") == "required":
            entry["required"] = True
        if attribute.get("enum") and name.endswith("_id"):
            entry["enum"] = sorted(int(value) for value in attribute["enum"])
        if attribute.get("@deprecated"):
            entry["deprecated"] = True
        attributes[name] = entry
    result = {"attributes": attributes}
    at_least_one = (item.get("constraints") or {}).get("at_least_one")
    if at_least_one:
        result["at_least_one"] = at_least_one
    return result


def main() -> None:
    schema = {
        "source": f"{URL} (https://github.com/ocsf/ocsf-schema, Apache-2.0)",
        "version": OCSF_VERSION,
        "classes": {
            str(uid): compact(fetch(f"classes/{CLASS_NAMES[uid]}")) for uid in sorted(_CLASSES)
        },
        "objects": {name: compact(fetch(f"objects/{name}")) for name in OBJECTS},
    }
    lines = [json.dumps(schema["source"]), json.dumps(schema["version"])]
    text = f'{{\n"source": {lines[0]},\n"version": {lines[1]}'
    for group in ("classes", "objects"):
        entries = ",\n".join(
            f"{json.dumps(name)}: {json.dumps(value, separators=(',', ':'))}"
            for name, value in schema[group].items()
        )
        text += f',\n"{group}": {{\n{entries}\n}}'
    (HERE / "schema.json").write_text(text + "\n}\n", encoding="utf-8")


if __name__ == "__main__":
    main()
