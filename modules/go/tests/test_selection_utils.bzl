# Unless explicitly stated otherwise all files in this repository are licensed under
# the Apache 2.0 License.
#
# This product includes software developed at Datadog
# (https://www.datadoghq.com/) Copyright 2025-Present Datadog, Inc.

"""Unit tests for Go-specific selection and macro helper functions."""

load("@bazel_skylib//lib:unittest.bzl", "analysistest", "asserts", "unittest")
load("@datadog-rules-test-optimization//tools/core:topt_selection_utils.bzl", "summarize_module_groups")
load(
    "@datadog-rules-test-optimization-go//:topt_go_infer.bzl",
    "go_runtime_module_identifiers_for_tests",
    "select_module_group_name_for_tests",
)
load(
    "@datadog-rules-test-optimization-go//:topt_go_test.bzl",
    "build_module_labels_for_tests",
    "normalize_user_data_for_tests",
    "resolve_topt_service_key_for_tests",
    "service_mapping_entries_for_tests",
)
load(
    "@datadog-rules-test-optimization-go//tests:example_stub_repo.bzl",
    "render_stub_build_for_tests",
)

def _service_mapping_entries_filters_non_service_test(ctx):
    """Validate filtering of non-service entries in aggregator mappings."""
    env = unittest.begin(ctx)
    entries = service_mapping_entries_for_tests({
        "go_service": {"repo_name": "repo_go"},
        "ruby_service": {"repo_name": "repo_ruby"},
        "_meta": {"note": "non-service metadata"},
    })
    asserts.equals(env, 2, len(entries))
    asserts.equals(env, "repo_go", entries["go_service"]["repo_name"])
    asserts.equals(env, "repo_ruby", entries["ruby_service"]["repo_name"])
    return unittest.end(env)

def _resolve_topt_service_key_prefers_exact_then_sanitized_test(ctx):
    """Validate service key resolution precedence (exact before sanitized)."""
    env = unittest.begin(ctx)
    entries = {
        "go_service": {"repo_name": "repo_go"},
        "go_service_2": {"repo_name": "repo_go_2"},
    }

    # Exact keys are stable and should win when provided explicitly.
    asserts.equals(env, "go_service_2", resolve_topt_service_key_for_tests(entries, "go_service_2"))

    # Raw service names can still resolve through sanitization.
    asserts.equals(env, "go_service", resolve_topt_service_key_for_tests(entries, "go-service"))
    return unittest.end(env)

def _select_module_group_name_test(ctx):
    """Validate module-group selection helper and override behavior."""
    env = unittest.begin(ctx)
    asserts.equals(env, "0 total; sample: <none>", summarize_module_groups([]))
    asserts.equals(env, "2 total; sample: a, b", summarize_module_groups(["b", "a"]))
    names = ["module_" + ("000" + str(index))[-4:] + "_" + "x" * 1000 for index in range(1000)]
    summary = summarize_module_groups(names)
    asserts.true(env, summary.startswith("1000 total; sample: module_0000_"))
    asserts.true(env, summary.endswith(", ..."))
    asserts.true(env, "module_0004_" in summary)
    asserts.false(env, "module_0005_" in summary)
    asserts.true(env, len(summary) < 700)
    asserts.equals(env, summary, summarize_module_groups(names[::-1]))
    groups = [
        "module_github_com_example_mod_pkg",
        "module_custom_override",
    ]
    asserts.equals(
        env,
        "module_github_com_example_mod_pkg",
        select_module_group_name_for_tests(
            "github.com/example/mod/pkg",
            groups,
            True,
        ),
    )
    asserts.equals(
        env,
        "module_custom_override",
        select_module_group_name_for_tests(
            "github.com/example/mod/pkg",
            groups,
            True,
            "custom_override",
        ),
    )
    asserts.equals(
        env,
        "",
        select_module_group_name_for_tests(
            "github.com/example/mod/pkg",
            groups,
            False,
        ),
    )
    asserts.equals(
        env,
        "",
        select_module_group_name_for_tests(
            "github.com/example/other",
            groups,
            True,
        ),
    )
    return unittest.end(env)

def _go_runtime_module_identifiers_test(ctx):
    """Match the module names emitted by Go's test runtime."""
    env = unittest.begin(ctx)
    asserts.equals(
        env,
        [
            "domains/example/go_default_test%2etopt__raw_go_test",
            "domains/example/go_default_test%2etopt__raw_go_test_test",
        ],
        go_runtime_module_identifiers_for_tests(
            "domains/example/go_default_test.topt__raw_go_test",
        ),
    )
    asserts.equals(
        env,
        ["example.com/pkg", "example.com/pkg_test"],
        go_runtime_module_identifiers_for_tests("example.com/pkg"),
    )

    # Bazel accepts non-ASCII target names; Go escapes each UTF-8 byte.
    asserts.equals(
        env,
        ["pkg/%c3%a9__raw_go_test", "pkg/%c3%a9__raw_go_test_test"],
        go_runtime_module_identifiers_for_tests("pkg/é__raw_go_test"),
    )
    asserts.equals(
        env,
        ["a.b/%25%22c%2ed", "a.b/%25%22c%2ed_test"],
        go_runtime_module_identifiers_for_tests("a.b/%\"c.d"),
    )
    return unittest.end(env)

def _normalize_user_data_handles_none_test(ctx):
    """Validate macro `data` normalization for None/list/tuple/string input."""
    env = unittest.begin(ctx)
    asserts.equals(env, [], normalize_user_data_for_tests(None))
    asserts.equals(env, [":a", ":b"], normalize_user_data_for_tests([":a", ":b"]))
    asserts.equals(env, [":x", ":y"], normalize_user_data_for_tests((":x", ":y")))
    asserts.equals(env, [":single"], normalize_user_data_for_tests(":single"))
    return unittest.end(env)

