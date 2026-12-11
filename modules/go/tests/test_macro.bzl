# Unless explicitly stated otherwise all files in this repository are licensed under
# the Apache 2.0 License.
#
# This product includes software developed at Datadog
# (https://www.datadoghq.com/) Copyright 2025-Present Datadog, Inc.

"""Analysis tests for dd_topt_go_test macro wiring.

Maintainer goals covered here:
- Guard the macro contract for `data`/`env` wiring.
- Verify default vs custom `rundir` behavior.
- Verify multi-service key resolution (including sanitized keys).
- Keep service-resolution failure messages actionable for users.

Why this harness exists:
`dd_topt_go_test` defaults to rules_go's `go_test`, but these tests override it
with a lightweight fake executable rule so we can capture what the macro
forwards at analysis time without compiling Go code.
"""

load("@bazel_skylib//lib:unittest.bzl", "analysistest", "asserts", "loadingtest", "unittest")
load(
    "@datadog-rules-test-optimization-go//:topt_go_ddtest.bzl",
    "MINI_TESTOPT",
    "ddtest_go_test",
    "test_execution_requirements_for_tests",
    "wrapper_output_name_for_tests",
)
load(
    "@datadog-rules-test-optimization-go//:topt_go_ddtest_repository.bzl",
    "DDTEST_RELEASE",
)
load(
    "@datadog-rules-test-optimization-go//:topt_go_infer.bzl",
    "ToptGoBazelMetadataInfo",
    "topt_go_payloads_selector",
)
load(
    "@datadog-rules-test-optimization-go//:topt_go_stdlib.bzl",
    "stdlib_warmup_tags_for_tests",
)
load(
    "@datadog-rules-test-optimization-go//:topt_go_test.bzl",
    "dd_topt_go_test",
    "hidden_raw_tags_for_tests",
    "reject_removed_orchestrion_attrs_for_tests",
    "resolve_topt_service_key_for_tests",
)

ToptGoMacroCaptureInfo = provider(
    doc = "Captured arguments forwarded by dd_topt_go_test to the underlying go_test rule.",
    fields = {
        "data_labels": "Forwarded data dependency labels.",
        "deps_labels": "Forwarded Go dependency labels.",
        "env": "Forwarded environment map.",
        "gc_linkopts": "Forwarded Go linker options.",
        "importpath": "Forwarded importpath attribute.",
        "rundir": "Forwarded runtime working directory.",
        "srcs_labels": "Forwarded source labels.",
        "tags": "Forwarded raw-test tags.",
    },
)

WrapperOutputNameInfo = provider(
    doc = "Computed launcher file name for ddtest_go_test wrapper tests.",
    fields = {
        "output_name": "The output file name selected by the wrapper helper.",
    },
)

def _go_test_capture_impl(ctx):
    """Capture macro-forwarded attributes for analysistest assertions."""
    out = ctx.actions.declare_file(ctx.label.name + ".sh")
    ctx.actions.write(out, "#!/bin/sh\nexit 0\n", is_executable = True)
    return [
        DefaultInfo(
            files = depset([out]),
            runfiles = ctx.runfiles(files = [out]),
            executable = out,
        ),
        RunEnvironmentInfo(environment = dict(ctx.attr.env)),
        ToptGoMacroCaptureInfo(
            data_labels = [str(dep.label) for dep in ctx.attr.data],
            deps_labels = [str(dep.label) for dep in ctx.attr.deps],
            env = dict(ctx.attr.env),
            gc_linkopts = list(ctx.attr.gc_linkopts),
            importpath = ctx.attr.importpath,
            rundir = ctx.attr.rundir,
            srcs_labels = [str(src.label) for src in ctx.attr.srcs],
            tags = list(ctx.attr.tags),
        ),
    ]

def _has_fragment(items, fragment):
    for item in items:
        if fragment in item:
            return True
    return False

def _has_label_suffix(items, suffix):
    for item in items:
        if item.endswith(suffix):
            return True
    return False

def _has_file_basename(items, basename):
    for item in items:
        if item.basename == basename:
            return True
    return False

def _has_file_path_fragment(items, fragment):
    for item in items:
        if fragment in item.path:
            return True
    return False

_go_test_capture_rule = rule(
    implementation = _go_test_capture_impl,
    attrs = {
        "data": attr.label_list(allow_files = True),
        # dd_topt_go_test adds Mini's testopt here.
        "deps": attr.label_list(),
        "embed": attr.label_list(),
        "embedsrcs": attr.label_list(allow_files = True),
        "env": attr.string_dict(),
        "gc_linkopts": attr.string_list(),
        "importpath": attr.string(),
        "rundir": attr.string(),
        "srcs": attr.label_list(allow_files = True),
    },
    executable = True,
)

def _fake_executable_impl(ctx):
    """Create a lightweight executable target for wrapper analysis tests."""
    out = ctx.actions.declare_file(ctx.attr.executable_name)
    content = "@echo off\r\nexit /b 0\r\n" if ctx.attr.is_windows else "#!/bin/sh\nexit 0\n"
    ctx.actions.write(out, content, is_executable = True)
    return [DefaultInfo(
        files = depset([out]),
        runfiles = ctx.runfiles(files = [out]),
        executable = out,
    )]

fake_executable_rule = rule(
    implementation = _fake_executable_impl,
    attrs = {
        "executable_name": attr.string(mandatory = True),
        "is_windows": attr.bool(default = False),
    },
    executable = True,
)

def _fake_metadata_impl(ctx):
    out = ctx.actions.declare_file(ctx.label.name + ".json")
    ctx.actions.write(out, "{}\n")
    return [DefaultInfo(files = depset([out]))]

fake_metadata_rule = rule(implementation = _fake_metadata_impl)

def _wrapper_output_name_target_impl(ctx):
    return [WrapperOutputNameInfo(
        output_name = wrapper_output_name_for_tests(
            ctx.attr.label_name,
            ctx.attr.is_windows,
        ),
    )]

wrapper_output_name_target_rule = rule(
    implementation = _wrapper_output_name_target_impl,
    attrs = {
        "label_name": attr.string(mandatory = True),
        "is_windows": attr.bool(mandatory = True),
    },
)

def _single_service_topt_data(enabled = True):
    return {
        "enabled": enabled,
        "repo_name": "test_optimization_data",
        "service_name": "go-service",
        "manifest_path": ".testoptimization/manifest.txt",
        "labels": [],
        "set": {},
        "runtimes": {
            "go": {
                "module_path": "example.com/stub",
                "sanitized_module_path": "example_com_stub",
                "module_included": False,
            },
        },
    }

def _multi_service_topt_data():
    selected = _single_service_topt_data()
    not_selected = dict(selected)
    not_selected["repo_name"] = "unused_repo_for_selection_test"
    not_selected["service_name"] = "ruby-service"
    return {
        "go_service": selected,
        "ruby_service": not_selected,
        "_meta": {"description": "non-service entry should be ignored"},
    }

def _dynamic_manifest_topt_data():
    """Model one target entry exported by the manifest aggregate repository."""
    data = _single_service_topt_data()
    data.update({
        "repo_name": "virtual_dynamic_repo_that_must_not_resolve",
        "service_name": "dynamic-go-service",
        "files_label": ":full_payload",
        "manifest_label": ":test_macro.bzl",
        "module_labels": [":module_example_com_explicit_pkg"],
        "labels": ["ignored_static_label_that_must_not_resolve"],
        "manifest_path": "ignored/static/manifest.txt",
    })
    return data

