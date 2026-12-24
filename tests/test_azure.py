"""Tests for azure_scan.py. Run with: python3 -m unittest discover -s tests -v"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

import azure_scan  # noqa: E402
import scan  # noqa: E402
from azure_scan import ParseError, ToolError  # noqa: E402

FIX = HERE / "fixtures" / "azure"
DATA = ROOT / "data" / "azure_retirements.json"
TODAY = dt.date(2026, 12, 16)
SUB_ID = "00000000-1111-2222-3333-444444444444"


def data():
    return azure_scan.load_azure_data(DATA)


def run_iac(path, today=TODAY, data_path=None):
    d = azure_scan.load_azure_data(Path(data_path) if data_path else DATA)
    return azure_scan.scan_iac(Path(path), d, today)


def named(result, name, kind=None):
    out = [d for d in result.deployments if d.deployment_name == name
           and (kind is None or d.kind == kind)]
    if len(out) != 1:
        raise AssertionError(f"expected one record named {name!r}, got {len(out)}: "
                             f"{[(d.kind, d.file, d.line) for d in result.deployments]}")
    return out[0]


def write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def cli(fn, argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = fn(argv)
    return code, out.getvalue(), err.getvalue()


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()


# ---------------------------------------------------------------- ARM

class ArmTests(TempDirCase):
    def test_nested_deployment_resolves_parameters_and_parameter_file(self):
        res = run_iac(FIX / "arm")
        dep = named(res, "gpt4o", kind="resource")
        self.assertEqual(dep.source, "iac")
        self.assertEqual(dep.file, "main.json")
        self.assertIsNotNone(dep.line)  # the resource object's start line in main.json
        self.assertEqual(dep.model_name, "gpt-4o")
        # modelVersion comes from main.parameters.json: ${AZURE_OPENAI_MODEL_VERSION=2024-08-06}
        self.assertEqual(dep.model_version, "2024-08-06")
        self.assertEqual(dep.retirement_date, "2027-04-14")
        self.assertEqual(dep.days_left, 119)
        self.assertEqual(dep.match, "retiring")
        self.assertEqual(dep.deployment_type, "standard")
        self.assertFalse(dep.needs_manual_migration)

    def test_nested_name_expression_gives_last_segment(self):
        res = run_iac(FIX / "arm")
        dep = named(res, "gpt4o", kind="resource")
        self.assertEqual(dep.deployment_name, "gpt4o")

    def test_unrelated_parameter_file_value_stays_unresolved_when_azd_has_no_default(self):
        res = run_iac(FIX / "arm")
        # accountName is "${AZURE_ENV_NAME}" (no default) so the account name is not resolved
        account_refs = [d for d in res.deployments if d.file == "main.json"]
        self.assertTrue(account_refs)

    def test_deployment_under_account_is_the_same_record_as_top_level(self):
        res = run_iac(FIX / "arm")
        names = sorted(d.deployment_name for d in res.deployments if d.kind == "resource")
        self.assertEqual(names, ["gpt4o", "legacy", "unpinned"])

    def test_top_level_deployment_with_manual_scale_is_other_type(self):
        res = run_iac(FIX / "arm")
        dep = named(res, "legacy", kind="resource")
        self.assertEqual(dep.sku_name, "Manual")
        self.assertEqual(dep.deployment_type, "other")
        self.assertEqual(dep.upgrade_outlook, azure_scan.OUTLOOK_OTHER)
        self.assertEqual(dep.retirement_date, "2027-04-14")

    def test_unpinned_version_lists_candidates(self):
        res = run_iac(FIX / "arm")
        dep = named(res, "unpinned", kind="resource")
        self.assertEqual(dep.match, "version-not-pinned")
        self.assertIsNone(dep.model_version)
        self.assertIsNone(dep.upgrade_outlook)
        versions = [c["version"] for c in dep.candidates]
        self.assertIn("2025-04-14", versions)
        self.assertEqual(dep.candidates, sorted(dep.candidates,
                                                key=lambda c: (c["retirement_date"] or "9999-99-99",
                                                               c["version"] or "")))

    def test_parameter_default_array_gives_config_record(self):
        res = run_iac(FIX / "arm")
        dep = named(res, "config-one", kind="config")
        self.assertEqual(dep.model_name, "gpt-4o")
        self.assertEqual(dep.model_version, "2024-08-06")
        self.assertEqual(dep.retirement_date, "2027-04-14")

    def test_parameter_file_overrides_default_so_default_config_is_not_walked(self):
        # The default of `deployments` is not overridden here, so it is walked once.
        res = run_iac(FIX / "arm")
        configs = [d for d in res.deployments if d.kind == "config"]
        self.assertEqual(len(configs), 1)

    def test_malformed_arm_template_is_an_error_and_the_scan_continues(self):
        base = self.tmp
        write(base / "broken.json", '{"$schema": "https://x/deploymentTemplate.json#", "resources": [')
        write(base / "good" / "main.json", json.dumps({
            "$schema": "https://x/deploymentTemplate.json#",
            "resources": [{"type": "Microsoft.CognitiveServices/accounts/deployments",
                           "name": "a/chat",
                           "properties": {"model": {"format": "OpenAI", "name": "gpt-4o",
                                                    "version": "2024-05-13"}}}]}))
        res = run_iac(base)
        self.assertEqual([e["file"] for e in res.errors], ["broken.json"])
        self.assertEqual(named(res, "chat").file, os.path.join("good", "main.json").replace(os.sep, "/"))


class ArmParameterFileTests(unittest.TestCase):
    def test_azd_default_form_resolves_to_its_default(self):
        self.assertEqual(azure_scan.scalar(azure_scan.json_to_node("${AZURE_OPENAI_MODEL_VERSION=2024-08-06}"), {}), ("2024-08-06", None))

    def test_azd_form_without_default_stays_unresolved(self):
        self.assertEqual(azure_scan.scalar(azure_scan.json_to_node("${AZURE_ENV_NAME}"), {}),
                         (None, "${AZURE_ENV_NAME}"))

    def test_azd_empty_default_is_unresolved(self):
        self.assertEqual(azure_scan.scalar(azure_scan.json_to_node("${NAME=}"), {}),
                         (None, "${NAME=}"))

    def test_arm_parameter_reference_resolves_through_env(self):
        env = {"parameters.v": azure_scan.json_to_node("2024-05-13")}
        self.assertEqual(azure_scan.scalar(azure_scan.json_to_node("[parameters('v')]"), env, arm=True),
                         ("2024-05-13", None))

    def test_arm_unknown_function_stays_as_expression(self):
        text = "[concat(parameters('x'), '/y')]"
        self.assertEqual(azure_scan.scalar(azure_scan.json_to_node(text), {}, arm=True), (None, text))


class ArmPairingTests(unittest.TestCase):
    def test_param_file_pairs_with_template_by_stem(self):
        srcs = [azure_scan._Src(path=Path("/x/main.json"), rel="main.json", kind="json", text=""),
                azure_scan._Src(path=Path("/x/main.parameters.json"), rel="main.parameters.json", kind="json", text="")]
        pj = azure_scan._param_json_for(srcs[0], [srcs[1]])
        self.assertIs(pj, srcs[1])

    def test_single_param_file_is_used_when_no_stem_match(self):
        tpl = azure_scan._Src(path=Path("/x/azuredeploy.json"), rel="a", kind="json", text="")
        only = azure_scan._Src(path=Path("/x/other.parameters.json"), rel="b", kind="json", text="")
        self.assertIs(azure_scan._param_json_for(tpl, [only]), only)

    def test_no_param_file_gives_none(self):
        tpl = azure_scan._Src(path=Path("/x/azuredeploy.json"), rel="a", kind="json", text="")
        self.assertIsNone(azure_scan._param_json_for(tpl, []))


# ---------------------------------------------------------------- Bicep

class BicepTests(unittest.TestCase):
    def test_direct_literal_nested_deployment_is_provisioned_and_manual(self):
        res = run_iac(FIX / "bicep-literals")
        dep = named(res, "direct-literal", kind="resource")
        self.assertEqual(dep.file, "main.bicep")
        self.assertEqual(dep.line, 12)
        self.assertEqual(dep.model_name, "gpt-4.1")
        self.assertEqual(dep.model_version, "2025-04-14")
        self.assertEqual(dep.retirement_date, "2027-04-14")
        self.assertEqual(dep.sku_name, "ProvisionedManaged")
        self.assertEqual(dep.sku_capacity, 100)
        self.assertEqual(dep.deployment_type, "provisioned")
        self.assertEqual(dep.upgrade_outlook, azure_scan.OUTLOOK_PROVISIONED)
        self.assertTrue(dep.needs_manual_migration)  # NoAutoUpgrade and Provisioned

    def test_variable_and_param_default_resolve(self):
        res = run_iac(FIX / "bicep-literals")
        dep = named(res, "var-based", kind="resource")
        self.assertEqual(dep.model_name, "gpt-4o")  # var modelName
        self.assertEqual(dep.model_version, "2024-08-06")  # param modelVersion default
        self.assertEqual(dep.retirement_date, "2027-04-14")
        self.assertEqual(dep.deployment_type, "batch")
        self.assertEqual(dep.upgrade_outlook, azure_scan.OUTLOOK_BATCH)
        self.assertTrue(dep.needs_manual_migration)

    def test_conditional_resource_is_reported(self):
        res = run_iac(FIX / "bicep-literals")
        dep = named(res, "maybe", kind="resource")
        self.assertEqual(dep.model_name, "gpt-5")
        self.assertEqual(dep.retirement_date, "2027-02-09")
        self.assertEqual(dep.days_left, 55)
        self.assertEqual(dep.deployment_type, "standard")
        self.assertFalse(dep.needs_manual_migration)

    def test_comment_with_model_object_is_not_reported(self):
        res = run_iac(FIX / "bicep-literals")
        self.assertFalse([d for d in res.deployments if d.kind == "config"])

    def test_string_with_braces_does_not_break_nesting(self):
        # `var braces = 'a { b } c'` and the conditional resource after it still parse
        res = run_iac(FIX / "bicep-literals")
        self.assertEqual(res.errors, [])
        self.assertIsNotNone(named(res, "maybe", kind="resource"))

    def test_bicepparam_overrides_param_default(self):
        res = run_iac(FIX / "bicep-override")
        dep = named(res, "overridable", kind="resource")
        self.assertEqual(dep.model_version, "2024-08-06")  # from main.bicepparam
        self.assertEqual(dep.retirement_date, "2027-04-14")
        self.assertEqual(dep.model_name, "gpt-4o")

    def test_bicep_default_is_not_used_when_bicepparam_overrides_it(self):
        res = run_iac(FIX / "bicep-override")
        self.assertFalse([d for d in res.deployments if d.model_version == "2024-05-13"])

    def test_loop_over_param_array_gives_unresolved_resource_and_config_records(self):
        res = run_iac(FIX / "azd-bicep")
        loop = [d for d in res.deployments if d.kind == "resource" and d.match == "loop"]
        self.assertEqual(len(loop), 1)
        self.assertEqual(loop[0].model_name_expr, "d.model.name")
        self.assertEqual(loop[0].model_version_expr, "d.model.version")
        self.assertIsNone(loop[0].model_name)
        self.assertEqual(loop[0].line, 46)
        configs = sorted(d.deployment_name for d in res.deployments if d.kind == "config")
        self.assertEqual(configs, ["chat", "embed"])

    def test_config_objects_in_param_array_are_not_also_resources(self):
        res = run_iac(FIX / "azd-bicep")
        chat = named(res, "chat", kind="config")
        self.assertEqual(chat.model_name, "gpt-4o")
        self.assertEqual(chat.model_version, "2024-05-13")
        self.assertEqual(chat.retirement_date, "2027-01-14")
        self.assertEqual(chat.replacement, "gpt-5.1 (2025-11-13)")
        self.assertEqual(chat.sku_name, "GlobalStandard")
        self.assertEqual(chat.sku_capacity, 30)
        # the loop body is a resource with unresolved expressions, never a second config
        self.assertEqual(len([d for d in res.deployments if d.deployment_name == "chat"]), 1)

    def test_bicep_name_key_in_config_is_deployment_name(self):
        res = run_iac(FIX / "azd-bicep")
        embed = named(res, "embed", kind="config")
        self.assertEqual(embed.model_name, "text-embedding-3-large")

    def test_bicep_resource_without_loop_has_no_loop_flag_effect(self):
        res = run_iac(FIX / "bicep-override")
        dep = named(res, "overridable", kind="resource")
        self.assertEqual(dep.match, "retiring")


class BicepParamDefaultTests(TempDirCase):
    def test_param_default_without_bicepparam_resolves(self):
        write(self.tmp / "main.bicep", """
