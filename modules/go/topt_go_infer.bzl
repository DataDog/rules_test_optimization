# Unless explicitly stated otherwise all files in this repository are licensed under
# the Apache 2.0 License.
#
# This product includes software developed at Datadog
# (https://www.datadoghq.com/) Copyright 2025-Present Datadog, Inc.

"""Starlark helpers to infer Go importpath via rules_go providers.

This file provides:
- An aspect that reads an embedded go_library's explicit importpath
  (matching rules_go's logic).
- A rule that uses that aspect result to choose the correct per-module
  filegroup from the synced repository and expose those files as runfiles.

Why this rule/aspect exists:
- A macro alone cannot reliably inspect provider values from dependencies.
- By using an aspect + analysis-time rule, selection follows Bazel's normal
  analysis graph and remains cache/incrementality friendly.

Selection model:
1) explicit importpath (highest precedence)
2) inferred importpath from embed providers
3) fallback importpath supplied by caller
4) module label sanitization + lookup against `module_<label>` targets
5) fallback to full bundle when no module match exists

Maintenance notes:
- This file belongs to the Go companion module and is the only place that
  should read rules_go providers for orchestration selection.
- Keep provider access defensive (`getattr` / `hasattr`) because rules_go
  provider internals can vary across versions.
- Explicit selector inputs should fail fast when they cannot map to any
  exported `module_<sanitized>` filegroup; inferred/fallback paths still use
  the safe full-bundle fallback.
"""

load("@datadog-rules-test-optimization//tools/core:common_utils.bzl", "fail_with_prefix")
load(
    "@datadog-rules-test-optimization//tools/core:test_optimization_repository_state.bzl",
    "TestOptimizationRepositoryStateInfo",
)
load(
    "@datadog-rules-test-optimization//tools/core:topt_selection_utils.bzl",
    "select_module_group_name",
    "selected_payload_runfiles",
    "summarize_module_groups",
)

# In rules_go v0.51+, GoLibrary and GoSource were merged into GoInfo.
# GoArchive still exists separately.
load("@io_bazel_rules_go//go:def.bzl", "GoArchive", "GoInfo")
load(":topt_go_ddtest_repository.bzl", "DDTEST_RELEASE")

_select_module_group_name = select_module_group_name
_selected_payload_runfiles = selected_payload_runfiles

# Public alias for unit tests.
select_module_group_name_for_tests = _select_module_group_name

# Bazel's Starlark has no ord(): index every Latin-1 character by its byte.
_BYTES = (
    "\000\001\002\003\004\005\006\007\010\011\012\013\014\015\016\017" +
    "\020\021\022\023\024\025\026\027\030\031\032\033\034\035\036\037" +
    "\040\041\042\043\044\045\046\047\050\051\052\053\054\055\056\057" +
    "\060\061\062\063\064\065\066\067\070\071\072\073\074\075\076\077" +
    "\100\101\102\103\104\105\106\107\110\111\112\113\114\115\116\117" +
    "\120\121\122\123\124\125\126\127\130\131\132\133\134\135\136\137" +
    "\140\141\142\143\144\145\146\147\150\151\152\153\154\155\156\157" +
    "\160\161\162\163\164\165\166\167\170\171\172\173\174\175\176\177" +
    "\200\201\202\203\204\205\206\207\210\211\212\213\214\215\216\217" +
    "\220\221\222\223\224\225\226\227\230\231\232\233\234\235\236\237" +
    "\240\241\242\243\244\245\246\247\250\251\252\253\254\255\256\257" +
    "\260\261\262\263\264\265\266\267\270\271\272\273\274\275\276\277" +
    "\300\301\302\303\304\305\306\307\310\311\312\313\314\315\316\317" +
    "\320\321\322\323\324\325\326\327\330\331\332\333\334\335\336\337" +
    "\340\341\342\343\344\345\346\347\350\351\352\353\354\355\356\357" +
    "\360\361\362\363\364\365\366\367\370\371\372\373\374\375\376\377"
)

