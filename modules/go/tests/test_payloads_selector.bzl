# Unless explicitly stated otherwise all files in this repository are licensed under
# the Apache 2.0 License.
#
# This product includes software developed at Datadog
# (https://www.datadoghq.com/) Copyright 2025-Present Datadog, Inc.

"""Analysis tests for topt_go_payloads_selector selection behavior."""

load("@bazel_skylib//lib:unittest.bzl", "analysistest", "asserts")
load("@datadog-rules-test-optimization-go//:topt_go_infer.bzl", "topt_go_payloads_selector")
load("@io_bazel_rules_go//go:def.bzl", "go_library")

_COMMON_MODULE_GROUPS = [
    ":module_example_com_explicit_pkg",
    ":module_example_com_embed_pkg",
    ":module_example_com_fallback_pkg",
    ":module_modules_go_tests_inferred_embed_library",
    ":module_custom_override",
]

_RUNTIME_MODULE = "domains/example/go_default_test%2etopt__raw_go_test"

def _payload_marker_impl(ctx):
    """Create a single marker file so selector choice is easy to assert."""
    out = ctx.actions.declare_file(ctx.label.name + ".payload")
    ctx.actions.write(out, ctx.attr.marker + "\n")
    return [DefaultInfo(
        files = depset([out]),
        runfiles = ctx.runfiles(files = [out]),
    )]

_payload_marker = rule(
    implementation = _payload_marker_impl,
    attrs = {
        "marker": attr.string(mandatory = True),
    },
)

def _cache_payload_impl(ctx):
    """Create a multi-file payload cache for runfiles filtering assertions."""
    manifest = ctx.actions.declare_file(ctx.label.name + "/.testoptimization/manifest.txt")
    settings = ctx.actions.declare_file(ctx.label.name + "/.testoptimization/cache/http/settings.json")
    known_tests = ctx.actions.declare_file(ctx.label.name + "/.testoptimization/module_selected/cache/http/known_tests.json")
    test_management = ctx.actions.declare_file(ctx.label.name + "/.testoptimization/module_selected/cache/http/test_management.json")
    flaky_tests = ctx.actions.declare_file(ctx.label.name + "/.testoptimization/module_selected/cache/http/flaky_tests.json")
    files = [manifest, settings, known_tests, test_management, flaky_tests]
    for file in files:
        ctx.actions.write(file, "{}\n")
    return [DefaultInfo(
        files = depset(files),
        runfiles = ctx.runfiles(files = files),
    )]

_cache_payload = rule(
    implementation = _cache_payload_impl,
)

def _module_settings_payload_impl(ctx):
    """Create a Go module group with its own settings, as the sync writes it."""
    base = ctx.label.name + "/.testoptimization/"
    files = [
        ctx.actions.declare_file(base + "manifest.txt"),
        ctx.actions.declare_file(base + "module_selected/settings.json"),
        ctx.actions.declare_file(base + "cache/http/module_selected/known_tests.json"),
        ctx.actions.declare_file(base + "cache/http/module_selected/test_management.json"),
    ]
    for file in files:
        ctx.actions.write(file, "{}\n")
    return [DefaultInfo(files = depset(files), runfiles = ctx.runfiles(files = files))]

_module_settings_payload = rule(
    implementation = _module_settings_payload_impl,
)

def selector_payload_fixture_targets():
    """Shared marker and embed fixtures used by selector tests."""
    _payload_marker(
        name = "full_payload",
        marker = "full",
    )
    _payload_marker(
        name = "module_example_com_explicit_pkg",
        marker = "module:explicit",
    )
    _payload_marker(
        name = "module_manifest_context_example_com_explicit_pkg",
        marker = "module:explicit-namespaced",
    )
    _payload_marker(
        name = "module_example_com_embed_pkg",
        marker = "module:embed",
    )
    _payload_marker(
        name = "module_example_com_fallback_pkg",
        marker = "module:fallback",
    )
    _payload_marker(
        name = "module_modules_go_tests_inferred_embed_library",
        marker = "module:inferred-embed",
    )
    _payload_marker(
        name = "module_custom_override",
        marker = "module:override",
    )
    _payload_marker(
        name = "module_runtime_fallback",
        marker = "module:runtime-fallback",
    )
    _payload_marker(
        name = "module_external_test",
        marker = "module:external-test",
    )
    _payload_marker(
        name = "module_collision_first",
        marker = "module:collision-first",
    )
    _payload_marker(
        name = "module_collision_exact",
        marker = "module:collision-exact",
    )
    _cache_payload(
        name = "module_example_com_cache_pkg",
    )
    _module_settings_payload(
        name = "module_example_com_settings_pkg",
    )
    go_library(
        name = "explicit_embed_library",
        srcs = ["selector_fixture.go"],
        importpath = "example.com/embed/pkg",
    )
    go_library(
        name = "inferred_embed_library",
        srcs = ["selector_fixture.go"],
    )