def _local_static_topt_data(
        repo_name = "test_optimization_data_static",
        service_name = "static-service",
        runtime_module_path = "example.com/stub"):
    return {
        "repo_name": repo_name,
        "runtime_module_path": runtime_module_path,
        "service_name": service_name,
    }

def go_macro_single_service_target(name, tags = None):
    """Target-under-test: single-service wiring + default rundir path."""
    dd_topt_go_test(
        name = name,
        topt_data = _single_service_topt_data(),
        go_test_rule = _go_test_capture_rule,
        data = [":test_macro.bzl"],
        env = {
            "CUSTOM_ENV": "1",
            # Macro must force this to true regardless of user input.
            "DD_TEST_OPTIMIZATION_PAYLOADS_IN_FILES": "false",
        },
        tags = tags,
    )

def go_macro_dynamic_manifest_target(name, tags = None, importpath = "example.com/explicit/pkg"):
    """Target under test for explicit labels from one dynamic manifest entry."""
    dd_topt_go_test(
        name = name,
        topt_data = _dynamic_manifest_topt_data(),
        go_test_rule = _go_test_capture_rule,
        importpath = importpath,
        tags = tags,
    )

def go_macro_static_target(name, tags = None):
    """Target under test for the checked-in local-static descriptor path."""
    dd_topt_go_test(
        name = name,
        topt_data = _local_static_topt_data(),
        go_test_rule = _go_test_capture_rule,
        tags = tags,
    )

def go_macro_static_module_target(name, tags = None):
    """Target whose inferred package exists although its repository root does not."""
    dd_topt_go_test(
        name = name,
        topt_data = _local_static_topt_data(
            repo_name = "test_optimization_data_static_module",
            service_name = "static-module-service",
            runtime_module_path = "github.com/DataDog/dd-source",
        ),
        go_test_rule = _go_test_capture_rule,
        embed = [":explicit_embed_library"],
        tags = tags,
    )

def go_macro_static_catalog_no_match_target(name, tags = None):
    """Target under test for an inferred package absent from a non-empty catalog."""
    dd_topt_go_test(
        name = name,
        topt_data = _local_static_topt_data(
            repo_name = "test_optimization_data_static_module",
            service_name = "static-module-service",
            runtime_module_path = "github.com/DataDog/dd-source",
        ),
        go_test_rule = _go_test_capture_rule,
        tags = tags,
    )

def go_macro_package_importpath_target(name, tags = None, embed = None):
    """Target that names its package under test instead of embedding it."""
    dd_topt_go_test(
        name = name,
        topt_data = _local_static_topt_data(
            repo_name = "test_optimization_data_static_module",
            service_name = "static-module-service",
            runtime_module_path = "github.com/DataDog/dd-source",
        ),
        go_test_rule = _go_test_capture_rule,
        package_importpath = "example.com/embed/pkg",
        embed = embed,
        tags = tags,
    )

def go_macro_static_explicit_miss_target(name, tags = None):
    """Target under test for strict explicit selection against a static catalog."""
    topt_go_payloads_selector(
        name = name,
        expected_repo_name = "test_optimization_data_static_module",
        expected_runtime_module_path = "github.com/DataDog/dd-source",
        expected_service_name = "static-module-service",
        explicit_importpath = "example.com/missing/pkg",
        full_files = "@test_optimization_data_static_module//:test_optimization_files",
        include_per_module = True,
        repository_state = "@test_optimization_data_static_module//:test_optimization_repository_state",
        runtime_module = "@test_optimization_data_static_module//:test_optimization_runtime_module",
        tags = tags,
    )

def go_macro_static_disabled_target(name, tags = None):
    """Target under test for fail-closed disabled static repository state."""
    topt_go_payloads_selector(
        name = name,
        expected_repo_name = "test_optimization_data_static_disabled",
        expected_runtime_module_path = "example.com/static",
        expected_service_name = "static-disabled-service",
        fallback_importpath = "example.com/static/pkg",
        full_files = "@test_optimization_data_static_disabled//:test_optimization_files",
        include_per_module = True,
        repository_state = "@test_optimization_data_static_disabled//:test_optimization_repository_state",
        runtime_module = "@test_optimization_data_static_disabled//:test_optimization_runtime_module",
        tags = tags,
    )

def go_macro_static_identity_mismatch_target(name, tags = None):
    """Target under test for descriptor/repository identity disagreement."""
    topt_go_payloads_selector(
        name = name,
        expected_repo_name = "test_optimization_data_static",
        expected_runtime_module_path = "example.com/static",
        expected_service_name = "wrong-service",
        fallback_importpath = "example.com/static/pkg",
        full_files = "@test_optimization_data_static//:test_optimization_files",
        include_per_module = True,
        repository_state = "@test_optimization_data_static//:test_optimization_repository_state",
        runtime_module = "@test_optimization_data_static//:test_optimization_runtime_module",
        tags = tags,
    )

def go_macro_internal_helper_tags_loading_tests(
        name,
        dynamic_target,
        static_target,
        disabled_target):
    """Assert generated implementation targets stay out of wildcard selection."""
    env = loadingtest.make(name)

    for target_kind, target_name in [
        ("dynamic", dynamic_target),
        ("static", static_target),
    ]:
        for helper_kind, suffix in [
            ("payloads", "_topt_payloads"),
            ("metadata", "_topt_bazel_metadata"),
            ("registration", "_ddtest_registration"),
        ]:
            helper = native.existing_rule(target_name + suffix)
            loadingtest.equals(
                env,
                "%s_%s_helper_testonly" % (target_kind, helper_kind),
                True,
                helper.get("testonly", False) if helper else None,
            )
            loadingtest.equals(
                env,
                "%s_%s_helper_tags" % (target_kind, helper_kind),
                ("manual",),
                helper.get("tags", []) if helper else None,
            )

    # Generated exports already know they are disabled during macro expansion,
    # so they must continue to emit only the caller's ordinary Go test.
    loadingtest.equals(
        env,
        "disabled_payloads_helper_absent",
        None,
        native.existing_rule(disabled_target + "_topt_payloads"),
    )
    loadingtest.equals(
        env,
        "disabled_metadata_helper_absent",
        None,
        native.existing_rule(disabled_target + "_topt_bazel_metadata"),
    )
    loadingtest.equals(
        env,
        "disabled_registration_helper_absent",
        None,
        native.existing_rule(disabled_target + "_ddtest_registration"),
    )