param modelName string = 'gpt-4o'
param modelVersion string = '2024-05-13'
resource dep 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {
  name: 'defaulted'
  properties: { model: { format: 'OpenAI', name: modelName, version: modelVersion } }
  sku: { name: 'Standard', capacity: 1 }
}
""")
        res = run_iac(self.tmp)
        dep = named(res, "defaulted", kind="resource")
        self.assertEqual(dep.retirement_date, "2027-01-14")
        self.assertEqual(dep.days_left, 29)

    def test_fine_tuned_model_id_uses_fine_tuned_rows(self):
        write(self.tmp / "main.bicep", """
resource ft 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {
  name: 'ft'
  properties: { model: { format: 'OpenAI', name: 'gpt-4o-2024-08-06.ft-abc123', version: '2024-08-06' } }
  sku: { name: 'Standard', capacity: 1 }
}
""")
        res = run_iac(self.tmp)
        dep = named(res, "ft", kind="resource")
        self.assertEqual(dep.match, "fine-tuned")
        self.assertEqual(dep.model_name, "gpt-4o-2024-08-06.ft-abc123")
        self.assertEqual(dep.retirement_date, "2027-10-01")
        self.assertEqual(dep.days_left, 289)
        self.assertIsNone(dep.replacement)  # the data lists no replacement for this version
        self.assertEqual(dep.upgrade_outlook, azure_scan.OUTLOOK_STANDARD_NO_REPLACEMENT)
        self.assertIn("Training retirement", " ".join(dep.notes))

    def test_unknown_model_is_not_listed(self):
        write(self.tmp / "main.bicep", """
resource x 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {
  name: 'x'
  properties: { model: { format: 'OpenAI', name: 'not-a-real-model', version: '1' } }
  sku: { name: 'Standard', capacity: 1 }
}
""")
        dep = named(run_iac(self.tmp), "x", kind="resource")
        self.assertEqual(dep.match, "not-listed")
        self.assertIsNone(dep.retirement_date)
        self.assertIsNone(dep.upgrade_outlook)

    def test_provisioned_and_batch_sku_families_are_classified(self):
        for sku, expected in [("ProvisionedManaged", "provisioned"),
                              ("GlobalProvisionedManaged", "provisioned"),
                              ("DataZoneProvisionedManaged", "provisioned"),
                              ("GlobalBatch", "batch"),
                              ("GlobalStandard", "standard"),
                              ("DataZoneStandard", "standard"),
                              ("Standard", "standard"),
                              ("Developer", "developer"),
                              ("Weird", "other")]:
            self.assertEqual(azure_scan.deployment_type(sku), expected, sku)
        self.assertEqual(azure_scan.deployment_type(None), "unknown")
        self.assertEqual(azure_scan.deployment_type("PROVISIONEDMANAGED"), "provisioned")

    def test_date_row_with_null_retirement_is_no_date(self):
        data_path = self.tmp / "data.json"
        doc = json.loads(DATA.read_text(encoding="utf-8"))
        doc["models"] = [{"name": "gpt-x", "version": "1", "section": "s", "kind": "base",
                          "lifecycle": None, "retirement_date": None, "replacement": None,
                          "footnotes": []}]
        data_path.write_text(json.dumps(doc), encoding="utf-8")
        write(self.tmp / "main.bicep", """
resource x 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {
  name: 'x'
  properties: { model: { format: 'OpenAI', name: 'gpt-x', version: '1' } }
  sku: { name: 'Standard', capacity: 1 }
}
""")
        res = run_iac(self.tmp, data_path=data_path)
        dep = named(res, "x", kind="resource")
        self.assertEqual(dep.match, "no-date")
        self.assertIsNone(dep.days_left)
        self.assertEqual(res.errors, [])

    def test_today_after_retirement_is_already_retired_with_negative_days(self):
        res = run_iac(FIX / "bicep-literals", today=dt.date(2028, 1, 1))
        dep = named(res, "maybe", kind="resource")
        self.assertEqual(dep.status, "already retired")
        self.assertLess(dep.days_left, 0)
        self.assertEqual(dep.days_left, (dt.date(2027, 2, 9) - dt.date(2028, 1, 1)).days)

    def test_expression_model_name_is_unresolved_with_source_text(self):
        write(self.tmp / "main.bicep", """