def _build_module_labels_valid_test(ctx):
    """Validate module label expansion for valid input shapes."""
    env = unittest.begin(ctx)
    asserts.equals(env, [], build_module_labels_for_tests("repo_name", None))
    asserts.equals(env, [], build_module_labels_for_tests("repo_name", []))
    asserts.equals(
        env,
        [
            "@repo_name//:module_mod_a",
            "@repo_name//:module_mod_b",
        ],
        build_module_labels_for_tests("repo_name", ["mod_a", "mod_b"]),
    )
    return unittest.end(env)

def _go_stub_includes_manifest_in_files_test(ctx):
    """Ensure companion stub test_optimization_files includes manifest."""
    env = unittest.begin(ctx)
    settings = ".testoptimization/cache/http/settings.json"
    manifest = ".testoptimization/manifest.txt"
    known_tests = ".testoptimization/cache/http/known_tests.json"
    test_management = ".testoptimization/cache/http/test_management.json"
    context = ".testoptimization/context.json"
    telemetry_facts = ".testoptimization/telemetry_facts.json"

    content = render_stub_build_for_tests(
        settings,
        manifest,
        known_tests,
        test_management,
        context,
        telemetry_facts,
    )
    filegroup_start = content.find('name = "test_optimization_files"')
    context_group_start = content.find('name = "test_optimization_context"')
    asserts.true(env, filegroup_start >= 0)
    asserts.true(env, context_group_start > filegroup_start)
    filegroup_block = content[filegroup_start:context_group_start]
    asserts.true(env, settings in filegroup_block)
    asserts.true(env, manifest in filegroup_block)
    asserts.true(env, known_tests in filegroup_block)
    asserts.true(env, test_management in filegroup_block)
    return unittest.end(env)

def _build_module_labels_invalid_shape_target_impl(_ctx):
    build_module_labels_for_tests("repo_name", "mod_a")
    return []

def _build_module_labels_invalid_entry_target_impl(_ctx):
    build_module_labels_for_tests("repo_name", ["mod_a", 7])
    return []

def _build_module_labels_empty_entry_target_impl(_ctx):
    build_module_labels_for_tests("repo_name", [""])
    return []

def _build_module_labels_unsanitized_entry_target_impl(_ctx):
    build_module_labels_for_tests("repo_name", ["mod-a"])
    return []

def _normalize_user_data_invalid_type_target_impl(_ctx):
    normalize_user_data_for_tests({"bad": "shape"})
    return []

build_module_labels_invalid_shape_target_rule = rule(
    implementation = _build_module_labels_invalid_shape_target_impl,
)

build_module_labels_invalid_entry_target_rule = rule(
    implementation = _build_module_labels_invalid_entry_target_impl,
)

build_module_labels_empty_entry_target_rule = rule(
    implementation = _build_module_labels_empty_entry_target_impl,
)

build_module_labels_unsanitized_entry_target_rule = rule(
    implementation = _build_module_labels_unsanitized_entry_target_impl,
)

normalize_user_data_invalid_type_target_rule = rule(
    implementation = _normalize_user_data_invalid_type_target_impl,
)

def _build_module_labels_invalid_shape_failure_test_impl(ctx):
    """Assert malformed labels container fails with direct guidance."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "topt_data['labels'] must be a list or tuple")
    return analysistest.end(env)

def _build_module_labels_invalid_entry_failure_test_impl(ctx):
    """Assert malformed labels entries fail with direct guidance."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "topt_data['labels'] entries must be strings")
    return analysistest.end(env)

def _build_module_labels_empty_entry_failure_test_impl(ctx):
    """Assert empty label entries fail with explicit guidance."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "topt_data['labels'] entries must be non-empty")
    return analysistest.end(env)

def _build_module_labels_unsanitized_entry_failure_test_impl(ctx):
    """Assert unsanitized label entries fail with explicit guidance."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "topt_data['labels'] entries must be sanitized")
    return analysistest.end(env)

def _normalize_user_data_invalid_type_failure_test_impl(ctx):
    """Assert unsupported `data` containers fail with direct guidance."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "normalize_user_data: expected None, string, list, tuple, or select")
    return analysistest.end(env)

service_mapping_entries_filters_non_service_test = unittest.make(_service_mapping_entries_filters_non_service_test)
resolve_topt_service_key_prefers_exact_then_sanitized_test = unittest.make(_resolve_topt_service_key_prefers_exact_then_sanitized_test)
select_module_group_name_test = unittest.make(_select_module_group_name_test)
go_runtime_module_identifiers_test = unittest.make(_go_runtime_module_identifiers_test)
normalize_user_data_handles_none_test = unittest.make(_normalize_user_data_handles_none_test)
build_module_labels_valid_test = unittest.make(_build_module_labels_valid_test)
go_stub_includes_manifest_in_files_test = unittest.make(_go_stub_includes_manifest_in_files_test)
build_module_labels_invalid_shape_failure_test = analysistest.make(
    _build_module_labels_invalid_shape_failure_test_impl,
    expect_failure = True,
)
build_module_labels_invalid_entry_failure_test = analysistest.make(
    _build_module_labels_invalid_entry_failure_test_impl,
    expect_failure = True,
)
build_module_labels_empty_entry_failure_test = analysistest.make(
    _build_module_labels_empty_entry_failure_test_impl,
    expect_failure = True,
)
build_module_labels_unsanitized_entry_failure_test = analysistest.make(
    _build_module_labels_unsanitized_entry_failure_test_impl,
    expect_failure = True,
)
normalize_user_data_invalid_type_failure_test = analysistest.make(
    _normalize_user_data_invalid_type_failure_test_impl,
    expect_failure = True,
)