def go_macro_helper_compatibility_fixture(name):
    """Exercise caller constraints on every independently selectable target."""
    native.config_setting(
        name = "enabled",
        define_values = {"helper_compatibility": "enabled"},
    )
    gate = select({
        ":enabled": [],
        "//conditions:default": ["@platforms//:incompatible"],
    })
    env = loadingtest.make(name)
    for mode, descriptor in [
        ("dynamic", _single_service_topt_data()),
        ("static", _local_static_topt_data()),
    ]:
        for case, attrs in [
            ("default", {}),
            ("empty", {"target_compatible_with": []}),
            ("list", {"target_compatible_with": ["@platforms//:incompatible"]}),
            ("select", {"target_compatible_with": gate}),
            ("composed", {"target_compatible_with": ["@platforms//os:linux"] + gate}),
        ]:
            target_name = mode + "_" + case

            # Configurable deps make the macro add Mini through an alias.
            dd_topt_go_test(
                name = target_name,
                topt_data = descriptor,
                go_test_rule = _go_test_capture_rule,
                tags = ["manual"],
                deps = select({"//conditions:default": []}),
                **attrs
            )
            expected = native.existing_rule(target_name).get("target_compatible_with", ())
            for suffix in ["__raw_go_test", "_topt_payloads", "_topt_bazel_metadata", "_ddtest_registration", "_ddtest_mini"]:
                actual = native.existing_rule(target_name + suffix).get("target_compatible_with", ())
                loadingtest.equals(env, target_name + suffix, str(expected), str(actual))

    # Reproduce wildcard cquery reaching a disabled repository through helpers,
    # even though the public target and raw test are already incompatible.
    dd_topt_go_test(
        name = "disabled_repository",
        topt_data = _local_static_topt_data(
            repo_name = "test_optimization_data_static_disabled",
            service_name = "static-disabled-service",
        ),
        go_test_rule = _go_test_capture_rule,
        tags = ["manual"],
        deps = select({"//conditions:default": []}),
        target_compatible_with = select({
            ":enabled": [],
            "//conditions:default": ["@platforms//:incompatible"],
        }),
    )

    # A disabled generated export must retain its original raw-test behavior.
    dd_topt_go_test(
        name = "disabled_export",
        topt_data = _single_service_topt_data(enabled = False),
        go_test_rule = _go_test_capture_rule,
        target_compatible_with = gate,
        tags = ["manual"],
    )
    loadingtest.equals(
        env,
        "disabled_export_constraints",
        str(native.existing_rule("static_select")["target_compatible_with"]),
        str(native.existing_rule("disabled_export")["target_compatible_with"]),
    )
    for suffix in ["__raw_go_test", "_topt_payloads", "_topt_bazel_metadata", "_ddtest_registration"]:
        loadingtest.equals(env, "disabled_export_absent" + suffix, None, native.existing_rule("disabled_export" + suffix))

def go_macro_disabled_raw_target(name, tags = None):
    """Target under test for the strict disabled raw go_test branch."""
    dd_topt_go_test(
        name = name,
        topt_data = _single_service_topt_data(enabled = False),
        go_test_rule = _go_test_capture_rule,
        data = [":test_macro.bzl"],
        env = {"CUSTOM_ENV": "disabled"},
        gc_linkopts = ["-disabled-link-flag"],
        importpath = "example.com/disabled/pkg",
        rundir = "disabled/rundir",
        tags = tags,
    )

def go_macro_multi_service_target(name, tags = None):
    """Target-under-test: sanitized service-key selection wiring."""
    dd_topt_go_test(
        name = name,
        topt_data = _multi_service_topt_data(),
        topt_service = "go-service",
        go_test_rule = _go_test_capture_rule,
        importpath = "example.com/override/pkg",
        # Keep default rundir behavior when caller does not set it.
        tags = tags,
    )

def go_macro_rundir_mismatch_target(name, tags = None):
    """Target under test for caller-provided custom rundir passthrough."""
    dd_topt_go_test(
        name = name,
        topt_data = _single_service_topt_data(),
        go_test_rule = _go_test_capture_rule,
        rundir = "custom/rundir",
        tags = tags,
    )

def go_macro_env_none_target(name, tags = None):
    """Target under test for explicit env=None handling."""
    dd_topt_go_test(
        name = name,
        topt_data = _single_service_topt_data(),
        go_test_rule = _go_test_capture_rule,
        env = None,
        tags = tags,
    )

def go_macro_explicit_service_target(name, tags = None):
    """Target under test for explicit DD_SERVICE passthrough."""
    dd_topt_go_test(
        name = name,
        topt_data = _single_service_topt_data(),
        go_test_rule = _go_test_capture_rule,
        env = {
            "DD_SERVICE": "caller-service",
        },
        tags = tags,
    )

def go_macro_select_inputs_target(name, tags = None):
    """Target under test for configurable data/env handling."""
    dd_topt_go_test(
        name = name,
        topt_data = _single_service_topt_data(),
        go_test_rule = _go_test_capture_rule,
        data = select({
            "//conditions:default": [":test_macro.bzl"],
        }),
        env = select({
            "//conditions:default": {
                "CUSTOM_ENV": "from_select",
                "DD_TEST_OPTIMIZATION_PAYLOADS_IN_FILES": "false",
            },
        }),
        tags = tags,
    )

def go_macro_ci_visibility_opt_out_target(name, tags = None):
    """Target under test for caller-owned CI Visibility enablement."""
    dd_topt_go_test(
        name = name,
        topt_data = _single_service_topt_data(),
        go_test_rule = _go_test_capture_rule,
        ci_visibility_enabled = False,
        tags = tags,
    )

def go_macro_stage_sources_target(name, tags = None):
    """Target under test for source staging with the default repo-root rundir."""
    dd_topt_go_test(
        name = name,
        topt_data = _single_service_topt_data(),
        go_test_rule = _go_test_capture_rule,
        stage_sources = True,
        data = [":test_macro.bzl"],
        srcs = [":test_selection_utils.bzl"],
        embedsrcs = [":test_payloads_selector.bzl"],
        tags = tags,
    )

def go_macro_stage_sources_positional_target(name, tags = None):
    """Target under test for the macro's original positional parameters."""
    dd_topt_go_test(
        name,
        _single_service_topt_data(),
        _go_test_capture_rule,
        None,
        None,
        True,
        srcs = [":test_selection_utils.bzl"],
        tags = tags,
    )

def go_macro_stage_sources_rundir_target(name, tags = None):
    """Target under test for source staging with an explicit custom rundir."""
    dd_topt_go_test(
        name = name,
        topt_data = _single_service_topt_data(),
        go_test_rule = _go_test_capture_rule,
        stage_sources = True,
        rundir = "custom/rundir",
        srcs = [":test_macro.bzl"],
        embedsrcs = [":test_selection_utils.bzl"],
        tags = tags,
    )

def go_macro_stage_sources_select_target(name, tags = None):
    """Target under test for configurable source staging inputs."""
    dd_topt_go_test(
        name = name,
        topt_data = _single_service_topt_data(),
        go_test_rule = _go_test_capture_rule,
        stage_sources = True,
        data = select({
            "//conditions:default": [":test_macro.bzl"],
        }),
        srcs = select({
            "//conditions:default": [":test_selection_utils.bzl"],
        }),
        embedsrcs = select({
            "//conditions:default": [":test_payloads_selector.bzl"],
        }),
        tags = tags,
    )

def go_macro_test_optimization_linker_default_target(name, tags = None):
    """Target under test for the default test-binary linker flags."""
    dd_topt_go_test(
        name = name,
        topt_data = _single_service_topt_data(),
        go_test_rule = _go_test_capture_rule,
        data = [":test_macro.bzl"],
        tags = tags,
    )

def go_macro_test_optimization_linker_opt_out_target(name, tags = None):
    """Target under test for disabling the test-binary linker flags."""
    dd_topt_go_test(
        name = name,
        topt_data = _single_service_topt_data(),
        go_test_rule = _go_test_capture_rule,
        data = [":test_macro.bzl"],
        enable_test_binary_linker_optimization = False,
        gc_linkopts = ["-custom-link-flag"],
        tags = tags,
    )

def ddtest_wrapper_materialized_actual_non_windows_target(name, tags = None):
    """Target under test for non-Windows sibling executable materialization."""
    fake_executable_rule(
        name = name + "_actual",
        executable_name = "hello_test__raw_go_test",
        tags = ["manual"],
    )
    fake_metadata_rule(
        name = name + "_metadata",
        tags = ["manual"],
    )
    ddtest_go_test(
        name = name,
        actual = ":" + name + "_actual",
        metadata = ":" + name + "_metadata",
        tags = tags,
    )