param m string
resource x 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {
  name: 'x'
  properties: { model: { format: 'OpenAI', name: m, version: '1' } }
}
""")
        dep = named(run_iac(self.tmp), "x", kind="resource")
        self.assertEqual(dep.match, "unresolved")
        self.assertIsNone(dep.model_name)
        self.assertEqual(dep.model_name_expr, "m")


class BicepTokenizerTests(unittest.TestCase):
    def tokens(self, src):
        return azure_scan.bicep_tokens(src)

    def test_unterminated_string_is_a_parse_error(self):
        with self.assertRaises(ParseError):
            azure_scan.parse_bicep("param x string = 'oops\n")

    def test_unbalanced_brace_is_a_parse_error(self):
        with self.assertRaises(ParseError):
            azure_scan.parse_bicep("resource r 'Microsoft.X/y@1' = {\n name: 'a'\n")

    def test_stray_closing_brace_is_a_parse_error(self):
        with self.assertRaises(ParseError):
            azure_scan.parse_bicep("}\n")

    def test_multiline_triple_quoted_string(self):
        f = azure_scan.parse_bicep("var s = '''line one\nline two'''\nparam p string = 'x'\n")
        self.assertIn("p", f.params)
        self.assertEqual(f.variables["s"].value, "line one\nline two")

    def test_interpolation_with_nested_braces_and_strings(self):
        src = "var s = 'a ${ concat('{', 'b') } c'\nparam p string = 'z'\n"
        f = azure_scan.parse_bicep(src)
        self.assertIn("p", f.params)
        self.assertTrue(f.variables["s"].interp)

    def test_block_comments_and_line_numbers(self):
        src = "/* one\ntwo */\nparam p string = 'x'\n"
        f = azure_scan.parse_bicep(src)
        self.assertIn("p", f.params)
        self.assertEqual(f.params["p"].line, 3)

    def test_unterminated_block_comment_is_a_parse_error(self):
        with self.assertRaises(ParseError):
            azure_scan.parse_bicep("/* never closed\nparam p string = 'x'\n")

    def test_escaped_quote_in_string(self):
        f = azure_scan.parse_bicep("param p string = 'it\\'s'\n")
        self.assertEqual(f.params["p"].value, "it's")

    def test_decorator_and_nested_child_resource(self):
        src = ("@batchSize(1)\nresource a 'Microsoft.CognitiveServices/accounts@2024-10-01' = {\n"
               "  name: 'acct'\n  resource c 'deployments' = {\n    name: 'kid'\n  }\n}\n")
        f = azure_scan.parse_bicep(src)
        kid = [r for r in f.resources if r.sym == "c"][0]
        self.assertEqual(kid.parent_type, "Microsoft.CognitiveServices/accounts")
        self.assertEqual(kid.type_name, "deployments")

    def test_using_line_is_read(self):
        f = azure_scan.parse_bicep("using './main.bicep'\nparam a = 1\n")
        self.assertEqual(f.usings, ["./main.bicep"])
        self.assertEqual(f.params["a"].value, 1)


# ---------------------------------------------------------------- Terraform

class TerraformTests(TempDirCase):
    def test_azurerm_provisioned_with_tfvars_override(self):
        res = run_iac(FIX / "terraform")
        dep = named(res, "chat", kind="resource")
        self.assertEqual(dep.model_name, "gpt-4o")
        # var.model_version default is 2024-05-13; terraform.tfvars overrides it
        self.assertEqual(dep.model_version, "2024-08-06")
        self.assertEqual(dep.retirement_date, "2027-04-14")
        self.assertEqual(dep.sku_name, "ProvisionedManaged")
        self.assertEqual(dep.sku_capacity, 50)
        self.assertTrue(dep.needs_manual_migration)

    def test_old_scale_block_is_used_as_sku_and_local_resolves(self):
        res = run_iac(FIX / "terraform")
        dep = named(res, "old", kind="resource")
        self.assertEqual(dep.model_name, "gpt-4.1")  # local.ds_model
        self.assertEqual(dep.sku_name, "Standard")
        self.assertEqual(dep.sku_capacity, 1)
        self.assertEqual(dep.version_upgrade_option, "NoAutoUpgrade")
        self.assertEqual(dep.upgrade_outlook, azure_scan.OUTLOOK_NOAUTO)
        self.assertTrue(dep.needs_manual_migration)

    def test_for_each_over_map_variable_gives_config_and_unresolved_resource(self):
        res = run_iac(FIX / "terraform")
        each = [d for d in res.deployments if d.match == "loop" and d.file == "main.tf"]
        self.assertEqual(len(each), 1)
        self.assertEqual(each[0].model_name_expr, "each.value.model_name")
        cfg = [d for d in res.deployments if d.kind == "config"]
        self.assertEqual(len(cfg), 1)
        self.assertEqual(cfg[0].model_name, "gpt-4o")
        self.assertEqual(cfg[0].model_version, "2024-08-06")
        self.assertEqual(cfg[0].sku_name, "GlobalStandard")
        self.assertEqual(cfg[0].file, "variables.tf")

    def test_azapi_body_object_is_read(self):
        res = run_iac(FIX / "terraform")
        dep = named(res, "azapi-dep", kind="resource")
        self.assertEqual(dep.model_name, "gpt-5")
        self.assertEqual(dep.deployment_type, "batch")
        self.assertEqual(dep.sku_capacity, 2)
        self.assertTrue(dep.needs_manual_migration)

    def test_azapi_jsonencode_body_is_read(self):
        res = run_iac(FIX / "terraform")
        dep = named(res, "azapi-json", kind="resource")
        self.assertEqual(dep.model_name, "gpt-4.1")
        self.assertEqual(dep.sku_name, "Standard")
        self.assertEqual(dep.retirement_date, "2027-04-14")

    def test_heredoc_and_comment_mentioning_a_model_are_not_reported(self):
        res = run_iac(FIX / "terraform")
        self.assertEqual(res.errors, [])
        self.assertFalse([d for d in res.deployments if d.line == 1])

    def test_var_default_is_used_when_no_tfvars(self):
        write(self.tmp / "main.tf", '''
variable "v" {
  default = "2024-05-13"
}
resource "azurerm_cognitive_deployment" "d" {
  name = "d"
  model {
    format  = "OpenAI"
    name    = "gpt-4o"
    version = var.v
  }
  sku {
    name     = "Standard"
    capacity = 1
  }
}
''')
        dep = named(run_iac(self.tmp), "d", kind="resource")
        self.assertEqual(dep.model_version, "2024-05-13")
        self.assertEqual(dep.retirement_date, "2027-01-14")

    def test_tf_json_resource_is_read(self):
        write(self.tmp / "main.tf.json", json.dumps({"resource": {"azurerm_cognitive_deployment": {
            "tj": {"name": "tj", "model": {"format": "OpenAI", "name": "gpt-4o", "version": "2024-05-13"},
                   "sku": {"name": "Standard", "capacity": 1}}}}}))
        dep = named(run_iac(self.tmp), "tj", kind="resource")
        self.assertEqual(dep.retirement_date, "2027-01-14")
        self.assertEqual(dep.file, "main.tf.json")

    def test_terraform_tfvars_json_override(self):
        write(self.tmp / "main.tf", '''
variable "v" {
  default = "2024-05-13"
}
resource "azurerm_cognitive_deployment" "d" {
  name = "d"
  model {
    format  = "OpenAI"
    name    = "gpt-4o"
    version = var.v
  }
}
''')
        write(self.tmp / "terraform.tfvars.json", json.dumps({"v": "2024-08-06"}))
        dep = named(run_iac(self.tmp), "d", kind="resource")
        self.assertEqual(dep.model_version, "2024-08-06")


# ---------------------------------------------------------------- IaC edge cases

class IacEdgeTests(TempDirCase):
    def test_empty_directory_gives_no_records_and_exit_0(self):
        code, out, _ = cli(azure_scan.main_iac, [str(self.tmp), "--today", "2026-12-16",
                                                 "--out-dir", str(self.tmp / "out")])
        self.assertEqual(code, 0)
        self.assertIn("0 deployment record(s)", out)

    def test_empty_files_are_not_errors(self):
        for name in ("main.bicep", "main.tf", "main.json", "main.bicepparam", "terraform.tfvars"):
            write(self.tmp / name, "")
        res = run_iac(self.tmp)
        self.assertEqual(res.errors, [])
        self.assertEqual(res.deployments, [])
        self.assertEqual(res.files_scanned, 5)

    def test_malformed_bicep_is_an_error_and_the_scan_continues(self):
        write(self.tmp / "broken" / "main.bicep", "resource r 'Microsoft.X/y@1' = {\n  name: 'a'\n")
        write(self.tmp / "good" / "main.bicep", """
resource ok 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {
  name: 'ok'
  properties: { model: { format: 'OpenAI', name: 'gpt-4o', version: '2024-05-13' } }
  sku: { name: 'Standard', capacity: 1 }
}
""")
        res = run_iac(self.tmp)
        self.assertEqual(len(res.errors), 1)
        self.assertEqual(res.errors[0]["file"], "broken/main.bicep")
        self.assertIn("unbalanced", res.errors[0]["error"])
        self.assertIsNotNone(named(res, "ok", kind="resource"))

    def test_malformed_hcl_unclosed_block_is_an_error(self):
        write(self.tmp / "main.tf", 'resource "azurerm_cognitive_deployment" "x" {\n  name = "x"\n')
        res = run_iac(self.tmp)
        self.assertEqual([e["file"] for e in res.errors], ["main.tf"])

    def test_malformed_hcl_unterminated_string_is_an_error(self):
        write(self.tmp / "main.tf", 'variable "x" {\n  default = "oops\n}\n')
        res = run_iac(self.tmp)
        self.assertEqual([e["file"] for e in res.errors], ["main.tf"])

    def test_malformed_unrelated_json_is_silently_skipped(self):
        write(self.tmp / "package.json", "{ this is not json")
        res = run_iac(self.tmp)
        self.assertEqual(res.errors, [])
        self.assertEqual(res.deployments, [])

    def test_unreadable_file_is_an_error(self):
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root can read a chmod 000 file")
        path = self.tmp / "main.bicep"
        write(path, "param p string = 'x'\n")
        os.chmod(path, 0)
        try:
            res = run_iac(self.tmp)
        finally:
            os.chmod(path, 0o644)
        self.assertEqual([e["file"] for e in res.errors], ["main.bicep"])

    def test_env_file_is_never_read(self):
        from unittest import mock
        write(self.tmp / ".env", 'MODEL="gpt-4o"\n')
        write(self.tmp / "main.bicep", "param p string = 'x'\n")
        real = scan._read_text
        seen = []

        def spy(path):
            seen.append(Path(path).name)
            return real(path)

        with mock.patch.object(scan, "_read_text", side_effect=spy):
            res = run_iac(self.tmp)
        self.assertNotIn(".env", seen)
        self.assertIn({"file": ".env", "reason": "env file (never read)"}, res.skipped)
        self.assertEqual(res.deployments, [])

    def test_symlink_is_not_followed(self):
        outside = self.tmp / "outside"
        write(outside / "real.bicep", """
resource ln 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {
  name: 'ln'
  properties: { model: { format: 'OpenAI', name: 'gpt-4o', version: '2024-05-13' } }
}
""")
        root = self.tmp / "root"
        root.mkdir()
        try:
            os.symlink(outside / "real.bicep", root / "link.bicep")
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not available")
        res = run_iac(root)
        self.assertIn({"file": "link.bicep", "reason": "symlink"}, res.skipped)
        self.assertEqual(res.deployments, [])

    def test_gitignored_file_is_skipped(self):
        write(self.tmp / ".gitignore", "skip.bicep\nignored/\n")
        write(self.tmp / "skip.bicep", """
resource s 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {
  name: 's'
  properties: { model: { format: 'OpenAI', name: 'gpt-4o', version: '2024-05-13' } }
}
""")
        write(self.tmp / "ignored" / "x.bicep", "param p string = 'x'\n")
        res = run_iac(self.tmp)
        self.assertIn({"file": "skip.bicep", "reason": "gitignore"}, res.skipped)
        self.assertEqual(res.deployments, [])

    def test_report_folder_inside_the_scanned_tree_is_not_read_back(self):
        write(self.tmp / "main.bicep", """
resource a 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {
  name: 'a'
  properties: { model: { format: 'OpenAI', name: 'gpt-4o', version: '2024-05-13' } }
}
""")
        baseline = len(run_iac(self.tmp).deployments)
        out = self.tmp / "azure-report"
        code, _, _ = cli(azure_scan.main_iac, [str(self.tmp), "--today", "2026-12-16", "--out-dir", str(out)])
        self.assertEqual(code, 1)
        self.assertTrue((out / "azure-report.json").exists())
        again = azure_scan.scan_iac(self.tmp, data(), TODAY, out_dir=out.resolve())
        self.assertEqual(len(again.deployments), baseline)
        self.assertEqual(baseline, 1)

    def test_bicep_config_is_reported_whatever_the_name(self):
        write(self.tmp / "main.bicep", """