def selector_explicit_precedence_target(
        name,
        tags = None,
        module_groups = None,
        module_group_names = None):
    """explicit_importpath wins over embed-derived and fallback importpaths."""
    topt_go_payloads_selector(
        name = name,
        explicit_importpath = "example.com/explicit/pkg",
        embeds = [":explicit_embed_library"],
        fallback_importpath = "example.com/fallback/pkg",
        full_files = ":full_payload",
        module_group_names = module_group_names or [],
        module_groups = module_groups or _COMMON_MODULE_GROUPS,
        include_per_module = True,
        tags = tags,
    )

def selector_embed_precedence_target(name, tags = None):
    """embed-derived importpath wins when explicit_importpath is unset."""
    topt_go_payloads_selector(
        name = name,
        embeds = [":explicit_embed_library"],
        fallback_importpath = "example.com/fallback/pkg",
        full_files = ":full_payload",
        module_groups = _COMMON_MODULE_GROUPS,
        include_per_module = True,
        tags = tags,
    )

def selector_inferred_embed_uses_fallback_target(name, tags = None):
    """An inferred embed importpath does not override the go_test fallback."""
    topt_go_payloads_selector(
        name = name,
        embeds = [":inferred_embed_library"],
        fallback_importpath = "example.com/fallback/pkg",
        full_files = ":full_payload",
        module_groups = _COMMON_MODULE_GROUPS,
        include_per_module = True,
        tags = tags,
    )

def selector_fallback_target(name, tags = None):
    """fallback_importpath is used when explicit and embed are unavailable."""
    topt_go_payloads_selector(
        name = name,
        embeds = [],
        fallback_importpath = "example.com/fallback/pkg",
        full_files = ":full_payload",
        module_groups = _COMMON_MODULE_GROUPS,
        include_per_module = True,
        tags = tags,
    )

def selector_runtime_fallback_target(name, tags = None):
    """The Go runtime's escaped fallback identifier selects its exact group."""
    topt_go_payloads_selector(
        name = name,
        embeds = [],
        fallback_importpath = "domains/example/go_default_test.topt__raw_go_test",
        full_files = ":full_payload",
        module_group_by_identifier = {_RUNTIME_MODULE: "module_runtime_fallback"},
        module_group_names = ["module_runtime_fallback"],
        module_groups = [":module_runtime_fallback"],
        include_per_module = True,
        tags = tags,
    )

def selector_legacy_runtime_fallback_target(name, tags = None):
    """Older generated repositories still select escaped runtime labels."""
    topt_go_payloads_selector(
        name = name,
        embeds = [],
        fallback_importpath = "domains/example/go_default_test.topt__raw_go_test",
        full_files = ":full_payload",
        module_group_names = ["module_domains_example_go_default_test_2etopt__raw_go_test"],
        module_groups = [":module_runtime_fallback"],
        include_per_module = True,
        tags = tags,
    )

def selector_external_test_target(name, tags = None):
    """An external-test-only backend module remains selectable."""
    topt_go_payloads_selector(
        name = name,
        explicit_importpath = "example.com/external/pkg",
        embeds = [],
        full_files = ":full_payload",
        module_group_by_identifier = {"example.com/external/pkg_test": "module_external_test"},
        module_group_names = ["module_external_test"],
        module_groups = [":module_external_test"],
        include_per_module = True,
        tags = tags,
    )

