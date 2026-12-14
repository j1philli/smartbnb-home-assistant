"""manifest.json, strings.json and the bundled JSON schemas."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import unittest
from pathlib import Path

import ha_fakes

INTEGRATION_DIR = ha_fakes.INTEGRATION_DIR
SCHEMAS_DIR = INTEGRATION_DIR / "schemas"
CONTRACTS_DIR = ha_fakes.REPO_ROOT / "packages" / "contracts" / "schemas"


def protocol_signature(path: Path) -> str:
    """Match packages/contracts/test/bridge-v1.test.mjs, ignoring annotations."""
    def structural(obj):
        return {k: v for k, v in obj.items() if k not in {"description", "$comment", "examples"}}

    schema = json.loads(path.read_text(encoding="utf-8"), object_hook=structural)
    canonical = json.dumps(schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def load(path: Path):
    with path.open(encoding="utf-8") as fp:
        return json.load(fp)


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.manifest = load(INTEGRATION_DIR / "manifest.json")

    def test_required_keys(self):
        for key in ("domain", "name", "version", "iot_class", "config_flow", "requirements", "codeowners", "documentation"):
            with self.subTest(key):
                self.assertIn(key, self.manifest)

    def test_domain_matches_const_and_folder(self):
        ha_fakes.load_integration()
        from smartbnb.const import DOMAIN

        self.assertEqual(self.manifest["domain"], DOMAIN)
        self.assertEqual(self.manifest["domain"], INTEGRATION_DIR.name)

    def test_values(self):
        m = self.manifest
        self.assertIsInstance(m["name"], str)
        self.assertTrue(m["name"])
        # Custom integrations need a version Home Assistant can parse (AwesomeVersion; semver here).
        self.assertRegex(m["version"], r"^\d+\.\d+\.\d+$")
        self.assertIn(m["iot_class"], {
            "assumed_state", "calculated", "cloud_polling", "cloud_push", "local_polling", "local_push",
        })
        self.assertIs(m["config_flow"], True)
        self.assertIsInstance(m["requirements"], list)
        self.assertTrue(all(isinstance(r, str) and r for r in m["requirements"]))
        self.assertTrue(m["codeowners"])
        self.assertTrue(all(re.fullmatch(r"@[\w.-]+(/[\w.-]+)?", c) for c in m["codeowners"]), m["codeowners"])
        self.assertRegex(m["documentation"], r"^https://")
        if "integration_type" in m:
            self.assertIn(m["integration_type"], {"device", "entity", "hardware", "helper", "hub", "service", "system", "virtual"})

    def test_key_order_matches_hassfest(self):
        keys = list(self.manifest)
        self.assertEqual(keys[:2], ["domain", "name"])
        self.assertEqual(keys[2:], sorted(keys[2:]))

    def test_third_party_imports_are_declared(self):
        provided_by_ha = {"homeassistant", "aiohttp", "voluptuous"}
        declared = {re.split(r"[<>=!~\[ ]", r, maxsplit=1)[0].lower() for r in self.manifest["requirements"]}
        stdlib = set(__import__("sys").stdlib_module_names)
        for path in INTEGRATION_DIR.glob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    names = [node.module]
                for name in names:
                    top = name.split(".")[0]
                    if top in stdlib or top == "__future__" or top in provided_by_ha:
                        continue
                    with self.subTest(f"{path.name}: {top}"):
                        self.assertIn(top.lower(), declared)


def _class_flow_keys(class_name: str) -> tuple[set[str], set[str], set[str]]:
    """Error keys, abort reasons and form fields a flow class can produce, read from its source."""
    tree = ast.parse((INTEGRATION_DIR / "config_flow.py").read_text(encoding="utf-8"))
    target_class = next(
        (node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name),
        None,
    )
    if target_class is None:
        return set(), set(), set()
    errors: set[str] = set()
    aborts: set[str] = set()
    fields: set[str] = set()
    for node in ast.walk(target_class):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "errors"
                    and isinstance(node.value, ast.Constant)
                ):
                    errors.add(node.value.value)
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name == "async_abort":
                aborts.update(k.value.value for k in node.keywords if k.arg == "reason" and isinstance(k.value, ast.Constant))
            if name == "_abort_if_unique_id_configured":
                aborts.add("already_configured")
            if name in {"Required", "Optional"} and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant):
                    fields.add(arg.value)
                elif isinstance(arg, ast.Name):
                    ha_fakes.load_integration()
                    from smartbnb import const

                    fields.add(getattr(const, arg.id))
    return errors, aborts, fields


class StringsTests(unittest.TestCase):
    def setUp(self):
        self.strings = load(INTEGRATION_DIR / "strings.json")
        self.errors, self.aborts, self.fields = _class_flow_keys("SmartbnbConfigFlow")
        _, _, self.options_fields = _class_flow_keys("SmartbnbOptionsFlow")

    def test_flow_source_was_parsed(self):
        self.assertEqual(self.errors, {"cannot_connect", "invalid_pairing_code", "unknown"})
        self.assertEqual(self.aborts, {"already_configured"})
        self.assertEqual(self.fields, {"cloud_url", "pairing_code", "guest_entities"})
        self.assertEqual(self.options_fields, {"allow_locks", "report_errors", "guest_entities", "keypad_locks", "keypad_slot"})

    def test_error_keys_match_config_flow(self):
        self.assertEqual(set(self.strings["config"]["error"]), self.errors)

    def test_abort_keys_match_config_flow(self):
        self.assertEqual(set(self.strings["config"]["abort"]), self.aborts)

    # Both flows have two steps now (pair, then pick devices; options, then pick devices), so the fields
    # are compared across all of a flow's steps.
    def test_user_step_fields_match_form_schema(self):
        steps = self.strings["config"]["step"]
        self.assertEqual(set(steps), {"user", "devices"})
        self.assertEqual(set(steps["user"]["data"]), {"cloud_url", "pairing_code"})
        self.assertEqual(set().union(*(set(step["data"]) for step in steps.values())), self.fields)
        for step in steps.values():
            self.assertTrue(step["title"])
            self.assertTrue(step["description"])

    def test_options_init_step_fields_match_form_schema(self):
        steps = self.strings["options"]["step"]
        self.assertEqual(set(steps), {"init", "devices"})
        self.assertEqual(set(steps["init"]["data"]), {"allow_locks", "report_errors"})
        self.assertEqual(set().union(*(set(step["data"]) for step in steps.values())), self.options_fields)
        for step in steps.values():
            self.assertEqual(set(step["data_description"]), set(step["data"]))
            self.assertTrue(step["title"])
            self.assertTrue(step["description"])


    def test_device_pickers_say_that_picking_nothing_shares_nothing(self):
        for flow in ("config", "options"):
            step = self.strings[flow]["step"]["devices"]
            with self.subTest(flow):
                self.assertIn("if you pick nothing, nothing is shared", step["description"].lower())
                self.assertIn("share nothing", step["data_description"]["guest_entities"].lower())

    def test_report_errors_option_says_it_is_off_by_default(self):
        self.assertIn("off by default", self.strings["options"]["step"]["init"]["data_description"]["report_errors"].lower())

    def test_all_strings_are_non_empty(self):
        def walk(node, path=()):
            if isinstance(node, dict):
                for key, value in node.items():
                    yield from walk(value, path + (key,))
            else:
                yield path, node

        for path, value in walk(self.strings):
            with self.subTest("/".join(path)):
                self.assertIsInstance(value, str)
                self.assertTrue(value.strip())

    def test_english_translation_ships_with_the_integration(self):
        translation = INTEGRATION_DIR / "translations" / "en.json"
        self.assertTrue(translation.is_file())
        self.assertEqual(load(translation), self.strings)


class SchemaFileTests(unittest.TestCase):
    def setUp(self):
        self.paths = sorted(SCHEMAS_DIR.rglob("*"))
        self.json_paths = [p for p in self.paths if p.is_file()]

    def test_schema_dir_has_api_and_bridge_schemas(self):
        self.assertTrue(any(p.parent.name == "api" for p in self.json_paths))
        self.assertTrue(any(p.parent.name == "bridge" for p in self.json_paths))

    def test_every_file_is_valid_json_schema(self):
        for path in self.json_paths:
            rel = path.relative_to(SCHEMAS_DIR)
            with self.subTest(str(rel)):
                self.assertEqual(path.suffix, ".json")
                schema = load(path)
                self.assertIsInstance(schema, dict)
                self.assertEqual(schema.get("$schema"), "http://json-schema.org/draft-07/schema#")
                self.assertEqual(schema.get("$id"), path.stem)
                self.assertIn("type", schema)

    def test_every_ref_points_at_an_existing_schema(self):
        def refs(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    if key == "$ref":
                        yield value
                    else:
                        yield from refs(value)
            elif isinstance(node, list):
                for item in node:
                    yield from refs(item)

        for path in self.json_paths:
            for ref in refs(load(path)):
                with self.subTest(f"{path.relative_to(SCHEMAS_DIR)} -> {ref}"):
                    target = (path.parent / ref.split("#", 1)[0]).resolve()
                    self.assertTrue(target.is_file())
                    self.assertTrue(target.is_relative_to(SCHEMAS_DIR.resolve()))

    def test_bundled_copy_matches_shared_contracts(self):
        standalone = ha_fakes.TESTS_DIR / "bridge-v1.sha256.json"
        signatures = load(standalone if standalone.is_file() else CONTRACTS_DIR.parent / "compat/bridge-v1/schemas.sha256.json")
        ours = {p.relative_to(SCHEMAS_DIR) for p in self.json_paths}
        self.assertEqual({rel.as_posix() for rel in ours}, set(signatures))
        for rel in sorted(ours):
            with self.subTest(schema=str(rel)):
                self.assertEqual(protocol_signature(SCHEMAS_DIR / rel), signatures[rel.as_posix()])
        if standalone.is_file():
            return
        theirs = {p.relative_to(CONTRACTS_DIR) for p in (CONTRACTS_DIR / "bridge").glob("*.json")}
        theirs.add(Path("api/DeviceState.json"))
        self.assertEqual(ours, theirs, "run `pnpm --filter @smartbnb/contracts codegen`")
        for rel in sorted(ours):
            with self.subTest(str(rel)):
                self.assertEqual(load(SCHEMAS_DIR / rel), load(CONTRACTS_DIR / rel))


if __name__ == "__main__":
    unittest.main()