param deployments array = [
  { name: 'x', model: { format: 'OpenAI', name: 'not-a-real-model', version: '1' }, sku: { name: 'Standard', capacity: 1 } }
]
""")
        res = run_iac(self.tmp)
        cfg = named(res, "x", kind="config")
        self.assertEqual(cfg.match, "not-listed")

    def test_plain_json_config_with_unknown_name_is_not_reported(self):
        write(self.tmp / "package.json", '{"model": {"name": "unknown-thing", "version": "1"}}')
        self.assertEqual(run_iac(self.tmp).deployments, [])

    def test_binary_file_is_skipped(self):
        (self.tmp / "main.bicep").write_bytes(b"param p string = 'x'\x00\x00\x01")
        res = run_iac(self.tmp)
        self.assertIn({"file": "main.bicep", "reason": "binary"}, res.skipped)
        self.assertEqual(res.errors, [])

    def test_file_over_size_limit_is_skipped(self):
        from unittest import mock
        write(self.tmp / "main.bicep", "param p string = 'x'\n")
        with mock.patch.object(scan, "MAX_BYTES", 4):
            res = run_iac(self.tmp)
        self.assertIn({"file": "main.bicep", "reason": "larger than 2 MB"}, res.skipped)


class HclTokenizerTests(unittest.TestCase):
    def test_heredoc_with_interpolation_and_braces(self):
        src = 'locals {\n  note = <<-EOT\n    x ${local.y} { z\n  EOT\n  y = 1\n}\n'
        f = azure_scan.parse_hcl(src)
        blk = f.body.blocks[0]
        names = [a.name for a in blk.body.attrs]
        self.assertEqual(names, ["note", "y"])
        self.assertTrue(blk.body.attrs[0].value.interp)

    def test_unclosed_heredoc_is_a_parse_error(self):
        with self.assertRaises(ParseError):
            azure_scan.parse_hcl("x = <<EOT\nnever closed\n")

    def test_unbalanced_hcl_brace_is_a_parse_error(self):
        with self.assertRaises(ParseError):
            azure_scan.parse_hcl('resource "a" "b" {\n  x = 1\n')

    def test_stray_hcl_closing_brace_is_a_parse_error(self):
        with self.assertRaises(ParseError):
            azure_scan.parse_hcl("}\n")

    def test_comments_of_all_three_styles_are_ignored(self):
        src = "# hash\n// slashes\n/* block\n */\nv = 1 # trailing\n"
        f = azure_scan.parse_hcl(src)
        self.assertEqual([a.name for a in f.body.attrs], ["v"])

    def test_object_with_colon_and_equals_separators_and_escapes(self):
        f = azure_scan.parse_hcl('x = { a = "q\\"uote", "b": [1, 2] }\n')
        obj = f.body.attrs[0].value
        self.assertEqual([k for k, _, _ in obj.members], ["a", "b"])
        self.assertEqual(obj.members[0][1].value, 'q"uote')

    def test_template_directive_makes_an_interpolated_string(self):
        f = azure_scan.parse_hcl('x = "a %{ if true }b%{ endif }"\n')
        self.assertTrue(f.body.attrs[0].value.interp)


# ---------------------------------------------------------------- inventory

def deployment(name, model="gpt-4o", version="2024-08-06", sku="Standard", cap=1, rg="rg-app",
               acct="acct-1", vuo=None, with_id=True):
    el = {"name": name,
          "sku": {"name": sku, "capacity": cap},
          "properties": {"model": {"format": "OpenAI", "name": model, "version": version},
                         "provisioningState": "Succeeded"}}
    if vuo is not None:
        el["properties"]["versionUpgradeOption"] = vuo
    if with_id:
        el["id"] = (f"/subscriptions/{SUB_ID}/resourceGroups/{rg}/providers/"
                    f"Microsoft.CognitiveServices/accounts/{acct}/deployments/{name}")
    return el


class InventoryTests(TempDirCase):
    def inv(self, text_or_bytes, **kw):
        path = self.tmp / "inv.json"
        if isinstance(text_or_bytes, bytes):
            path.write_bytes(text_or_bytes)
        else:
            path.write_text(text_or_bytes, encoding="utf-8")
        return azure_scan.parse_inventory([str(path)], data(), TODAY, **kw)

    def test_array_from_az_output_fixture(self):
        res = azure_scan.parse_inventory([str(FIX / "inventory" / "az-deployments.json")], data(), TODAY)
        self.assertEqual(len(res.deployments), 2)
        chat = named(res, "chat")
        self.assertEqual(chat.source, "inventory")
        self.assertEqual(chat.resource_group, "rg-app")
        self.assertEqual(chat.account, "acct-1")
        self.assertEqual(chat.line, None)
        self.assertEqual(chat.file, str(FIX / "inventory" / "az-deployments.json"))
        self.assertEqual(chat.sku_name, "ProvisionedManaged")
        self.assertEqual(chat.sku_capacity, 100)
        self.assertEqual(chat.deployment_type, "provisioned")
        self.assertTrue(chat.needs_manual_migration)
        self.assertEqual(chat.retirement_date, "2027-04-14")
        self.assertEqual(chat.days_left, 119)
        embed = named(res, "embed")
        self.assertEqual(embed.model_name, "gpt-4.1")
        self.assertTrue(embed.needs_manual_migration)  # NoAutoUpgrade on a standard deployment
        self.assertEqual(embed.upgrade_outlook, azure_scan.OUTLOOK_NOAUTO)

    def test_missing_model_is_skipped_with_index(self):
        res = azure_scan.parse_inventory([str(FIX / "inventory" / "az-deployments.json")], data(), TODAY)
        self.assertEqual(res.skipped, [{"file": str(FIX / "inventory" / "az-deployments.json"),
                                        "reason": "no properties.model.name", "index": 2}])

    def test_non_object_element_is_skipped(self):
        res = self.inv(json.dumps([5, deployment("ok")]))
        self.assertEqual(res.skipped[0]["reason"], "not an object")
        self.assertEqual(res.skipped[0]["index"], 0)
        self.assertEqual(len(res.deployments), 1)

    def test_value_object_shape(self):
        res = self.inv(json.dumps({"value": [deployment("a")]}))
        self.assertEqual([d.deployment_name for d in res.deployments], ["a"])

    def test_single_object_shape(self):
        res = self.inv(json.dumps(deployment("single")))
        self.assertEqual([d.deployment_name for d in res.deployments], ["single"])

    def test_concatenated_arrays_in_one_file(self):
        text = json.dumps([deployment("a")]) + "\n\n" + json.dumps([deployment("b", acct="acct-2")])
        res = self.inv(text)
        self.assertEqual(sorted(d.deployment_name for d in res.deployments), ["a", "b"])
        self.assertEqual(sorted(d.account for d in res.deployments), ["acct-1", "acct-2"])

    def test_utf16_file_with_bom(self):
        res = self.inv(json.dumps([deployment("u16")]).encode("utf-16"))
        self.assertEqual([d.deployment_name for d in res.deployments], ["u16"])

    def test_utf8_bom_is_stripped(self):
        res = self.inv(b"\xef\xbb\xbf" + json.dumps([deployment("bom")]).encode("utf-8"))
        self.assertEqual([d.deployment_name for d in res.deployments], ["bom"])

    def test_stdin_input(self):
        raw = json.dumps([deployment("from-stdin")]).encode("utf-8")
        res = azure_scan.parse_inventory(["-"], data(), TODAY, stdin=raw)
        self.assertEqual([d.deployment_name for d in res.deployments], ["from-stdin"])
        self.assertEqual(res.inputs, ["-"])

    def test_stdin_given_twice_is_an_error(self):
        with self.assertRaises(ToolError):
            azure_scan.parse_inventory(["-", "-"], data(), TODAY, stdin=b"[]")

    def test_stdin_through_main_inventory(self):
        from unittest import mock
        raw = io.BytesIO(json.dumps([deployment("cli-stdin")]).encode("utf-8"))
        fake = io.TextIOWrapper(raw)
        out = self.tmp / "out"
        with mock.patch.object(sys, "stdin", fake):
            code, text, _ = cli(azure_scan.main_inventory, ["-", "--today", "2026-12-16", "--out-dir", str(out)])
        self.assertEqual(code, 1)
        self.assertIn("1 deployment record(s)", text)

    def test_id_gives_name_when_element_has_no_name(self):
        el = deployment("from-id")
        del el["name"]
        res = self.inv(json.dumps([el]))
        self.assertEqual(res.deployments[0].deployment_name, "from-id")

    def test_account_flag_fills_missing_id(self):
        el = deployment("noid", with_id=False)
        res = self.inv(json.dumps([el]), account="given-acct")
        self.assertEqual(res.deployments[0].account, "given-acct")
        self.assertIsNone(res.deployments[0].resource_group)

    def test_subscription_id_is_absent_from_every_output(self):
        res = azure_scan.parse_inventory([str(FIX / "inventory" / "az-deployments.json")], data(), TODAY)
        self.assertNotIn(SUB_ID, azure_scan.render_azure_json(res))
        self.assertNotIn(SUB_ID, azure_scan.render_azure_markdown(res))

    def test_empty_array_gives_zero_deployments(self):
        res = self.inv("[]")
        self.assertEqual(res.deployments, [])

    def test_empty_array_through_cli_exits_0(self):
        p = self.tmp / "empty.json"
        p.write_text("[]", encoding="utf-8")
        code, out, _ = cli(azure_scan.main_inventory, [str(p), "--today", "2026-12-16",
                                                       "--out-dir", str(self.tmp / "o")])
        self.assertEqual(code, 0)
        self.assertIn("0 deployment record(s)", out)

    def test_not_json_is_exit_2(self):
        p = self.tmp / "bad.json"
        p.write_text("this is not json", encoding="utf-8")
        code, _, err = cli(azure_scan.main_inventory, [str(p), "--out-dir", str(self.tmp / "o")])
        self.assertEqual(code, 2)
        self.assertIn("not JSON", err)

    def test_json_scalar_is_exit_2(self):
        p = self.tmp / "num.json"
        p.write_text("5", encoding="utf-8")
        code, _, err = cli(azure_scan.main_inventory, [str(p), "--out-dir", str(self.tmp / "o")])
        self.assertEqual(code, 2)
        self.assertIn("array or an object", err)

    def test_missing_file_is_exit_2(self):
        code, _, err = cli(azure_scan.main_inventory, [str(self.tmp / "nope.json"),
                                                       "--out-dir", str(self.tmp / "o")])
        self.assertEqual(code, 2)
        self.assertIn("file not found", err)

    def test_empty_input_is_exit_2(self):
        p = self.tmp / "blank.json"
        p.write_text("   \n", encoding="utf-8")
        code, _, _ = cli(azure_scan.main_inventory, [str(p), "--out-dir", str(self.tmp / "o")])
        self.assertEqual(code, 2)

    def test_fail_within_gate_for_inventory(self):
        fixture = str(FIX / "inventory" / "az-deployments.json")
        out = str(self.tmp / "o")
        code, _, _ = cli(azure_scan.main_inventory, [fixture, "--today", "2026-12-16", "--out-dir", out])
        self.assertEqual(code, 1)  # any retiring deployment, no flag
        code, text, _ = cli(azure_scan.main_inventory, [fixture, "--today", "2026-12-16",
                                                        "--out-dir", out, "--fail-within", "100"])
        self.assertEqual(code, 0)
        self.assertIn("CI gate: 0 deployment(s)", text)
        code, _, _ = cli(azure_scan.main_inventory, [fixture, "--today", "2026-12-16",
                                                     "--out-dir", out, "--fail-within", "119"])
        self.assertEqual(code, 1)

    def test_already_retired_inventory_fails_the_gate(self):
        fixture = str(FIX / "inventory" / "az-deployments.json")
        code, _, _ = cli(azure_scan.main_inventory, [fixture, "--today", "2028-06-01",
                                                     "--out-dir", str(self.tmp / "o"), "--fail-within", "0"])
        self.assertEqual(code, 1)
        res = azure_scan.parse_inventory([fixture], data(), dt.date(2028, 6, 1))
        self.assertEqual(named(res, "chat").status, "already retired")


# ---------------------------------------------------------------- data loader

class DataLoaderTests(TempDirCase):
    def load(self, doc):
        p = self.tmp / "data.json"
        p.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")
        return azure_scan.load_azure_data(p)

    def base(self, **over):
        doc = {"schema_version": 1, "source_url": "https://x", "fetched": "2026-12-16",
               "rules": {}, "footnotes": {}, "models": []}
        doc.update(over)
        return doc

    def test_real_data_file_loads(self):
        d = data()
        self.assertTrue(d.models)
        self.assertIn(("gpt-4o", "2024-05-13", "base"), d.index)

    def test_bad_json_is_tool_error(self):
        with self.assertRaises(ToolError):
            self.load("{ nope")

    def test_top_level_must_be_object(self):
        with self.assertRaises(ToolError):
            self.load("[]")

    def test_missing_models_is_tool_error(self):
        doc = self.base()
        del doc["models"]
        with self.assertRaises(ToolError):
            self.load(doc)

    def test_model_without_name_is_tool_error(self):
        with self.assertRaises(ToolError):
            self.load(self.base(models=[{"name": "", "version": "1", "kind": "base",
                                         "retirement_date": None}]))

    def test_bad_kind_is_tool_error(self):
        with self.assertRaises(ToolError):
            self.load(self.base(models=[{"name": "a", "version": "1", "kind": "weird",
                                         "retirement_date": None}]))

    def test_bad_date_is_tool_error(self):
        with self.assertRaises(ToolError) as cm:
            self.load(self.base(models=[{"name": "a", "version": "1", "kind": "base",
                                         "retirement_date": "2027-02-30"}]))
        self.assertIn("bad date", str(cm.exception))

    def test_footnotes_must_be_object(self):
        with self.assertRaises(ToolError):
            self.load(self.base(footnotes=[]))

    def test_missing_file_is_tool_error(self):
        with self.assertRaises(ToolError):
            azure_scan.load_azure_data(self.tmp / "absent.json")

    def test_version_must_be_string_or_null(self):
        with self.assertRaises(ToolError):
            self.load(self.base(models=[{"name": "a", "version": 1, "kind": "base",
                                         "retirement_date": None}]))


# ---------------------------------------------------------------- CLI and reports

class CliTests(TempDirCase):
    def run_fixture(self, *extra, sub="azd-bicep"):
        out = self.tmp / "out"
        return cli(azure_scan.main_iac, [str(FIX / sub), "--today", "2026-12-16",
                                         "--out-dir", str(out), *extra]), out

    def test_summary_line_and_exit_1_for_retiring_records(self):
        (code, text, _), out = self.run_fixture()
        self.assertEqual(code, 1)
        self.assertRegex(text, r"^\d+ deployment record\(s\) in 1 input\(s\); \d+ retiring")

    def test_fail_within_zero_is_clean_for_far_dates(self):
        (code, text, _), _ = self.run_fixture("--fail-within", "0")
        self.assertEqual(code, 0)
        self.assertIn("CI gate: 0 deployment(s)", text)

    def test_fail_within_reaches_the_near_record(self):
        (code, text, _), _ = self.run_fixture("--fail-within", "29")
        self.assertEqual(code, 1)
        self.assertIn("CI gate: 1 deployment(s)", text)

    def test_already_retired_counts_for_the_gate(self):
        out = self.tmp / "out"
        code, _, _ = cli(azure_scan.main_iac, [str(FIX / "azd-bicep"), "--today", "2028-06-01",
                                               "--out-dir", str(out), "--fail-within", "0"])
        self.assertEqual(code, 1)

    def test_reports_are_written_with_the_documented_shape(self):
        (code, _, _), out = self.run_fixture()
        payload = json.loads((out / "azure-report.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["kind"], "azure")
        self.assertEqual(payload["tool_version"], scan.TOOL_VERSION)
        self.assertEqual(payload["mode"], "iac")
        self.assertEqual(payload["today"], "2026-12-16")
        self.assertEqual(set(payload["summary"]), {
            "deployments", "retiring", "already_retired", "needs_manual_migration",
            "version_not_pinned", "unresolved", "not_listed", "loops", "loop_without_configs",
            "type_unknown_retiring", "earliest_retirement"})
        self.assertEqual(payload["summary"]["earliest_retirement"], "2027-01-14")
        self.assertEqual(payload["data"]["fetched"], "2026-12-20")
        dep = payload["deployments"][0]
        for key in ("source", "file", "line", "resource_group", "account", "deployment_name", "kind",
                    "model_format", "model_name", "model_version", "sku_name", "sku_capacity",
                    "version_upgrade_option", "deployment_type", "match", "retirement_date",
                    "days_left", "status", "replacement", "lifecycle", "section", "notes",
                    "candidates", "upgrade_outlook", "needs_manual_migration"):
            self.assertIn(key, dep)
        md = (out / "azure-report.md").read_text(encoding="utf-8")
        self.assertIn("## Needs manual migration", md)
        self.assertIn("gpt-5.1 (2025-11-13)", md)

    def test_markdown_escapes_pipes_and_backticks_in_names(self):
        write(self.tmp / "src" / "main.bicep", """