def selector_exact_collision_target(name, tags = None):
    """The raw identifier map disambiguates colliding sanitized labels."""
    topt_go_payloads_selector(
        name = name,
        explicit_importpath = "example.com/a-b",
        embeds = [],
        full_files = ":full_payload",
        module_group_by_identifier = {
            "example.com/a-b": "module_collision_exact",
            "example.com/a_b": "module_collision_first",
        },
        module_group_names = ["module_collision_first", "module_collision_exact"],
        module_groups = [":module_collision_first", ":module_collision_exact"],
        include_per_module = True,
        tags = tags,
    )

def selector_no_match_fallback_target(name, tags = None):
    """Selector falls back to full_files when no module target matches."""
    topt_go_payloads_selector(
        name = name,
        embeds = [],
        fallback_importpath = "example.com/no-match/pkg",
        full_files = ":full_payload",
        module_groups = _COMMON_MODULE_GROUPS,
        include_per_module = True,
        tags = tags,
    )

def selector_empty_importpath_fallback_target(name, tags = None):
    """Selector falls back to full_files when all importpath sources are empty."""
    topt_go_payloads_selector(
        name = name,
        embeds = [],
        explicit_importpath = "",
        fallback_importpath = "",
        full_files = ":full_payload",
        module_groups = _COMMON_MODULE_GROUPS,
        include_per_module = True,
        tags = tags,
    )

def selector_include_disabled_target(name, tags = None):
    """Selector keeps full_files when include_per_module is disabled."""
    topt_go_payloads_selector(
        name = name,
        explicit_importpath = "example.com/explicit/pkg",
        embeds = [":explicit_embed_library"],
        fallback_importpath = "example.com/fallback/pkg",
        full_files = ":full_payload",
        module_groups = _COMMON_MODULE_GROUPS,
        include_per_module = False,
        tags = tags,
    )

def selector_override_target(name, tags = None):
    """module_label_override selects module_<override> when provided."""
    topt_go_payloads_selector(
        name = name,
        explicit_importpath = "example.com/not-used/pkg",
        embeds = [],
        fallback_importpath = "example.com/no-match/pkg",
        full_files = ":full_payload",
        module_groups = _COMMON_MODULE_GROUPS,
        include_per_module = True,
        module_label_override = "custom_override",
        tags = tags,
    )

def selector_explicit_miss_failure_target(name, tags = None):
    """Explicit importpath mismatch should fail with actionable diagnostics."""
    topt_go_payloads_selector(
        name = name,
        explicit_importpath = "example.com/explicit/missing",
        embeds = [],
        fallback_importpath = "example.com/fallback/pkg",
        full_files = ":full_payload",
        module_groups = _COMMON_MODULE_GROUPS,
        include_per_module = True,
        tags = tags,
    )

def selector_exact_catalog_miss_failure_target(name, tags = None):
    """An exact catalog miss must not fall back through sanitized labels."""
    topt_go_payloads_selector(
        name = name,
        explicit_importpath = "example.com/explicit/pkg",
        embeds = [],
        full_files = ":full_payload",
        module_group_by_identifier = {
            "example.com/different/pkg": "module_example_com_explicit_pkg",
        },
        module_group_names = ["module_example_com_explicit_pkg"],
        module_groups = [":module_example_com_explicit_pkg"],
        include_per_module = True,
        tags = tags,
    )

def selector_override_miss_failure_target(name, tags = None):
    """Override mismatch should fail with actionable diagnostics."""
    topt_go_payloads_selector(
        name = name,
        embeds = [],
        fallback_importpath = "example.com/fallback/pkg",
        full_files = ":full_payload",
        module_groups = _COMMON_MODULE_GROUPS,
        include_per_module = True,
        module_label_override = "missing_override",
        tags = tags,
    )

def selector_omits_flaky_tests_target(name, tags = None):
    """Selected Go payloads should not expose unused flaky_tests.json data."""
    topt_go_payloads_selector(
        name = name,
        explicit_importpath = "example.com/cache/pkg",
        embeds = [],
        fallback_importpath = "example.com/cache/pkg",
        full_files = ":full_payload",
        module_groups = [":module_example_com_cache_pkg"],
        include_per_module = True,
        tags = tags,
    )