def ddtest_wrapper_materialized_actual_windows_target(name, tags = None):
    """Target under test for Windows sibling executable materialization."""
    fake_executable_rule(
        name = name + "_actual",
        executable_name = "hello_test__raw_go_test.exe",
        is_windows = True,
        tags = ["manual"],
    )
    fake_metadata_rule(
        name = name + "_metadata",
        tags = ["manual"],
    )
    ddtest_go_test(
        name = name,
        actual = ":" + name + "_actual",
        metadata = ":" + name + "_metadata",
        tags = tags,
    )

def _go_macro_single_service_wiring_test_impl(ctx):
    """Assert env/data/rundir contract for single-service macro usage."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    captured = target[ToptGoMacroCaptureInfo]

    asserts.true(env, _has_label_suffix(captured.data_labels, ":go_macro_single_service_target_topt_payloads"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":go_macro_single_service_target_topt_bazel_metadata"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":test_macro.bzl"))
    asserts.true(env, _has_fragment(captured.data_labels, "test_optimization_data"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":.testoptimization/manifest.txt"))
    asserts.equals(env, [str(MINI_TESTOPT)], captured.deps_labels)
    asserts.equals(env, 1, len(captured.srcs_labels))
    asserts.true(env, _has_label_suffix(captured.srcs_labels, ":go_macro_single_service_target_ddtest_registration"))

    manifest_env = captured.env.get("DD_TEST_OPTIMIZATION_MANIFEST_FILE")
    asserts.true(env, manifest_env != None)
    asserts.true(env, "rlocationpath" in manifest_env)
    asserts.true(env, "test_optimization_data" in manifest_env)
    asserts.true(env, ".testoptimization/manifest.txt" in manifest_env)
    asserts.equals(
        env,
        "go_macro_single_service_target_topt_bazel_metadata.json",
        captured.env.get("DD_TEST_OPTIMIZATION_BAZEL_TARGET_METADATA_BASENAME"),
    )
    asserts.equals(env, "true", captured.env.get("DD_TEST_OPTIMIZATION_PAYLOADS_IN_FILES"))
    asserts.equals(env, "parent", captured.env.get("DD_CIVISIBILITY_ENABLED"))
    asserts.equals(env, None, captured.env.get("DD_TRACE_AGENT_URL"))
    asserts.equals(env, None, captured.env.get("DD_CIVISIBILITY_AGENTLESS_ENABLED"))
    asserts.equals(env, None, captured.env.get("DD_CIVISIBILITY_AGENTLESS_URL"))
    asserts.equals(env, "1", captured.env.get("CUSTOM_ENV"))
    asserts.equals(env, None, captured.env.get("DD_SERVICE"))
    asserts.equals(env, "parent", captured.env.get("DD_CIVISIBILITY_ENABLED"))
    asserts.true(env, captured.rundir.endswith("tests"))
    return analysistest.end(env)

def _go_macro_inferred_importpath_metadata_test_impl(ctx):
    """Assert fallback metadata mirrors the hidden rules_go test label."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    metadata = target[ToptGoBazelMetadataInfo].metadata
    asserts.equals(
        env,
        target.label.package + "/go_macro_single_service_target__raw_go_test",
        metadata["bazel.go.importpath"],
    )
    asserts.equals(env, "fallback", metadata["bazel.go.importpath_source"])
    return analysistest.end(env)

def _go_macro_instrumentation_metadata_test_impl(ctx):
    """Assert metadata names the pinned ddtest release and no Orchestrion state."""
    env = analysistest.begin(ctx)
    metadata = analysistest.target_under_test(env)[ToptGoBazelMetadataInfo].metadata
    asserts.equals(env, "ddtest", metadata["bazel.go.instrumentation.backend"])
    asserts.equals(env, DDTEST_RELEASE.runtime_version, metadata["bazel.go.instrumentation.version"])
    asserts.equals(env, DDTEST_RELEASE.tag, metadata["bazel.go.instrumentation.release"])
    asserts.equals(env, int(DDTEST_RELEASE.contract), metadata["bazel.go.instrumentation.contract"])
    asserts.equals(env, DDTEST_RELEASE.sdk_name, metadata["bazel.go.sdk.name"])
    asserts.equals(env, [], [key for key in metadata if key.startswith("bazel.go.orchestrion.")])
    return analysistest.end(env)

def _go_macro_disabled_raw_wiring_test_impl(ctx):
    """Assert disabled metadata forwards caller kwargs to one raw public test."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    captured = target[ToptGoMacroCaptureInfo]

    asserts.equals(env, 1, len(captured.data_labels))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":test_macro.bzl"))
    asserts.equals(env, {"CUSTOM_ENV": "disabled"}, captured.env)
    asserts.equals(env, ["-disabled-link-flag"], captured.gc_linkopts)
    asserts.equals(env, "example.com/disabled/pkg", captured.importpath)
    asserts.equals(env, "disabled/rundir", captured.rundir)
    asserts.equals(env, ["manual", "no-remote-exec"], captured.tags)
    return analysistest.end(env)

def _go_macro_multi_service_wiring_test_impl(ctx):
    """Assert multi-service key resolution and passthrough attributes."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    captured = target[ToptGoMacroCaptureInfo]

    asserts.true(env, _has_label_suffix(captured.data_labels, ":go_macro_multi_service_target_topt_payloads"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":go_macro_multi_service_target_topt_bazel_metadata"))
    asserts.true(env, _has_fragment(captured.data_labels, "test_optimization_data"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":.testoptimization/manifest.txt"))
    asserts.equals(env, None, captured.env.get("DD_SERVICE"))
    asserts.equals(
        env,
        "go_macro_multi_service_target_topt_bazel_metadata.json",
        captured.env.get("DD_TEST_OPTIMIZATION_BAZEL_TARGET_METADATA_BASENAME"),
    )
    asserts.equals(env, "example.com/override/pkg", captured.importpath)
    asserts.true(env, captured.rundir.endswith("tests"))
    return analysistest.end(env)

def _go_macro_dynamic_manifest_wiring_test_impl(ctx):
    """Assert dynamic target entries avoid virtual-repository label fallback."""
    env = analysistest.begin(ctx)
    captured = analysistest.target_under_test(env)[ToptGoMacroCaptureInfo]
    asserts.true(env, _has_label_suffix(captured.data_labels, ":go_macro_dynamic_manifest_target_topt_payloads"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":test_macro.bzl"))
    asserts.false(env, _has_fragment(captured.data_labels, "virtual_dynamic_repo_that_must_not_resolve"))
    asserts.equals(env, None, captured.env.get("DD_SERVICE"))
    return analysistest.end(env)

def _go_macro_dynamic_manifest_payloads_test_impl(ctx):
    """Assert only the selected explicit module files reach the selector."""
    env = analysistest.begin(ctx)
    files = analysistest.target_under_test(env)[DefaultInfo].files.to_list()
    asserts.equals(env, 1, len(files))
    asserts.true(env, _has_file_basename(files, "module_example_com_explicit_pkg.payload"))
    asserts.false(env, _has_file_basename(files, "full_payload.payload"))
    return analysistest.end(env)

def _go_macro_static_wiring_test_impl(ctx):
    """Assert static descriptors use stable repository labels and raw-test tags."""
    env = analysistest.begin(ctx)
    captured = analysistest.target_under_test(env)[ToptGoMacroCaptureInfo]
    asserts.true(env, _has_label_suffix(captured.data_labels, ":go_macro_static_target_topt_payloads"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":go_macro_static_target_topt_bazel_metadata"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":.testoptimization/manifest.txt"))
    asserts.equals(env, None, captured.env.get("DD_SERVICE"))
    asserts.equals(env, ["dd-requires-docker", "manual"], captured.tags)
    return analysistest.end(env)