resource x 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {
  name: 'a|b`c'
  properties: { model: { format: 'OpenAI', name: 'gpt-4o', version: '2024-05-13' } }
  sku: { name: 'Standard', capacity: 1 }
}
""")
        res = run_iac(self.tmp / "src")
        md = azure_scan.render_azure_markdown(res)
        self.assertIn("a\\|b'c", md)
        self.assertNotIn("a|b`c", md)

    def test_missing_directory_is_exit_2(self):
        code, _, err = cli(azure_scan.main_iac, [str(self.tmp / "nope"), "--out-dir", str(self.tmp / "o")])
        self.assertEqual(code, 2)
        self.assertIn("not a directory", err)

    def test_bad_today_is_exit_2(self):
        code, _, err = cli(azure_scan.main_iac, [str(FIX / "azd-bicep"), "--today", "16/12/2026",
                                                 "--out-dir", str(self.tmp / "o")])
        self.assertEqual(code, 2)
        self.assertIn("--today", err)

    def test_negative_fail_within_is_exit_2(self):
        code, _, _ = cli(azure_scan.main_iac, [str(FIX / "azd-bicep"), "--fail-within", "-1",
                                               "--out-dir", str(self.tmp / "o")])
        self.assertEqual(code, 2)

    def test_bad_data_file_is_exit_2(self):
        bad = self.tmp / "bad.json"
        bad.write_text("{", encoding="utf-8")
        code, _, _ = cli(azure_scan.main_iac, [str(FIX / "azd-bicep"), "--data", str(bad),
                                               "--out-dir", str(self.tmp / "o")])
        self.assertEqual(code, 2)

    def test_unknown_flag_is_exit_2(self):
        code, _, _ = cli(azure_scan.main_iac, [str(FIX / "azd-bicep"), "--bogus"])
        self.assertEqual(code, 2)

    def test_help_is_exit_0(self):
        code, _, _ = cli(azure_scan.main_iac, ["--help"])
        self.assertEqual(code, 0)

    def test_clean_tree_exits_0_without_flag(self):
        write(self.tmp / "src" / "main.bicep", "param p string = 'x'\n")
        code, _, _ = cli(azure_scan.main_iac, [str(self.tmp / "src"), "--out-dir", str(self.tmp / "o")])
        self.assertEqual(code, 0)

    def test_full_fixture_tree_has_no_errors(self):
        res = run_iac(FIX)
        self.assertEqual(res.errors, [])
        self.assertTrue(any(d.file == "azd-bicep/main.bicep" for d in res.deployments))

    def test_notes_file_in_fixture_is_not_scanned(self):
        res = run_iac(FIX / "azd-bicep")
        self.assertEqual(res.files_scanned, 1)



class RedactionIdentifierTests(unittest.TestCase):
    def test_long_letter_identifiers_are_not_masked(self):
        text = "default used: parameter contentUnderstandingDeploymentName is empty or unset"
        self.assertEqual(azure_scan._redact(text), text)

    def test_long_tokens_with_digits_are_still_masked(self):
        secret = "abcdEFGH1234ijklMNOP5678qrstUVWX9012"
        self.assertNotIn(secret, azure_scan._redact(f"key {secret}"))

    def test_sk_keys_and_guids_still_masked(self):
        out = azure_scan._redact("sk-test-FAKEKEY1234567890abcdef 00000000-1111-2222-3333-444444444444")
        self.assertNotIn("FAKEKEY1234567890", out)
        self.assertNotIn("00000000-1111-2222-3333-444444444444", out)

if __name__ == "__main__":
    unittest.main()


def at(result, line, file=None, kind=None):
    """The one record at a line (and file), for tests that check positions."""
    out = [d for d in result.deployments if d.line == line
           and (file is None or d.file == file) and (kind is None or d.kind == kind)]
    if len(out) != 1:
        raise AssertionError(f"expected one record at line {line} ({file}), got {len(out)}: "
                             f"{[(d.kind, d.file, d.line) for d in result.deployments]}")
    return out[0]


def scan_fixture(name, today=TODAY):
    return run_iac(FIX / name, today)


class BicepSyntaxTests(unittest.TestCase):
    """Real Bicep patterns from azure-search-openai-demo, openai-chat-app-quickstart and
    contoso-chat, kept in one fixture file. Each test names the pattern it guards."""

    SRC = FIX / "bicep-syntax" / "infra" / "main.bicep"

    @classmethod
    def setUpClass(cls):
        cls.text = cls.SRC.read_text(encoding="utf-8")
        cls.result = scan_fixture("bicep-syntax")

    def test_real_patterns_parse_without_losing_the_file(self):
        # #disable-next-line, import, type, func, !, .?, ??, =>, decorators, existing, a for-loop
        # resource and a module with an `if` condition all parse; nothing is reported as an error
        f = azure_scan.parse_bicep(self.text)
        self.assertEqual(self.result.errors, [])
        self.assertIn("chatModelName", f.params)
        self.assertIn("visionEndpoint", f.variables)
        self.assertIn("names", f.variables)
        self.assertEqual(len(f.modules), 1)
        self.assertEqual({r.sym for r in f.resources}, {"account", "dep"})

    def test_unknown_statements_are_skipped_not_fatal(self):
        # a stray construct inside a body must not turn the whole file into a ParseError
        src = "param a string = 'x'\nfunc f(x string) string => x\nvar b = a\n"
        f = azure_scan.parse_bicep(src)
        self.assertIn("a", f.params)
        self.assertIn("b", f.variables)

    def test_multi_line_ternary_version_resolves_to_its_default(self):
        # `deploymentVersion: !empty(v)` then `? v` and `: '2024-08-06'` on the next lines; the
        # var object is read through the record that references it (line 28)
        dep = at(self.result, 28, kind="config")
        self.assertEqual(dep.model_name, "gpt-4o")
        self.assertEqual(dep.model_version, "2024-08-06")
        self.assertEqual(dep.match, "retiring")

    def test_default_used_is_recorded_in_notes_resolution(self):
        dep = at(self.result, 28, kind="config")
        self.assertIn("default used: parameter chatModelVersion is empty or unset", dep.notes_resolution)
        self.assertIn("default used: parameter chatModelName is empty or unset", dep.notes_resolution)

    def test_coalesce_and_parenthesised_comparison_resolve(self):
        # `embeddingModelName ?? 'text-embedding-3-large'`, and a parenthesised ternary whose
        # condition compares an empty parameter: '' is not equal to the ada literal, so '1'
        dep = at(self.result, 43, kind="config")
        self.assertEqual(dep.model_name, "text-embedding-3-large")
        self.assertEqual(dep.model_version, "1")
        self.assertIn("default used: parameter embeddingModelName is empty or unset", dep.notes_resolution)

    def test_member_access_on_a_var_object_resolves_recursively(self):
        # `chatGpt.modelName` inside a var list, resolved through the var object
        dep = at(self.result, 28, kind="config")
        self.assertEqual(dep.deployment_name, "gpt-4o")
        self.assertEqual(dep.model_version, "2024-08-06")
        self.assertEqual(dep.sku_name, "GlobalStandard")
        self.assertEqual(dep.sku_capacity, 10)

    def test_module_call_deployments_are_reported(self):
        # the module's params.deployments list is walked with the file's variables
        dep = at(self.result, 43, kind="config")
        self.assertEqual(dep.deployment_name, "embed")
        self.assertEqual(dep.sku_name, "Standard")
        self.assertEqual(dep.sku_capacity, 5)

    def test_loop_resource_is_match_loop_not_unresolved(self):
        dep = at(self.result, 56, kind="resource")
        self.assertEqual(dep.match, "loop")
        self.assertEqual(dep.model_name_expr, "d.model.name")
        self.assertEqual(dep.model_version_expr, "d.model.version")
        self.assertIsNone(dep.upgrade_outlook)
        self.assertEqual(self.result.errors, [])

    def test_summary_counts_loops(self):
        summary = azure_scan.summarise_azure(self.result)
        self.assertEqual(summary["loops"], 1)
        self.assertFalse(summary["loop_without_configs"])


class BicepLoopAloneTests(TempDirCase):
    def test_loop_with_no_config_records_sets_the_warning(self):
        write(self.tmp / "main.bicep",
              "param items array\n"
              "resource dep 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = "
              "[for d in items: {\n  name: d.name\n  properties: { model: { format: 'OpenAI', "
              "name: d.model.name, version: d.model.version } }\n}]\n")
        result = run_iac(self.tmp)
        summary = azure_scan.summarise_azure(result)
        self.assertEqual(summary["loops"], 1)
        self.assertTrue(summary["loop_without_configs"])
        md = azure_scan.render_azure_markdown(result)
        self.assertIn("## Deployment loops", md)
        self.assertIn("Deployment loops: the items they deploy are listed as config records when found.", md)
        self.assertIn("check these loops' inputs by hand", md)
        payload = json.loads(azure_scan.render_azure_json(result))
        self.assertTrue(payload["summary"]["loop_without_configs"])


class BicepUnresolvedEnvTests(TempDirCase):
    def test_param_without_default_and_unset_azd_value_stays_unresolved(self):
        # azd writes ${VAR} with no default when the variable is unset; the expression is shown
        write(self.tmp / "main.bicep",
              "param modelName string\n"
              "resource dep 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {\n"
              "  name: 'd'\n"
              "  properties: { model: { format: 'OpenAI', name: modelName, version: '2024-05-13' } }\n"
              "}\n")
        write(self.tmp / "main.parameters.json",
              json.dumps({"parameters": {"modelName": {"value": "${AZURE_OPENAI_MODEL}"}}}))
        result = run_iac(self.tmp)
        dep = named(result, "d", kind="resource")
        self.assertEqual(dep.match, "unresolved")
        self.assertEqual(dep.model_name_expr, "${AZURE_OPENAI_MODEL}")


class HclFollowUpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = scan_fixture("hcl-modules")

    def test_module_map_with_quoted_keys_is_a_config(self):
        # examples/azureopenai-public-endpoint/main.tf: deployment = { "gpt-35-turbo" = {...} }
        dep = at(self.result, 6, file="main.tf", kind="config")
        self.assertEqual(dep.deployment_name, "gpt-35-turbo")
        self.assertEqual(dep.model_name, "gpt-35-turbo")
        self.assertEqual(dep.model_version, "0301")
        self.assertEqual(dep.sku_name, "Standard")  # scale_type is an SKU key
        self.assertEqual(dep.match, "not-listed")

    def test_for_expression_is_opaque_and_outputs_file_parses(self):
        # outputs.tf (terraform-azurerm-openai): { for k, v in x : k => v } and [for d in x : d]
        self.assertEqual(self.result.errors, [])
        self.assertFalse([d for d in self.result.deployments if d.file == "outputs.tf"])


class YamlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = scan_fixture("yaml-config")

    def test_contoso_shaped_ai_yaml_gives_three_version_not_pinned_configs(self):
        # contoso-chat/infra/ai.yaml: three deployments; the commented-out block is ignored
        recs = [d for d in self.result.deployments if d.file == "infra/ai.yaml"]
        self.assertEqual(len(recs), 3)
        self.assertEqual({d.match for d in recs}, {"version-not-pinned"})
        by_name = {d.deployment_name: d for d in recs}
        self.assertEqual(by_name["gpt-4o-mini"].sku_capacity, 30)
        self.assertEqual(by_name["gpt-4"].model_name, "gpt-4o")
        self.assertEqual(by_name["gpt-4"].sku_name, "GlobalStandard")
        self.assertNotIn("gpt-4-evals", by_name)

    def test_github_workflow_with_plain_model_string_gives_nothing(self):
        # a workflow `model: gpt-4o` is not a deployment config; the file is still read
        skipped = [x.get("file") for x in self.result.skipped]
        self.assertNotIn(".github/workflows/ci.yml", skipped)
        self.assertEqual([d for d in self.result.deployments if d.file.endswith("ci.yml")], [])

    def test_opaque_yaml_constructs_never_raise(self):
        # anchors, aliases, tags, block scalars and multi-line flow collections are kept as text
        src = ("a: &x 1\nb: *x\nc: |\n  some text\n  more\nd: !!str 3\n"
               "e: [one,\n  two]\nf: {x: 1,\n  y: 2}\ng: plain\n")
        node = azure_scan.parse_yaml(src)
        self.assertEqual(node.kind, "arr")
        flat = {k: v for item in node.items for k, v, _ in (item.members or [])}
        self.assertEqual(flat["g"].value, "plain")
        self.assertEqual(flat["c"].kind, "expr")
        self.assertEqual(flat["d"].kind, "expr")

    def test_yaml_never_raises_on_bad_input(self):
        for src in ("", "- - -\n:", "key: 'unterminated\n", "\t\tx: y\n"):
            with self.subTest(src=src):
                azure_scan.parse_yaml(src)


class JsonLineTests(unittest.TestCase):
    def test_line_numbers_are_recorded_for_objects(self):
        text = (FIX / "json-lines" / "settings.json").read_text(encoding="utf-8")
        root = azure_scan.json_node_with_lines(text)
        self.assertEqual(root.line, 1)
        config = dict((k, (v, ln)) for k, v, ln in root.members)["config"]
        self.assertEqual(config[0].line, 3)
        model = dict((k, (v, ln)) for k, v, ln in config[0].members)["model"]
        self.assertEqual(model[0].line, 4)
        self.assertEqual(model[1], 4)

    def test_record_line_comes_from_the_json_scanner(self):
        # an ARM template: the resource object starts on line 9 of arm-expressions/main.json
        result = run_iac(FIX / "arm-expressions")
        dep = named(result, "not-pinned", kind="resource")
        self.assertEqual(dep.line, 9)

    def test_plain_json_settings_file_gives_no_deployment_record(self):
        # a plain JSON file is not a deployment source; the code scanner reports model IDs in it
        result = scan_fixture("json-lines")
        self.assertEqual([d for d in result.deployments if d.file == "settings.json"], [])

    def test_escaped_keys_and_strings_decode_like_json(self):
        text = '{"a\\"b": "x\\u00e9", "n": [1, 2.5, true, null]}'
        root = azure_scan.json_node_with_lines(text)
        self.assertEqual(root.members[0][0], 'a"b')
        self.assertEqual(root.members[0][1].value, "xé")
        self.assertEqual(json.loads(text), {'a"b': "xé", "n": [1, 2.5, True, None]})


class ConditionalConfigTests(unittest.TestCase):
    """Configs inside function arguments and ternary branches (search-demo openAiDeployments),
    and the rule that a flat var read member by member is not reported twice."""

    @classmethod
    def setUpClass(cls):
        cls.result = scan_fixture("bicep-conditions")

    def test_config_in_a_concat_argument_is_found(self):
        # the first argument of concat(...) is a literal array; its object is a config
        dep = at(self.result, 9, kind="config")
        self.assertEqual(dep.deployment_name, "gpt-4o-mini")
        self.assertEqual(dep.model_version, "2024-07-18")

    def test_config_in_the_true_branch_gets_deployed_only_when(self):
        dep = at(self.result, 11, kind="config")
        self.assertEqual(dep.deployment_name, "inTrue")
        self.assertEqual(dep.notes_resolution, ["deployed only when: useA"])

    def test_config_in_the_false_branch_gets_deployed_only_when_not(self):
        dep = at(self.result, 13, kind="config")
        self.assertEqual(dep.deployment_name, "inFalse")
        self.assertEqual(dep.notes_resolution, ["deployed only when not: useB"])

    def test_nested_ternary_gets_one_note_per_enclosing_condition(self):
        dep = at(self.result, 15, kind="config")
        self.assertEqual(dep.deployment_name, "nestedInner")
        self.assertEqual(dep.notes_resolution,
                         ["deployed only when: useA", "deployed only when not: useB"])

    def test_if_value_is_marked_conditional(self):
        dep = at(self.result, 6, kind="config")
        self.assertEqual(dep.deployment_name, "ifval")
        self.assertEqual(dep.notes_resolution, ["conditional: useA"])

    def test_concat_is_a_call_node_with_parsed_arguments(self):
        f = azure_scan.parse_bicep((FIX / "bicep-conditions" / "main.bicep").read_text(encoding="utf-8"))
        deps = f.variables["deps"]
        self.assertEqual(deps.kind, "call")
        self.assertEqual(len(deps.items), 4)

    def test_var_read_member_by_member_is_not_reported_itself(self):
        # `shared` (line 5) is read as shared.modelName by the concat argument: its values come
        # through the referencing record (line 9), so there is no record at line 5
        self.assertEqual([d for d in self.result.deployments if d.line == 5], [])
        self.assertEqual(sum(1 for d in self.result.deployments if d.model_name == "gpt-4o-mini"), 1)

    def test_unreferenced_flat_var_is_still_reported(self):
        dep = at(self.result, 4, kind="config")
        self.assertEqual(dep.model_name, "gpt-4o")
        self.assertEqual(dep.model_version, "2024-05-13")

    def test_terraform_local_read_by_member_is_not_reported_unused_is_reported(self):
        result = scan_fixture("terraform-locals")
        self.assertEqual([d for d in result.deployments if d.line == 2], [])  # locals.shared
        self.assertEqual(at(result, 3, file="main.tf", kind="config").model_name, "gpt-4o")
        item = at(result, 5, file="main.tf", kind="config")
        self.assertEqual(item.model_name, "gpt-4o-mini")  # through the referencing item

    def test_condition_text_is_one_line_and_at_most_80_characters(self):
        self.assertEqual(azure_scan._short("a\n   b"), "a b")
        self.assertEqual(len(azure_scan._short("x" * 200)), 80)


class Round3Tests(unittest.TestCase):
    """Outlook text for Standard without a listed replacement, ARM copy loops and if()
    defaults, HCL function-call arguments, and the Markdown Notes column and loop section."""

    def test_standard_without_replacement_uses_the_no_replacement_text(self):
        self.assertEqual(azure_scan.upgrade_outlook("standard", None, None),
                         "Standard: Microsoft upgrades Standard types automatically at retirement, but "
                         "its schedule names no replacement for this version yet. Re-check the schedule "
                         "before the date and test whatever it names.")

    def test_standard_with_a_listed_replacement_keeps_the_existing_text(self):
        self.assertEqual(azure_scan.upgrade_outlook("standard", None, "gpt-5"), azure_scan.OUTLOOK_STANDARD)

    def test_no_autoupgrade_still_wins_over_the_replacement_rule(self):
        self.assertEqual(azure_scan.upgrade_outlook("standard", "NoAutoUpgrade", None),
                         azure_scan.OUTLOOK_NOAUTO)

    def test_arm_copy_index_value_is_a_loop_with_a_line(self):
        result = run_iac(FIX / "arm-copy")
        loops = [d for d in result.deployments if d.match == "loop"]
        self.assertEqual(len(loops), 1)
        self.assertEqual(loops[0].model_name_expr, "[parameters('deployments')[copyIndex()].model.name]")
        self.assertEqual(loops[0].line, 8)  # the resource object's line, not null
        self.assertIsNone(loops[0].upgrade_outlook)

    def test_arm_if_not_empty_form_uses_the_default_with_a_note(self):
        result = run_iac(FIX / "arm-expressions")
        dep = named(result, "not-pinned", kind="resource")
        self.assertEqual(dep.model_version, "2024-05-13")
        self.assertEqual(dep.model_name, "gpt-4o")
        self.assertEqual(dep.notes_resolution, ["default used: parameter modelVersion is empty or unset"])

    def test_arm_if_empty_form_uses_the_literal_when_the_parameter_is_empty(self):
        result = run_iac(FIX / "arm-expressions")
        dep = named(result, "empty-first", kind="resource")
        self.assertEqual(dep.model_version, "2024-08-06")
        self.assertEqual(dep.notes_resolution, ["default used: parameter modelVersion is empty or unset"])

    def test_hcl_function_call_arguments_are_walked(self):
        # merge({...}, {}) and tolist(flatten([[{...}]])) keep their configs
        result = run_iac(FIX / "terraform-calls")
        a = at(result, 4, file="main.tf", kind="config")
        self.assertEqual((a.deployment_name, a.model_name, a.sku_name), ("a", "gpt-4o", "Standard"))
        b = at(result, 18, file="main.tf", kind="config")
        self.assertEqual((b.deployment_name, b.model_name, b.model_version), ("b", "gpt-4o-mini", "2024-07-18"))

    def test_for_expression_object_inside_a_call_is_opaque_not_an_error(self):
        # terraform-azurerm-openai/main.tf: merge({ for k, v in x : k => v }, {...})
        result = run_iac(FIX / "terraform-calls")
        self.assertEqual(result.errors, [])
        self.assertEqual(len([d for d in result.deployments if d.kind == "config"]), 2)

    def test_markdown_has_a_notes_column_with_the_conditions(self):
        md = azure_scan.render_azure_markdown(scan_fixture("bicep-conditions"))
        self.assertIn("| Notes |", md)
        self.assertIn("deployed only when not: useB", md)

    def test_loop_sentence_only_when_there_are_loops(self):
        without = azure_scan.render_azure_markdown(scan_fixture("bicep-conditions"))
        self.assertNotIn("Deployment loops: the items they deploy", without)
        section = without.split("## Deployment loops", 1)[1].split("##", 1)[0]
        self.assertIn("None.", section)
        with_loop = azure_scan.render_azure_markdown(run_iac(FIX / "arm-copy"))
        self.assertIn("Deployment loops: the items they deploy are listed as config records when found.",
                      with_loop)


class ReviewFindingsTests(TempDirCase):
    """Adversarial review of azure_scan.py: exit codes, deep input, superscript digits,
    fine-tuned matching, subscription ids in output, unknown deployment type, plain JSON,
    inventory wrappers and numeric versions. Each test names its review case."""

    # 1. exit codes: an unread file must not pass a CI gate

    def _main(self, argv):
        return cli(azure_scan.main_iac, argv + ["--data", str(DATA), "--today", "2026-12-16",
                                                 "--out-dir", str(self.tmp / "out")])

    def test_unterminated_string_gives_exit_2_and_says_how_many_files_were_not_read(self):
        # review case unterminated_bicep_string: the file is not read, so the gate must not pass
        write(self.tmp / "src" / "main.bicep", "var x = 'abc\n")
        code, out, _ = self._main([str(self.tmp / "src")])
        self.assertEqual(code, 2)
        self.assertIn("1 file(s) could not be read.", out)

    def test_unterminated_heredoc_gives_exit_2(self):
        # review case unterminated_hcl_heredoc
        write(self.tmp / "src" / "main.tf", "locals { x = <<EOT\nabc\n")
        self.assertEqual(self._main([str(self.tmp / "src")])[0], 2)

    def test_a_gated_finding_still_exits_1_even_with_an_unread_file(self):
        write(self.tmp / "src" / "main.bicep", "var x = 'abc\n")
        write(self.tmp / "src" / "ok.bicep", "resource d 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {\n"
              "  name: 'c'\n  properties: { model: { format: 'OpenAI', name: 'gpt-4o', version: '2024-05-13' } }\n"
              "  sku: { name: 'Standard', capacity: 1 }\n}\n")
        self.assertEqual(self._main([str(self.tmp / "src")])[0], 1)

    def test_clean_scan_exits_0(self):
        write(self.tmp / "src" / "main.bicep", "param p string = 'x'\n")
        self.assertEqual(self._main([str(self.tmp / "src")])[0], 0)

    # 2. deep nesting: an error and a message, never a traceback

    def test_deep_nesting_in_hcl_is_a_per_file_error(self):
        # review case deep_hcl
        write(self.tmp / "src" / "main.tf", "locals { x = " + "[" * 5000 + "1" + "]" * 5000 + " }\n")
        code, out, err = self._main([str(self.tmp / "src")])
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", out + err)

    def test_deep_nesting_in_inventory_is_exit_2_with_one_line(self):
        # review case inv_deep_nesting
        path = self.tmp / "deep.json"
        path.write_text("[" * 200000, encoding="utf-8")
        code, out, err = cli(azure_scan.main_inventory, [str(path), "--data", str(DATA),
                                                          "--today", "2026-12-16",
                                                          "--out-dir", str(self.tmp / "out")])
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", err)
        self.assertIn("nests too deeply", err)

    def test_unexpected_failure_is_one_line_and_exit_2(self):
        from unittest import mock
        with mock.patch.object(azure_scan, "scan_iac", side_effect=RuntimeError("boom")):
            code, out, err = self._main([str(self.tmp)])
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", err)
        self.assertEqual(len(err.strip().splitlines()), 1)

    # 3. superscript digits

    def test_superscript_capacity_is_not_an_integer(self):
        # review case inv_capacity_superscript: str.isdigit() accepts "²" and int() fails
        self.assertIsNone(azure_scan._as_int("²"))
        self.assertEqual(azure_scan._as_int("10"), 10)
        path = self.tmp / "a.json"
        path.write_text(json.dumps([{"id": "/subscriptions/x/resourceGroups/rg/providers/"
                                     "Microsoft.CognitiveServices/accounts/a/deployments/chat",
                                     "name": "chat", "sku": {"name": "Standard", "capacity": "²"},
                                     "properties": {"model": {"format": "OpenAI", "name": "gpt-4o",
                                                              "version": "2024-05-13"}}}]),
                        encoding="utf-8")
        res = azure_scan.parse_inventory([str(path)], data(), TODAY)
        self.assertEqual(len(res.deployments), 1)
        self.assertIsNone(res.deployments[0].sku_capacity)

    # 4. fine-tuned rows: exact version only

    def _ft(self, model_name, version):
        lines = ["resource ft 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {",
                 "  name: 'chat'",
                 f"  properties: {{ model: {{ format: 'OpenAI', name: '{model_name}'"]
        if version is not None:
            lines[-1] += f", version: '{version}'"
        lines[-1] += " } }"
        lines += ["  sku: { name: 'Standard', capacity: 1 }", "}"]
        write(self.tmp / "main.bicep", "\n".join(lines) + "\n")
        return named(run_iac(self.tmp), "chat", kind="resource")

    def test_fine_tuned_unknown_base_version_is_not_matched_to_another_version(self):
        # review case ft_name_with_ft_version_unknown_base: 2024-11-20 is not in the schedule
        dep = self._ft("gpt-4o.ft-abc", "2024-11-20")
        self.assertEqual(dep.match, "not-listed")
        self.assertEqual(dep.notes_resolution,
                         ["fine-tuned model; this base version is not in Microsoft's fine-tuned schedule"])

    def test_fine_tuned_wrong_version_is_not_matched_to_another_version(self):
        # review case ft_name_with_ft_wrong_version
        dep = self._ft("gpt-4o.ft-abc", "2099-01-01")
        self.assertEqual(dep.match, "not-listed")
        self.assertIn("this base version is not in Microsoft's fine-tuned schedule",
                      dep.notes_resolution[0])

    def test_fine_tuned_missing_version_lists_the_fine_tuned_candidates(self):
        dep = self._ft("gpt-4o.ft-abc", None)
        self.assertEqual(dep.match, "version-not-pinned")
        self.assertEqual([c["version"] for c in dep.candidates], ["2024-08-06"])

    def test_fine_tuned_exact_version_still_matches(self):
        dep = self._ft("gpt-4o.ft-abc", "2024-08-06")
        self.assertEqual(dep.match, "fine-tuned")

    # 5. subscription ids and GUIDs never reach the reports

    GUID = "00000000-1111-2222-3333-444444444444"

    def test_no_guid_reaches_either_report(self):
        # review cases leak_bicep_name_resourceid, leak_unresolved_expr, leak_hcl_error_token
        src = self.tmp / "src"
        write(src / "name.bicep",
              "resource d 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {\n"
              "  name: '/subscriptions/" + self.GUID + "/resourceGroups/rg/providers/Microsoft.CognitiveServices/accounts/a/deployments/chat'\n"
              "  properties: { model: { format: 'OpenAI', name: 'gpt-4o', version: '2024-05-13' } }\n}\n")
        write(src / "expr.bicep",
              "param v string = '" + self.GUID + "'\n"
              "resource e 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {\n  name: 'chat2'\n"
              "  properties: { model: { format: 'OpenAI', name: 'gpt-4o', version: concat('/subscriptions/" + self.GUID + "', 'x') } }\n}\n")
        write(src / "err.tf", "locals {\n  x = {\n    a = 1\n    \"/subscriptions/" + self.GUID + "/rg\"\n  }\n}\n")
        out = self.tmp / "out"
        code, stdout, stderr = cli(azure_scan.main_iac, [str(src), "--data", str(DATA),
                                                          "--today", "2026-12-16", "--out-dir", str(out)])
        for name in ("azure-report.json", "azure-report.md"):
            text = (out / name).read_text(encoding="utf-8")
            self.assertNotIn(self.GUID, text, name)
        self.assertNotIn(self.GUID, stdout + stderr)
        text = (out / "azure-report.json").read_text(encoding="utf-8")
        self.assertIn("/subscriptions/<redacted>", text)

    def test_redaction_rules(self):
        self.assertEqual(azure_scan._redact("/subscriptions/abc-1/resourceGroups/x"),
                         "/subscriptions/<redacted>/resourceGroups/x")
        self.assertEqual(azure_scan._redact("id " + self.GUID + " end"), "id <guid> end")
        self.assertEqual(azure_scan._redact("'/subscriptions/" + self.GUID + "'"), "'/subscriptions/<redacted>'")

    # 6. unknown deployment type: flagged, not counted as manual migration

    def _fixture_record(self, rel):
        return named(run_iac(FIX / "sku-unknown" / rel), "c", kind="resource")

    def test_unknown_sku_from_parameter_without_default_is_type_unknown(self):
        # review case sku_from_param_no_default
        dep = self._fixture_record("no-default")
        self.assertIsNone(dep.sku_name)
        self.assertEqual(dep.deployment_type, "unknown")
        self.assertEqual(dep.match, "retiring")
        self.assertTrue(dep.type_unknown)
        self.assertFalse(dep.needs_manual_migration)

    def test_unknown_sku_from_module_parameter_is_type_unknown(self):
        # review case sku_from_module_param
        dep = self._fixture_record("module")
        self.assertTrue(dep.type_unknown)
        self.assertFalse(dep.needs_manual_migration)

    def test_interpolated_sku_with_an_unresolved_part_is_type_unknown(self):
        # review case sku_concat_var, unresolved form
        dep = self._fixture_record("interp-unresolved")
        self.assertTrue(dep.type_unknown)
        self.assertFalse(dep.needs_manual_migration)

    def test_interpolated_sku_with_literal_parts_resolves(self):
        # review case sku_concat_var: '${kind}Managed' with kind = 'Provisioned'
        dep = self._fixture_record("interp-resolved")
        self.assertEqual(dep.sku_name, "ProvisionedManaged")
        self.assertEqual(dep.deployment_type, "provisioned")
        self.assertFalse(dep.type_unknown)
        self.assertTrue(dep.needs_manual_migration)

    def test_summary_and_markdown_list_type_unknown_records(self):
        res = run_iac(FIX / "sku-unknown" / "no-default")
        self.assertEqual(azure_scan.summarise_azure(res)["type_unknown_retiring"], 1)
        md = azure_scan.render_azure_markdown(res)
        section = md.split("## Deployment type unknown (check whether Provisioned)", 1)[1].split("##", 1)[0]
        self.assertIn("| c |", section)
        self.assertIn("## Needs manual migration", md)
        self.assertLess(md.index("## Needs manual migration"),
                        md.index("## Deployment type unknown (check whether Provisioned)"))

    # 7. plain JSON gives no deployment records

    def test_plain_json_files_give_no_deployment_records(self):
        # review cases fp_package_json, fp_settings_json, fp_tf_json_plain
        res = run_iac(FIX / "plain-json")
        self.assertEqual(res.deployments, [])
        self.assertEqual(res.errors, [])

    # 8. inventory: wrappers inside arrays

    def test_value_wrapper_inside_an_array_of_pages_is_unwrapped(self):
        # review case inv_nested_value_in_array
        res = azure_scan.parse_inventory([str(FIX / "inventory-nested" / "az-pages.json")], data(), TODAY)
        self.assertEqual([d.deployment_name for d in res.deployments], ["chat"])

    # 11. numeric versions

    def test_integral_float_version_renders_as_an_integer(self):
        # review case arm_version_float: 1.0 is "1"; 2.5 stays as written
        res = run_iac(FIX / "arm-float")
        self.assertEqual(named(res, "whole", kind="resource").model_version, "1")
        self.assertEqual(named(res, "frac", kind="resource").model_version, "2.5")

    def test_version_text_helper(self):
        self.assertEqual(azure_scan._version_text(1.0), "1")
        self.assertEqual(azure_scan._version_text(2.5), "2.5")
        self.assertEqual(azure_scan._version_text("2024-05-13"), "2024-05-13")
        self.assertIsNone(azure_scan._version_text(None))


class ReportPathTests(TempDirCase):
    def test_long_file_names_stay_readable_and_guids_are_removed(self):
        # secret masking must not hide a long file name; GUIDs in paths are still removed
        guid = "00000000-1111-2222-3333-444444444444"
        write(self.tmp / "src" / "examples" / "azureopenai-private-endpoints" / "main.bicep",
              "resource d 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {\n"
              "  name: 'chat'\n"
              "  properties: { model: { format: 'OpenAI', name: 'text-embedding-ada-002', version: '2' } }\n"
              "  sku: { name: 'Standard', capacity: 1 }\n}\n")
        out = self.tmp / "out"
        res = azure_scan.scan_iac(self.tmp / "src", data(), TODAY, out_dir=out)
        azure_scan._write_reports(res, out)
        md = (out / "azure-report.md").read_text(encoding="utf-8")
        js = (out / "azure-report.json").read_text(encoding="utf-8")
        for text in (md, js):
            self.assertIn("examples/azureopenai-private-endpoints/main.bicep", text)
        self.assertNotIn("****", md)  # the header's data-source URL stays readable too
        self.assertNotIn(guid, md + js)