_BYTE_ESCAPES = {
    _BYTES[code]: "%" + "0123456789abcdef"[code // 16] + "0123456789abcdef"[code % 16]
    for code in range(256)
    if code <= 0x20 or code >= 0x7f or _BYTES[code] in "%\""
}

def _go_path_to_prefix(importpath):
    """Mirror Go's objabi.PathToPrefix symbol-prefix escaping.

    Go escapes, as %xx with lowercase hex, every byte that is a control
    character or space, '%', '"', or 0x7f and above, and periods only in the
    last path segment. Bazel reads BUILD files as Latin-1, so each character
    of a non-ASCII label is one UTF-8 byte here, as it is for Go.
    """
    slash = importpath.rfind("/")
    out = []
    for index, char in enumerate(importpath.elems()):
        if char == "." and index > slash:
            out.append("%2e")
        else:
            out.append(_BYTE_ESCAPES.get(char, char))
    return "".join(out)

def _go_runtime_module_identifiers(importpath):
    """Return package identifiers a rules_go test binary may emit."""
    if not importpath:
        return []
    base = _go_path_to_prefix(importpath)
    return [base, base + "_test"]

go_runtime_module_identifiers_for_tests = _go_runtime_module_identifiers

def _select_go_module_group_name(importpath, module_group_by_identifier, module_group_names, include_per_module):
    """Select an exact backend module identifier without reversing labels."""
    if not include_per_module:
        return ""
    available = {name: True for name in module_group_names}
    for identifier in _go_runtime_module_identifiers(importpath):
        name = module_group_by_identifier.get(identifier)
        if name and available.get(name):
            return name
    return ""

def _resolved_importpath(explicit_importpath, embeds, fallback_importpath):
    """Resolve the effective importpath and record which source supplied it."""
    if explicit_importpath:
        return explicit_importpath, "explicit"

    for dep in embeds:
        if ToptGoImportpathInfo in dep:
            ip = dep[ToptGoImportpathInfo].importpath or ""
            if ip:
                return ip, "inferred"

    if fallback_importpath:
        return fallback_importpath, "fallback"

    return "", "empty"

def _resolve_payload_selection(ctx):
    """Resolve importpath and module-selection details for payload wiring."""
    ip, importpath_source = _resolved_importpath(
        ctx.attr.explicit_importpath or "",
        ctx.attr.embeds,
        ctx.attr.fallback_importpath or "",
    )

    if ctx.attr.repository_state:
        state = ctx.attr.repository_state[TestOptimizationRepositoryStateInfo]
        _validate_static_repository_state(ctx, state)
        module_group_names = state.module_group_names
        module_group_by_identifier = state.module_group_by_identifier
        module_files_by_name = state.module_files_by_name
        runtime_module_path = state.runtime_module_path
    else:
        runtime_module_path = ctx.attr.runtime_module_path
        module_group_names = ctx.attr.module_group_names
        module_group_by_identifier = ctx.attr.module_group_by_identifier
        if module_group_names:
            if len(module_group_names) != len(ctx.attr.module_groups):
                fail("module_group_names must contain one entry per module_groups entry")
        else:
            module_group_names = [m.label.name for m in ctx.attr.module_groups]
        module_files_by_name = {
            module_group_names[index]: ctx.attr.module_groups[index][DefaultInfo].files
            for index in range(len(module_group_names))
        }
    within_module = bool(ip and runtime_module_path) and (
        ip == runtime_module_path or ip.startswith(runtime_module_path + "/")
    )
    strict_selection = ctx.attr.include_per_module and len(module_group_names) > 0 and (
        bool(ctx.attr.explicit_importpath) or bool(ctx.attr.module_label_override)
    )
    if ctx.attr.module_label_override:
        selected_name = _select_module_group_name(
            ip,
            module_group_names,
            ctx.attr.include_per_module,
            ctx.attr.module_label_override,
            fail_on_miss = strict_selection,
            failure_context = "topt_go_payloads_selector",
        )
    else:
        selected_name = _select_go_module_group_name(
            ip,
            module_group_by_identifier,
            module_group_names,
            ctx.attr.include_per_module,
        )
        if not selected_name and not module_group_by_identifier:
            # Generated repositories from older releases do not export the raw
            # identifier map. Try the same Go runtime identifiers against their
            # historical sanitized target names before using the full bundle.
            for identifier in _go_runtime_module_identifiers(ip):
                selected_name = _select_module_group_name(
                    identifier,
                    module_group_names,
                    ctx.attr.include_per_module,
                )
                if selected_name:
                    break
        if not selected_name and strict_selection and not within_module:
            fail_with_prefix(
                "topt_go_payloads_selector",
                (
                    "explicit module identifier '%s' did not match any runtime module identifier (%s). " +
                    "Available module groups: %s"
                ) % (
                    ip,
                    ", ".join(_go_runtime_module_identifiers(ip)),
                    summarize_module_groups(module_group_names),
                ),
            )

    chosen_files = module_files_by_name.get(selected_name) if selected_name else None

    if chosen_files != None:
        selection = "module_override" if ctx.attr.module_label_override else "module"
    elif ctx.attr.include_per_module and len(module_group_names) > 0:
        selection = "full_bundle_importpath_miss" if within_module else "full_bundle_no_match"
    else:
        selection = "full_bundle_disabled"

    return struct(
        importpath = ip,
        importpath_source = importpath_source,
        runtime_module_path = runtime_module_path,
        selected_name = selected_name or "",
        chosen_files = chosen_files,
        selection = selection,
    )

def _validate_static_repository_state(ctx, state):
    """Fail closed when a local descriptor disagrees with its sync repository."""
    if not state.enabled:
        reason = state.disabled_reason or "repository synchronization is disabled"
        fail("topt_go_payloads_selector: selected Test Optimization repository %r is disabled: %s" % (state.repo_name, reason))
    if state.repo_name != ctx.attr.expected_repo_name:
        fail("topt_go_payloads_selector: repository identity mismatch: descriptor=%r repository=%r" % (ctx.attr.expected_repo_name, state.repo_name))
    if state.service_name != ctx.attr.expected_service_name:
        fail("topt_go_payloads_selector: service identity mismatch for repository %r: descriptor=%r repository=%r" % (state.repo_name, ctx.attr.expected_service_name, state.service_name))
    if state.runtime_name != "go":
        fail("topt_go_payloads_selector: repository %r has runtime %r; expected %r" % (state.repo_name, state.runtime_name, "go"))
    if state.runtime_module_path != ctx.attr.expected_runtime_module_path:
        fail("topt_go_payloads_selector: runtime module mismatch for repository %r: descriptor=%r repository=%r" % (state.repo_name, ctx.attr.expected_runtime_module_path, state.runtime_module_path))
    if state.runtime_module_included and not ctx.attr.runtime_module:
        fail("topt_go_payloads_selector: repository %r reports an included runtime module but exposes no stable runtime-module target" % state.repo_name)

# Provider carrying the inferred importpath string
ToptGoImportpathInfo = provider(
    doc = "Provider carrying the inferred Go package importpath from rules_go.",
    fields = {"importpath": "Go package importpath"},
)

ToptGoBazelMetadataInfo = provider(
    doc = "Provider carrying the metadata map emitted by topt_go_bazel_metadata.",
    fields = {"metadata": "JSON-serializable Bazel metadata map"},
)

def _importpath_aspect_impl(target, ctx):
    """Aspect to discover the Go importpath.

    Strategy:
    - If this target provides GoInfo (formerly GoLibrary), read its importpath.
    - Else, if this target provides GoArchive, read its importpath.
    - Else, if rule has an explicit importpath attribute, use it.
    - Else, report no explicit embed importpath so the caller can use the
      label-derived go_test fallback.
    """

    # rules_go only inherits an embedded library's importpath when that path
    # was explicit. Inferred embed paths are ignored and the go_test label is
    # used instead.
    if GoInfo in target:
        info = target[GoInfo]
        ip = getattr(info, "importpath", None)
        if getattr(info, "pathtype", None) == "explicit" and type(ip) == type("") and ip:
            return [ToptGoImportpathInfo(importpath = ip)]

    # Fallback: GoArchive may carry importpath
    if GoArchive in target:
        arch = target[GoArchive]
        ip = getattr(arch, "importpath", None)

        # Some versions nest importpath under a 'source' or 'library' field
        if (not ip) and hasattr(arch, "source"):
            ip = getattr(arch.source, "importpath", None)
        if (not ip) and hasattr(arch, "library"):
            ip = getattr(arch.library, "importpath", None)
        if getattr(arch, "pathtype", None) == "explicit" and type(ip) == type("") and ip:
            return [ToptGoImportpathInfo(importpath = ip)]

    # Explicit attribute on some go_* rules
    if hasattr(ctx, "rule") and hasattr(ctx.rule.attr, "importpath"):
        ip = ctx.rule.attr.importpath
        if type(ip) == type("") and ip:
            return [ToptGoImportpathInfo(importpath = ip)]

    # No information found at this node
    return []

_importpath_aspect = aspect(
    implementation = _importpath_aspect_impl,
)

def _topt_go_payloads_selector_impl(ctx):
    """Rule implementation that exposes selected payload files as runfiles.

    This keeps selection logic in analysis phase while presenting a simple
    `DefaultInfo` data target for consuming macros (`dd_topt_go_test`).
    """

    # Decide which payload files to expose as runfiles based on the inferred importpath.
    # This rule deliberately returns a plain DefaultInfo so downstream macros
    # can treat it like a normal data dependency.
    selection = _resolve_payload_selection(ctx)

    # Fallback to the full bundle when no per-module group matches.
    # This avoids surprising build/test failures when module mapping drifts.
    source_files = selection.chosen_files
    if source_files == None:
        source_files = ctx.attr.full_files[DefaultInfo].files

    # Rebuild runfiles here so the main workspace controls the canonical
    # manifest-adjacent paths that downstream test code reads at runtime.
    payload = _selected_payload_runfiles(
        source_files.to_list(),
        include_flaky_tests = False,
    )
    return [DefaultInfo(
        files = depset(payload.files),
        runfiles = ctx.runfiles(
            files = payload.files,
            root_symlinks = payload.root_symlinks,
            symlinks = payload.symlinks,
        ),
    )]

def _topt_go_bazel_metadata_impl(ctx):
    """Emit a single JSON file with Bazel-owned Go target metadata."""
    selection = _resolve_payload_selection(ctx)
    out = ctx.actions.declare_file(ctx.label.name + ".json")
    sdk = ctx.toolchains["@io_bazel_rules_go//go:toolchain"].sdk

    metadata = {
        "bazel.package": ctx.attr.bazel_package,
        "bazel.target": ctx.attr.bazel_target,
        "bazel.test_optimization.repo_name": ctx.attr.repo_name,
        "bazel.test_optimization.service_name": ctx.attr.service_name,
        "bazel.test_optimization.runtime_name": "go",
        "bazel.go.importpath": selection.importpath,
        "bazel.go.importpath_source": selection.importpath_source,
        "bazel.go.runtime_module_path": selection.runtime_module_path,
        "bazel.go.payload_selection": selection.selection,
        "bazel.go.attr.cgo": ctx.attr.cgo,
        "bazel.go.attr.pure": ctx.attr.pure,
        "bazel.go.attr.race": ctx.attr.race,
        "bazel.go.attr.msan": ctx.attr.msan,
        "bazel.go.attr.linkmode": ctx.attr.linkmode,
        "bazel.go.test_binary_linker_optimization": ctx.attr.test_binary_linker_optimization,
        # The instrumentation that built this test: the pinned ddtest release
        # and the SDK that the transition selected.
        "bazel.go.instrumentation.backend": "ddtest",
        "bazel.go.instrumentation.version": DDTEST_RELEASE.runtime_version,
        "bazel.go.instrumentation.release": DDTEST_RELEASE.tag,
        "bazel.go.instrumentation.contract": int(DDTEST_RELEASE.contract),
        "bazel.go.sdk.name": DDTEST_RELEASE.sdk_name,
    }
    if getattr(sdk, "version", None):
        metadata["bazel.go.sdk.version"] = sdk.version
    if ctx.attr.goos:
        metadata["bazel.go.attr.goos"] = ctx.attr.goos
    if ctx.attr.goarch:
        metadata["bazel.go.attr.goarch"] = ctx.attr.goarch

    ctx.actions.write(
        output = out,
        content = json.encode(metadata) + "\n",
    )
    return [
        DefaultInfo(files = depset([out]), runfiles = ctx.runfiles(files = [out])),
        ToptGoBazelMetadataInfo(metadata = metadata),
    ]

topt_go_payloads_selector = rule(
    implementation = _topt_go_payloads_selector_impl,
    attrs = {
        # The libraries embedded by the go_test; the aspect walks these to find importpath.
        "embeds": attr.label_list(aspects = [_importpath_aspect]),

        # Optional importpath explicitly set on go_test; takes precedence.
        "explicit_importpath": attr.string(),

        # Optional fallback importpath when providers are not available.
        "fallback_importpath": attr.string(),

        # The aggregate filegroup with all JSONs (fallback)
        "full_files": attr.label(),

        # All per-module filegroups (e.g., @repo//:module_<sanitized>)
        "module_groups": attr.label_list(),

        # Optional logical names parallel to module_groups for namespaced repos.
        "module_group_names": attr.string_list(),

        # Exact raw backend identifier -> logical module group mapping.
        "module_group_by_identifier": attr.string_dict(),
        "runtime_module_path": attr.string(),

        # Whether to prefer per-module files when available
        "include_per_module": attr.bool(default = True),

        # Optional override for the sanitized module label suffix
        "module_label_override": attr.string(),

        # Static local descriptor state. Dynamic exports leave these empty and
        # retain the existing per-module selection behavior above.
        "repository_state": attr.label(providers = [TestOptimizationRepositoryStateInfo]),
        "runtime_module": attr.label(),
        "expected_repo_name": attr.string(),
        "expected_service_name": attr.string(),
        "expected_runtime_module_path": attr.string(),
    },
)

topt_go_bazel_metadata = rule(
    implementation = _topt_go_bazel_metadata_impl,
    attrs = {
        "embeds": attr.label_list(aspects = [_importpath_aspect]),
        "explicit_importpath": attr.string(),
        "fallback_importpath": attr.string(),
        "module_group_names": attr.string_list(),
        "module_group_by_identifier": attr.string_dict(),
        "runtime_module_path": attr.string(),
        "module_groups": attr.label_list(),
        "include_per_module": attr.bool(default = True),
        "module_label_override": attr.string(),
        "repository_state": attr.label(providers = [TestOptimizationRepositoryStateInfo]),
        "runtime_module": attr.label(),
        "expected_repo_name": attr.string(),
        "expected_service_name": attr.string(),
        "expected_runtime_module_path": attr.string(),
        "bazel_package": attr.string(mandatory = True),
        "bazel_target": attr.string(mandatory = True),
        "repo_name": attr.string(mandatory = True),
        "service_name": attr.string(mandatory = True),
        "cgo": attr.bool(default = False),
        "pure": attr.string(default = "auto"),
        "race": attr.string(default = "auto"),
        "msan": attr.string(default = "auto"),
        "linkmode": attr.string(default = "auto"),
        "goos": attr.string(),
        "goarch": attr.string(),
        "test_binary_linker_optimization": attr.bool(default = False),
    },
    toolchains = ["@io_bazel_rules_go//go:toolchain"],
)