def _go_macro_static_fallback_metadata_test_impl(ctx):
    """Assert an empty static catalog uses the disabled full-bundle reason."""
    env = analysistest.begin(ctx)
    metadata = analysistest.target_under_test(env)[ToptGoBazelMetadataInfo].metadata
    asserts.equals(env, "full_bundle_disabled", metadata["bazel.go.payload_selection"])
    asserts.equals(env, "ddtest", metadata["bazel.go.instrumentation.backend"])
    return analysistest.end(env)

def _go_macro_static_module_metadata_test_impl(ctx):
    """Assert static selection uses the inferred package, not the repository root."""
    env = analysistest.begin(ctx)
    metadata = analysistest.target_under_test(env)[ToptGoBazelMetadataInfo].metadata
    asserts.equals(env, "module", metadata["bazel.go.payload_selection"])
    asserts.equals(env, "example.com/embed/pkg", metadata["bazel.go.importpath"])
    asserts.equals(env, "inferred", metadata["bazel.go.importpath_source"])
    return analysistest.end(env)

def _go_macro_static_module_payloads_test_impl(ctx):
    """Assert a static selector exposes only the inferred package's payload files."""
    env = analysistest.begin(ctx)
    files = analysistest.target_under_test(env)[DefaultInfo].files.to_list()
    asserts.true(env, _has_file_path_fragment(files, "/module_example_com_embed_pkg/known_tests.json"))
    asserts.true(env, _has_file_path_fragment(files, "/module_example_com_embed_pkg/test_management.json"))
    asserts.false(env, _has_file_path_fragment(files, "/module_example_com_other_pkg/"))
    asserts.false(env, _has_file_path_fragment(files, "/cache/http/known_tests.json"))
    return analysistest.end(env)

def _go_macro_package_importpath_metadata_test_impl(ctx):
    """Assert a named package under test selects its module's payloads."""
    env = analysistest.begin(ctx)
    metadata = analysistest.target_under_test(env)[ToptGoBazelMetadataInfo].metadata
    asserts.equals(env, "module", metadata["bazel.go.payload_selection"])
    asserts.equals(env, "example.com/embed/pkg", metadata["bazel.go.importpath"])
    return analysistest.end(env)

def _go_macro_package_importpath_alias_test_impl(ctx):
    """Assert Mini reports the label-derived package under the named one."""
    env = analysistest.begin(ctx)
    alias = analysistest.target_under_test(env)[ToptGoMacroCaptureInfo].env.get("DD_TEST_OPTIMIZATION_GO_MODULE_ALIAS", "")
    source, _, target = alias.partition("=")
    asserts.true(env, source.endswith("go_macro_package_importpath_target__raw_go_test"), "alias %r" % alias)
    asserts.equals(env, "example.com/embed/pkg", target)
    return analysistest.end(env)

def _go_macro_package_importpath_with_embed_test_impl(ctx):
    """Assert an embedded library's import path wins and sets no alias."""
    env = analysistest.begin(ctx)
    captured = analysistest.target_under_test(env)[ToptGoMacroCaptureInfo]
    asserts.false(env, "DD_TEST_OPTIMIZATION_GO_MODULE_ALIAS" in captured.env, "env %s" % captured.env)
    return analysistest.end(env)

def _go_macro_static_catalog_no_match_metadata_test_impl(ctx):
    """Assert an inferred miss in a populated static catalog uses the full bundle."""
    env = analysistest.begin(ctx)
    metadata = analysistest.target_under_test(env)[ToptGoBazelMetadataInfo].metadata
    asserts.equals(env, "full_bundle_no_match", metadata["bazel.go.payload_selection"])
    return analysistest.end(env)

def _go_macro_static_catalog_no_match_payloads_test_impl(ctx):
    """Assert a static inferred miss exposes the full bundle and no module files."""
    env = analysistest.begin(ctx)
    files = analysistest.target_under_test(env)[DefaultInfo].files.to_list()
    asserts.true(env, _has_file_path_fragment(files, "/cache/http/known_tests.json"))
    asserts.false(env, _has_file_path_fragment(files, "/module_example_com_embed_pkg/"))
    asserts.false(env, _has_file_path_fragment(files, "/module_example_com_other_pkg/"))
    return analysistest.end(env)

def _go_macro_static_explicit_miss_failure_test_impl(ctx):
    """Assert explicit static package mismatches fail with module diagnostics."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "explicit module identifier")
    asserts.expect_failure(env, "Available module groups")
    return analysistest.end(env)

def _go_macro_static_disabled_failure_test_impl(ctx):
    """Assert explicit static selection fails closed when its repo is disabled."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "selected Test Optimization repository")
    asserts.expect_failure(env, "is disabled")
    return analysistest.end(env)

def _go_macro_static_identity_mismatch_failure_test_impl(ctx):
    """Assert descriptor/repository service mismatches fail analysis."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "service identity mismatch")
    asserts.expect_failure(env, "wrong-service")
    return analysistest.end(env)

def _go_macro_rundir_mismatch_wiring_test_impl(ctx):
    """Assert custom rundir is honored when explicitly provided."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    captured = target[ToptGoMacroCaptureInfo]
    asserts.equals(env, "custom/rundir", captured.rundir)
    return analysistest.end(env)

def _go_macro_env_none_wiring_test_impl(ctx):
    """Assert env=None does not crash and macro still injects required keys."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    captured = target[ToptGoMacroCaptureInfo]
    asserts.equals(env, None, captured.env.get("CUSTOM_ENV"))
    asserts.equals(env, None, captured.env.get("DD_SERVICE"))
    asserts.equals(env, "true", captured.env.get("DD_TEST_OPTIMIZATION_PAYLOADS_IN_FILES"))
    asserts.equals(env, "parent", captured.env.get("DD_CIVISIBILITY_ENABLED"))
    asserts.equals(
        env,
        "go_macro_env_none_target_topt_bazel_metadata.json",
        captured.env.get("DD_TEST_OPTIMIZATION_BAZEL_TARGET_METADATA_BASENAME"),
    )
    manifest_env = captured.env.get("DD_TEST_OPTIMIZATION_MANIFEST_FILE")
    asserts.true(env, manifest_env != None)
    asserts.true(env, "rlocationpath" in manifest_env)
    return analysistest.end(env)

def _go_macro_select_inputs_wiring_test_impl(ctx):
    """Assert configurable data/env still get Datadog-required wiring."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    captured = target[ToptGoMacroCaptureInfo]
    asserts.true(env, _has_label_suffix(captured.data_labels, ":go_macro_select_inputs_target_topt_payloads"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":go_macro_select_inputs_target_topt_bazel_metadata"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":test_macro.bzl"))
    asserts.equals(env, "from_select", captured.env.get("CUSTOM_ENV"))
    asserts.equals(env, None, captured.env.get("DD_SERVICE"))
    asserts.equals(env, "true", captured.env.get("DD_TEST_OPTIMIZATION_PAYLOADS_IN_FILES"))
    asserts.equals(env, "parent", captured.env.get("DD_CIVISIBILITY_ENABLED"))
    asserts.equals(
        env,
        "go_macro_select_inputs_target_topt_bazel_metadata.json",
        captured.env.get("DD_TEST_OPTIMIZATION_BAZEL_TARGET_METADATA_BASENAME"),
    )
    manifest_env = captured.env.get("DD_TEST_OPTIMIZATION_MANIFEST_FILE")
    asserts.true(env, manifest_env != None)
    asserts.true(env, "rlocationpath" in manifest_env)
    return analysistest.end(env)