def selector_module_settings_target(name, tags = None):
    """A Go module group's own settings take the canonical settings path."""
    topt_go_payloads_selector(
        name = name,
        explicit_importpath = "example.com/settings/pkg",
        embeds = [],
        fallback_importpath = "example.com/settings/pkg",
        full_files = ":full_payload",
        module_groups = [":module_example_com_settings_pkg"],
        include_per_module = True,
        tags = tags,
    )

def _has_fragment(items, fragment):
    """Implement has fragment behavior."""
    for item in items:
        if fragment in item:
            return True
    return False

def _has_suffix(items, suffix):
    """Implement has suffix behavior."""
    for item in items:
        if item.endswith(suffix):
            return True
    return False

def _assert_core_cache_symlinks(env, symlink_paths):
    """Assert canonical core payload symlinks are preserved."""
    asserts.true(
        env,
        _has_fragment(symlink_paths, "/.testoptimization/cache/http/known_tests.json"),
        "expected canonical known_tests.json symlink in paths: %s" % symlink_paths,
    )
    asserts.true(
        env,
        _has_fragment(symlink_paths, "/.testoptimization/cache/http/test_management.json"),
        "expected canonical test_management.json symlink in paths: %s" % symlink_paths,
    )

def _assert_selected(env, target, expected_fragment):
    """Implement assert selected behavior."""
    files = [f.basename for f in target[DefaultInfo].files.to_list()]
    asserts.equals(env, 1, len(files))
    asserts.true(
        env,
        _has_fragment(files, expected_fragment),
        "expected selected payload fragment '%s' in files %s" % (expected_fragment, files),
    )

def _selector_explicit_precedence_test_impl(ctx):
    """Implement selector explicit precedence test impl behavior."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    _assert_selected(env, target, "module_example_com_explicit_pkg")
    return analysistest.end(env)

def _selector_explicit_namespaced_test_impl(ctx):
    """Logical module names select physical context-namespaced labels."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    _assert_selected(env, target, "module_manifest_context_example_com_explicit_pkg")
    return analysistest.end(env)

def _selector_embed_precedence_test_impl(ctx):
    """Implement selector embed precedence test impl behavior."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    _assert_selected(env, target, "module_example_com_embed_pkg")
    return analysistest.end(env)

def _selector_inferred_embed_uses_fallback_test_impl(ctx):
    """Assert rules_go-style inferred embeds use the target fallback."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    _assert_selected(env, target, "module_example_com_fallback_pkg")
    return analysistest.end(env)

def _selector_fallback_test_impl(ctx):
    """Implement selector fallback test impl behavior."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    _assert_selected(env, target, "module_example_com_fallback_pkg")
    return analysistest.end(env)

def _selector_runtime_fallback_test_impl(ctx):
    env = analysistest.begin(ctx)
    _assert_selected(env, analysistest.target_under_test(env), "module_runtime_fallback")
    return analysistest.end(env)

def _selector_legacy_runtime_fallback_test_impl(ctx):
    env = analysistest.begin(ctx)
    _assert_selected(env, analysistest.target_under_test(env), "module_runtime_fallback")
    return analysistest.end(env)

def _selector_external_test_test_impl(ctx):
    env = analysistest.begin(ctx)
    _assert_selected(env, analysistest.target_under_test(env), "module_external_test")
    return analysistest.end(env)

def _selector_exact_collision_test_impl(ctx):
    env = analysistest.begin(ctx)
    _assert_selected(env, analysistest.target_under_test(env), "module_collision_exact")
    return analysistest.end(env)

def _selector_no_match_fallback_test_impl(ctx):
    """Implement selector no match fallback test impl behavior."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    _assert_selected(env, target, "full_payload")
    return analysistest.end(env)

def _selector_empty_importpath_fallback_test_impl(ctx):
    """Implement selector empty importpath fallback test impl behavior."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    _assert_selected(env, target, "full_payload")
    return analysistest.end(env)

def _selector_include_disabled_test_impl(ctx):
    """Implement selector include disabled test impl behavior."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    _assert_selected(env, target, "full_payload")
    return analysistest.end(env)

def _selector_override_test_impl(ctx):
    """Implement selector override test impl behavior."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    _assert_selected(env, target, "module_custom_override")
    return analysistest.end(env)

def _selector_explicit_miss_failure_test_impl(ctx):
    """Implement selector explicit mismatch failure test behavior."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "explicit module identifier")
    asserts.expect_failure(env, "Available module groups")
    return analysistest.end(env)