def _go_macro_ci_visibility_opt_out_wiring_test_impl(ctx):
    """Assert callers can intentionally own the CI Visibility tracer switch."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    captured = target[ToptGoMacroCaptureInfo]
    asserts.equals(env, None, captured.env.get("DD_CIVISIBILITY_ENABLED"))
    asserts.equals(env, "true", captured.env.get("DD_TEST_OPTIMIZATION_PAYLOADS_IN_FILES"))
    return analysistest.end(env)

def _go_macro_stage_sources_wiring_test_impl(ctx):
    """Assert source staging adds direct sources and uses repo-root rundir."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    captured = target[ToptGoMacroCaptureInfo]
    asserts.true(env, _has_label_suffix(captured.data_labels, ":test_macro.bzl"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":test_selection_utils.bzl"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":test_payloads_selector.bzl"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":go_macro_stage_sources_target_topt_payloads"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":go_macro_stage_sources_target_topt_bazel_metadata"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":.testoptimization/manifest.txt"))
    asserts.equals(env, ".", captured.rundir)
    return analysistest.end(env)

def _go_macro_stage_sources_positional_wiring_test_impl(ctx):
    """Assert the sixth positional argument still binds to stage_sources."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    captured = target[ToptGoMacroCaptureInfo]
    asserts.true(env, _has_label_suffix(captured.data_labels, ":test_selection_utils.bzl"))
    asserts.equals(env, ".", captured.rundir)
    return analysistest.end(env)

def _go_macro_stage_sources_rundir_wiring_test_impl(ctx):
    """Assert explicit rundir still wins when source staging is enabled."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    captured = target[ToptGoMacroCaptureInfo]
    asserts.true(env, _has_label_suffix(captured.data_labels, ":test_macro.bzl"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":test_selection_utils.bzl"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":go_macro_stage_sources_rundir_target_topt_payloads"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":go_macro_stage_sources_rundir_target_topt_bazel_metadata"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":.testoptimization/manifest.txt"))
    asserts.equals(env, "custom/rundir", captured.rundir)
    return analysistest.end(env)

def _go_macro_stage_sources_select_wiring_test_impl(ctx):
    """Assert configurable source staging still preserves selected labels."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    captured = target[ToptGoMacroCaptureInfo]
    asserts.true(env, _has_label_suffix(captured.data_labels, ":test_macro.bzl"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":test_selection_utils.bzl"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":test_payloads_selector.bzl"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":go_macro_stage_sources_select_target_topt_payloads"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":go_macro_stage_sources_select_target_topt_bazel_metadata"))
    asserts.true(env, _has_label_suffix(captured.data_labels, ":.testoptimization/manifest.txt"))
    asserts.equals(env, ".", captured.rundir)
    return analysistest.end(env)

def _go_macro_test_optimization_linker_opt_out_wiring_test_impl(ctx):
    """Assert opt-out preserves caller-provided linker flags exactly."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    captured = target[ToptGoMacroCaptureInfo]
    asserts.equals(env, ["-custom-link-flag"], captured.gc_linkopts)
    return analysistest.end(env)

def _go_macro_test_optimization_linker_default_wiring_test_impl(ctx):
    """Assert tests receive the default strip linker flags in opt mode."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    captured = target[ToptGoMacroCaptureInfo]
    asserts.equals(env, ["-s", "-w"], captured.gc_linkopts)
    return analysistest.end(env)

def _go_macro_test_optimization_linker_metadata_true_test_impl(ctx):
    """Assert metadata reports the default optimization only when applied."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    metadata = target[ToptGoBazelMetadataInfo].metadata
    asserts.equals(env, True, metadata["bazel.go.test_binary_linker_optimization"])
    return analysistest.end(env)

def _go_macro_test_optimization_linker_metadata_false_test_impl(ctx):
    """Assert metadata reports false when the default optimization is inactive."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    metadata = target[ToptGoBazelMetadataInfo].metadata
    asserts.equals(env, False, metadata["bazel.go.test_binary_linker_optimization"])
    return analysistest.end(env)

def _go_macro_explicit_service_wiring_test_impl(ctx):
    """Assert explicit caller DD_SERVICE is preserved."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    captured = target[ToptGoMacroCaptureInfo]
    asserts.equals(env, "caller-service", captured.env.get("DD_SERVICE"))
    asserts.equals(env, "true", captured.env.get("DD_TEST_OPTIMIZATION_PAYLOADS_IN_FILES"))
    asserts.equals(
        env,
        "go_macro_explicit_service_target_topt_bazel_metadata.json",
        captured.env.get("DD_TEST_OPTIMIZATION_BAZEL_TARGET_METADATA_BASENAME"),
    )
    return analysistest.end(env)

def _go_macro_public_wrapper_test_impl(ctx):
    """Assert the public target is now the wrapper executable."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    files = target[DefaultInfo].files.to_list()
    materialized_metadata = (
        "go_macro_single_service_target__wrapped_" +
        "go_macro_single_service_target_topt_bazel_metadata.json"
    )
    asserts.equals(env, 3, len(files))
    asserts.true(env, _has_file_basename(files, "go_macro_single_service_target"))
    asserts.true(env, _has_fragment([file.short_path for file in files], "go_macro_single_service_target__wrapped_/go_macro_single_service_target__raw_go_test.sh"))
    asserts.true(env, _has_file_basename(files, materialized_metadata))
    run_env = target[RunEnvironmentInfo].environment
    manifest_env = run_env.get("DD_TEST_OPTIMIZATION_MANIFEST_FILE")
    asserts.true(env, manifest_env != None)
    asserts.true(env, "rlocationpath" in manifest_env)
    asserts.equals(
        env,
        "go_macro_single_service_target_topt_bazel_metadata.json",
        run_env.get("DD_TEST_OPTIMIZATION_BAZEL_TARGET_METADATA_BASENAME"),
    )
    asserts.equals(env, "true", run_env.get("DD_TEST_OPTIMIZATION_PAYLOADS_IN_FILES"))
    asserts.equals(env, "parent", run_env.get("DD_CIVISIBILITY_ENABLED"))
    asserts.equals(env, None, run_env.get("DD_TRACE_AGENT_URL"))
    asserts.equals(env, None, run_env.get("DD_CIVISIBILITY_AGENTLESS_ENABLED"))
    asserts.equals(env, None, run_env.get("DD_CIVISIBILITY_AGENTLESS_URL"))
    asserts.equals(env, "1", run_env.get("CUSTOM_ENV"))
    return analysistest.end(env)

def _resolve_topt_service_key_missing_target_impl(_ctx):
    """Analysis target expected to fail on missing service in multi-service map."""
    resolve_topt_service_key_for_tests(
        {
            "go_service": {"repo_name": "repo_go"},
            "ruby_service": {"repo_name": "repo_ruby"},
        },
        None,
    )
    return []

def _resolve_topt_service_key_unknown_target_impl(_ctx):
    """Analysis target expected to fail on unknown service key."""
    resolve_topt_service_key_for_tests(
        {
            "go_service": {"repo_name": "repo_go"},
            "ruby_service": {"repo_name": "repo_ruby"},
        },
        "java-service",
    )
    return []

def _reject_removed_orchestrion_attrs_target_impl(ctx):
    """Analysis target expected to fail on a removed Orchestrion attribute."""
    reject_removed_orchestrion_attrs_for_tests({name: None for name in ctx.attr.macro_attrs})
    return []

resolve_topt_service_key_missing_target_rule = rule(
    implementation = _resolve_topt_service_key_missing_target_impl,
)

resolve_topt_service_key_unknown_target_rule = rule(
    implementation = _resolve_topt_service_key_unknown_target_impl,
)

reject_removed_orchestrion_attrs_target_rule = rule(
    implementation = _reject_removed_orchestrion_attrs_target_impl,
    attrs = {
        "macro_attrs": attr.string_list(doc = "The attribute names passed to dd_topt_go_test."),
    },
)

def _resolve_topt_service_key_missing_failure_test_impl(ctx):
    """Assert missing-service failure message keeps next-step guidance."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "please pass topt_service")
    asserts.expect_failure(env, "go_service, ruby_service")
    return analysistest.end(env)

def _resolve_topt_service_key_unknown_failure_test_impl(ctx):
    """Assert unknown-service failure lists available service keys."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "topt_service 'java-service' not found")
    asserts.expect_failure(env, "go_service, ruby_service")
    return analysistest.end(env)

def _reject_removed_orchestrion_mode_failure_test_impl(ctx):
    """Assert orchestrion_mode fails with a migration hint instead of reaching go_test."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "[dd_topt_go_test] orchestrion_mode: Orchestrion was removed in 2.0.0")
    asserts.expect_failure(env, "remove the attribute")
    return analysistest.end(env)

def _reject_removed_orchestrion_attrs_failure_test_impl(ctx):
    """Assert the failure names every removed Orchestrion attribute at once."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "[dd_topt_go_test] orchestrion_mode, orchestrion_pin_files: Orchestrion was removed in 2.0.0")
    return analysistest.end(env)

def _wrapper_output_name_non_windows_test_impl(ctx):
    """Assert non-Windows wrapper names remain extensionless."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    asserts.equals(env, "hello_test", target[WrapperOutputNameInfo].output_name)
    return analysistest.end(env)

def _wrapper_output_name_windows_test_impl(ctx):
    """Assert Windows wrapper names use the native launcher suffix."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    asserts.equals(env, "hello_test.exe", target[WrapperOutputNameInfo].output_name)
    return analysistest.end(env)

def _windows_wrapper_uses_file_payload_mode_test_impl(ctx):
    """Assert Windows launchers preserve Bazel file mode instead of proxying uploads."""
    env = analysistest.begin(ctx)
    files = analysistest.target_under_test(env)[DefaultInfo].files.to_list()
    configs = [file for file in files if file.basename.endswith(".exe.json")]
    asserts.equals(env, 1, len(configs))
    actions = analysistest.target_actions(env)
    writes = [action for action in actions if action.mnemonic == "FileWrite" and configs[0] in action.outputs.to_list()]
    asserts.equals(env, 1, len(writes))
    configuration = json.decode(writes[0].content)
    asserts.equals(env, [], configuration["args"])
    asserts.true(env, configuration["actual"].endswith("hello_test__raw_go_test.exe"))
    asserts.true(env, configuration["metadata"].endswith("_metadata.json"))
    asserts.equals(env, ["actual", "args", "metadata"], sorted(configuration.keys()))
    return analysistest.end(env)

def _reject_removed_orchestrion_attrs_test_impl(ctx):
    """Assert ordinary go_test attributes pass the removed-attribute check."""
    env = unittest.begin(ctx)
    asserts.equals(
        env,
        None,
        reject_removed_orchestrion_attrs_for_tests({
            "deps": [],
            "importpath": "example.com/pkg",
            "srcs": [],
        }),
    )
    return unittest.end(env)

def _stdlib_warmup_tags_test_impl(ctx):
    """Assert warmup targets remain excluded from wildcard builds."""
    env = unittest.begin(ctx)
    asserts.equals(env, ["manual"], stdlib_warmup_tags_for_tests(None))
    asserts.equals(env, ["custom", "manual"], stdlib_warmup_tags_for_tests(["custom"]))
    asserts.equals(env, ["custom", "manual"], stdlib_warmup_tags_for_tests(["custom", "manual"]))
    return unittest.end(env)

def _hidden_raw_tags_test_impl(ctx):
    """Assert TestRunner-only policy stays off the raw test's build actions."""
    env = unittest.begin(ctx)
    asserts.equals(
        env,
        ["dd-requires-docker", "manual"],
        hidden_raw_tags_for_tests([
            "manual",
            "dd-test-optimization",
            "dd-requires-docker",
            "no-remote-exec",
            "dd-test-optimization-source-manual",
            "manual",
        ]),
    )
    asserts.equals(
        env,
        ["dd-requires-docker", "manual"],
        hidden_raw_tags_for_tests([
            "dd-requires-docker",
            "no-remote-exec",
        ]),
    )
    asserts.equals(env, ["manual"], hidden_raw_tags_for_tests(None))
    return unittest.end(env)

def _test_execution_requirements_test_impl(ctx):
    """Assert local-only policy is attached directly to TestRunner execution."""
    env = unittest.begin(ctx)
    asserts.equals(
        env,
        {"no-remote-exec": ""},
        test_execution_requirements_for_tests(["manual", "no-remote-exec"]),
    )
    asserts.equals(
        env,
        {},
        test_execution_requirements_for_tests(["manual", "dd-requires-docker"]),
    )
    return unittest.end(env)

def _stdlib_warmup_target_has_outputs_test_impl(ctx):
    """Assert explicit warmup selection no longer depends on a parent flag."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    asserts.true(env, len(target[DefaultInfo].files.to_list()) > 0)
    return analysistest.end(env)

def _ddtest_wrapper_materialized_actual_non_windows_test_impl(ctx):
    """Assert the wrapper target ships transitioned inputs as siblings."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    files = target[DefaultInfo].files.to_list()
    runfiles = target[DefaultInfo].default_runfiles.files.to_list()
    materialized_metadata = (
        "ddtest_wrapper_materialized_actual_non_windows_target__wrapped_" +
        "ddtest_wrapper_materialized_actual_non_windows_target_metadata.json"
    )
    asserts.equals(env, 3, len(files))
    asserts.true(env, _has_file_basename(files, "ddtest_wrapper_materialized_actual_non_windows_target"))
    asserts.true(env, _has_fragment([file.short_path for file in files], "ddtest_wrapper_materialized_actual_non_windows_target__wrapped_/hello_test__raw_go_test"))
    asserts.true(env, _has_file_basename(files, materialized_metadata))
    asserts.true(env, _has_fragment([file.short_path for file in runfiles], "ddtest_wrapper_materialized_actual_non_windows_target__wrapped_/hello_test__raw_go_test"))
    asserts.true(env, _has_file_basename(runfiles, materialized_metadata))
    return analysistest.end(env)