def _selector_exact_catalog_miss_failure_test_impl(ctx):
    """An exact raw-module catalog is authoritative when present."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "explicit module identifier")
    asserts.expect_failure(env, "Available module groups")
    return analysistest.end(env)

def _selector_override_miss_failure_test_impl(ctx):
    """Implement selector override mismatch failure test behavior."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "module_label_override")
    asserts.expect_failure(env, "Available module groups")
    return analysistest.end(env)

def _selector_omits_flaky_tests_test_impl(ctx):
    """Implement selector flaky-tests filtering behavior."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    files = [f.basename for f in target[DefaultInfo].files.to_list()]
    runfiles = [f.basename for f in target[DefaultInfo].default_runfiles.files.to_list()]
    symlink_paths = [s.path for s in target[DefaultInfo].default_runfiles.symlinks.to_list()]
    _assert_core_cache_symlinks(env, symlink_paths)
    asserts.false(env, _has_fragment(files, "flaky_tests.json"), "unexpected flaky_tests.json in files: %s" % files)
    asserts.false(env, _has_fragment(runfiles, "flaky_tests.json"), "unexpected flaky_tests.json in runfiles: %s" % runfiles)
    asserts.false(env, _has_suffix(symlink_paths, "/flaky_tests.json"), "unexpected flaky_tests.json symlink: %s" % symlink_paths)
    return analysistest.end(env)

selector_explicit_precedence_test = analysistest.make(
    _selector_explicit_precedence_test_impl,
)
selector_explicit_namespaced_test = analysistest.make(
    _selector_explicit_namespaced_test_impl,
)
selector_embed_precedence_test = analysistest.make(
    _selector_embed_precedence_test_impl,
)
selector_inferred_embed_uses_fallback_test = analysistest.make(
    _selector_inferred_embed_uses_fallback_test_impl,
)
selector_fallback_test = analysistest.make(
    _selector_fallback_test_impl,
)
selector_runtime_fallback_test = analysistest.make(
    _selector_runtime_fallback_test_impl,
)
selector_legacy_runtime_fallback_test = analysistest.make(
    _selector_legacy_runtime_fallback_test_impl,
)
selector_external_test_test = analysistest.make(
    _selector_external_test_test_impl,
)
selector_exact_collision_test = analysistest.make(
    _selector_exact_collision_test_impl,
)
selector_no_match_fallback_test = analysistest.make(
    _selector_no_match_fallback_test_impl,
)
selector_empty_importpath_fallback_test = analysistest.make(
    _selector_empty_importpath_fallback_test_impl,
)
selector_include_disabled_test = analysistest.make(
    _selector_include_disabled_test_impl,
)
selector_override_test = analysistest.make(
    _selector_override_test_impl,
)
selector_explicit_miss_failure_test = analysistest.make(
    _selector_explicit_miss_failure_test_impl,
    expect_failure = True,
)
selector_exact_catalog_miss_failure_test = analysistest.make(
    _selector_exact_catalog_miss_failure_test_impl,
    expect_failure = True,
)
selector_override_miss_failure_test = analysistest.make(
    _selector_override_miss_failure_test_impl,
    expect_failure = True,
)

def _selector_module_settings_test_impl(ctx):
    """Mini reads the selected package's settings at the manifest's cache/http path."""
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    links = {s.path: s.target_file.short_path for s in target[DefaultInfo].default_runfiles.symlinks.to_list()}
    settings = [path for path in links if path.endswith("/.testoptimization/cache/http/settings.json")]
    asserts.equals(env, 1, len(settings), "canonical settings symlinks: %s" % links)
    if settings:
        asserts.true(
            env,
            links[settings[0]].endswith("/.testoptimization/module_selected/settings.json"),
            "canonical settings point to %s" % links[settings[0]],
        )
    _assert_core_cache_symlinks(env, links.keys())
    return analysistest.end(env)

selector_module_settings_test = analysistest.make(
    _selector_module_settings_test_impl,
)
selector_omits_flaky_tests_test = analysistest.make(
    _selector_omits_flaky_tests_test_impl,
)