def _ddtest_wrapper_materialized_actual_windows_test_impl(ctx):
    """Assert the Windows wrapper target ships transitioned inputs as siblings."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    files = target[DefaultInfo].files.to_list()
    runfiles = target[DefaultInfo].default_runfiles.files.to_list()
    materialized_metadata = (
        "ddtest_wrapper_materialized_actual_windows_target.exe__wrapped_" +
        "ddtest_wrapper_materialized_actual_windows_target_metadata.json"
    )
    asserts.equals(env, 4, len(files))
    asserts.true(env, _has_file_basename(files, "ddtest_wrapper_materialized_actual_windows_target.exe"))
    asserts.true(env, _has_fragment([file.short_path for file in files], "ddtest_wrapper_materialized_actual_windows_target.exe__wrapped_/hello_test__raw_go_test.exe"))
    asserts.true(env, _has_file_basename(files, materialized_metadata))
    asserts.true(env, _has_fragment([file.short_path for file in runfiles], "ddtest_wrapper_materialized_actual_windows_target.exe__wrapped_/hello_test__raw_go_test.exe"))
    asserts.true(env, _has_file_basename(runfiles, materialized_metadata))
    return analysistest.end(env)

go_macro_single_service_wiring_test = analysistest.make(
    _go_macro_single_service_wiring_test_impl,
)
go_macro_inferred_importpath_metadata_test = analysistest.make(
    _go_macro_inferred_importpath_metadata_test_impl,
)
go_macro_instrumentation_metadata_test = analysistest.make(
    _go_macro_instrumentation_metadata_test_impl,
)
go_macro_disabled_raw_wiring_test = analysistest.make(
    _go_macro_disabled_raw_wiring_test_impl,
)
go_macro_multi_service_wiring_test = analysistest.make(
    _go_macro_multi_service_wiring_test_impl,
)
go_macro_dynamic_manifest_wiring_test = analysistest.make(
    _go_macro_dynamic_manifest_wiring_test_impl,
)
go_macro_dynamic_manifest_payloads_test = analysistest.make(
    _go_macro_dynamic_manifest_payloads_test_impl,
)
go_macro_rundir_mismatch_wiring_test = analysistest.make(
    _go_macro_rundir_mismatch_wiring_test_impl,
)
go_macro_env_none_wiring_test = analysistest.make(
    _go_macro_env_none_wiring_test_impl,
)
go_macro_select_inputs_wiring_test = analysistest.make(
    _go_macro_select_inputs_wiring_test_impl,
)
go_macro_ci_visibility_opt_out_wiring_test = analysistest.make(
    _go_macro_ci_visibility_opt_out_wiring_test_impl,
)
go_macro_stage_sources_wiring_test = analysistest.make(
    _go_macro_stage_sources_wiring_test_impl,
)
go_macro_stage_sources_positional_wiring_test = analysistest.make(
    _go_macro_stage_sources_positional_wiring_test_impl,
)
go_macro_stage_sources_rundir_wiring_test = analysistest.make(
    _go_macro_stage_sources_rundir_wiring_test_impl,
)
go_macro_stage_sources_select_wiring_test = analysistest.make(
    _go_macro_stage_sources_select_wiring_test_impl,
)
go_macro_test_optimization_linker_default_wiring_test = analysistest.make(
    _go_macro_test_optimization_linker_default_wiring_test_impl,
    config_settings = {
        "//command_line_option:compilation_mode": "opt",
    },
)
go_macro_test_optimization_linker_metadata_opt_test = analysistest.make(
    _go_macro_test_optimization_linker_metadata_true_test_impl,
    config_settings = {
        "//command_line_option:compilation_mode": "opt",
    },
)
go_macro_test_optimization_linker_metadata_default_test = analysistest.make(
    _go_macro_test_optimization_linker_metadata_false_test_impl,
)
go_macro_test_optimization_linker_metadata_dbg_test = analysistest.make(
    _go_macro_test_optimization_linker_metadata_false_test_impl,
    config_settings = {
        "//command_line_option:compilation_mode": "dbg",
    },
)
go_macro_test_optimization_linker_metadata_strip_never_test = analysistest.make(
    _go_macro_test_optimization_linker_metadata_false_test_impl,
    config_settings = {
        "//command_line_option:strip": "never",
    },
)
go_macro_test_optimization_linker_metadata_opt_out_test = analysistest.make(
    _go_macro_test_optimization_linker_metadata_false_test_impl,
)
go_macro_test_optimization_linker_opt_out_wiring_test = analysistest.make(
    _go_macro_test_optimization_linker_opt_out_wiring_test_impl,
)
go_macro_explicit_service_wiring_test = analysistest.make(
    _go_macro_explicit_service_wiring_test_impl,
)
go_macro_public_wrapper_test = analysistest.make(
    _go_macro_public_wrapper_test_impl,
)
resolve_topt_service_key_missing_failure_test = analysistest.make(
    _resolve_topt_service_key_missing_failure_test_impl,
    expect_failure = True,
)
resolve_topt_service_key_unknown_failure_test = analysistest.make(
    _resolve_topt_service_key_unknown_failure_test_impl,
    expect_failure = True,
)
reject_removed_orchestrion_mode_failure_test = analysistest.make(
    _reject_removed_orchestrion_mode_failure_test_impl,
    expect_failure = True,
)
reject_removed_orchestrion_attrs_failure_test = analysistest.make(
    _reject_removed_orchestrion_attrs_failure_test_impl,
    expect_failure = True,
)
go_macro_static_wiring_test = analysistest.make(
    _go_macro_static_wiring_test_impl,
)
go_macro_static_fallback_metadata_test = analysistest.make(
    _go_macro_static_fallback_metadata_test_impl,
)
go_macro_package_importpath_metadata_test = analysistest.make(_go_macro_package_importpath_metadata_test_impl)
go_macro_package_importpath_alias_test = analysistest.make(_go_macro_package_importpath_alias_test_impl)
go_macro_package_importpath_with_embed_test = analysistest.make(_go_macro_package_importpath_with_embed_test_impl)
go_macro_static_module_metadata_test = analysistest.make(
    _go_macro_static_module_metadata_test_impl,
)
go_macro_static_module_payloads_test = analysistest.make(
    _go_macro_static_module_payloads_test_impl,
)
go_macro_static_catalog_no_match_metadata_test = analysistest.make(
    _go_macro_static_catalog_no_match_metadata_test_impl,
)
go_macro_static_catalog_no_match_payloads_test = analysistest.make(
    _go_macro_static_catalog_no_match_payloads_test_impl,
)
go_macro_static_explicit_miss_failure_test = analysistest.make(
    _go_macro_static_explicit_miss_failure_test_impl,
    expect_failure = True,
)
go_macro_static_disabled_failure_test = analysistest.make(
    _go_macro_static_disabled_failure_test_impl,
    expect_failure = True,
)
go_macro_static_identity_mismatch_failure_test = analysistest.make(
    _go_macro_static_identity_mismatch_failure_test_impl,
    expect_failure = True,
)
wrapper_output_name_non_windows_test = analysistest.make(
    _wrapper_output_name_non_windows_test_impl,
)
wrapper_output_name_windows_test = analysistest.make(
    _wrapper_output_name_windows_test_impl,
)
windows_wrapper_uses_file_payload_mode_test = analysistest.make(
    _windows_wrapper_uses_file_payload_mode_test_impl,
    config_settings = {
        "//command_line_option:platforms": str(Label("@io_bazel_rules_go//go/toolchain:windows_amd64")),
    },
)
reject_removed_orchestrion_attrs_test = unittest.make(
    _reject_removed_orchestrion_attrs_test_impl,
)
stdlib_warmup_tags_test = unittest.make(
    _stdlib_warmup_tags_test_impl,
)
hidden_raw_tags_test = unittest.make(
    _hidden_raw_tags_test_impl,
)
test_execution_requirements_test = unittest.make(
    _test_execution_requirements_test_impl,
)
stdlib_warmup_target_has_outputs_test = analysistest.make(
    _stdlib_warmup_target_has_outputs_test_impl,
)
ddtest_wrapper_materialized_actual_non_windows_test = analysistest.make(
    _ddtest_wrapper_materialized_actual_non_windows_test_impl,
)
ddtest_wrapper_materialized_actual_windows_test = analysistest.make(
    _ddtest_wrapper_materialized_actual_windows_test_impl,
    config_settings = {
        "//command_line_option:platforms": str(Label("@io_bazel_rules_go//go/toolchain:windows_amd64")),
    },
)
