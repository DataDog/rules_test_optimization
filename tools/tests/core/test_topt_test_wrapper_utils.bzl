# Unless explicitly stated otherwise all files in this repository are licensed under
# the Apache 2.0 License.
#
# This product includes software developed at Datadog
# (https://www.datadoghq.com/) Copyright 2025-Present Datadog, Inc.

"""Unit tests for the shared non-Go test wrapper helpers."""

load("@bazel_skylib//lib:unittest.bzl", "analysistest", "asserts", "unittest")
load(
    "//tools/core:topt_test_wrapper.bzl",
    "render_windows_wrapper_content_for_tests",
    "topt_test_wrapper",
)

def _windows_wrapper_uses_runfiles_resolution_test(ctx):
    """Validate Windows wrappers resolve raw executables via runfiles."""
    env = unittest.begin(ctx)
    content = render_windows_wrapper_content_for_tests(
        "src/dotnet-project/hello_test__raw_dotnet_test.dll.bat",
        "src/dotnet-project/hello_test_topt_bazel_metadata.json",
    )

    asserts.true(env, 'set "ACTUAL_RLOC=src/dotnet-project/hello_test__raw_dotnet_test.dll.bat"' in content)
    asserts.true(env, 'set "META_RLOC=src/dotnet-project/hello_test_topt_bazel_metadata.json"' in content)
    asserts.true(env, 'call :resolve_runfile "%ACTUAL_RLOC%"' in content)
    asserts.true(env, 'call :resolve_metadata "%META_RLOC%"' in content)
    asserts.true(env, ":skip_metadata_copy" in content)
    asserts.true(env, 'if not "%RUNFILES_DIR%"=="" if exist "%RUNFILES_DIR%\\%CAND_PATH%"' in content)
    asserts.true(env, 'if not "%RUNFILES_DIR%"=="" if exist "%RUNFILES_DIR%\\MANIFEST"' in content)
    asserts.true(env, 'if exist "%~f0.runfiles\\MANIFEST"' in content)
    asserts.true(env, 'if not "%RUNFILES_MANIFEST_FILE%"=="" if exist "%RUNFILES_MANIFEST_FILE%"' in content)
    asserts.true(env, 'call :try_runfile "_main/%INPUT%"' in content)
    asserts.true(env, 'call :try_metadata "_main/%INPUT%"' in content)
    asserts.true(env, 'if /I "%ACTUAL_EXT%"==".bat" goto :run_batch' in content)
    asserts.true(env, 'call "%ACTUAL%" %*' in content)
    return unittest.end(env)

windows_wrapper_uses_runfiles_resolution_test = unittest.make(_windows_wrapper_uses_runfiles_resolution_test)

_PAYLOAD_ROOT_SYMLINK = "test_optimization_data/.testoptimization/cache/http/known_tests.json"

def _payload_root_symlink_impl(ctx):
    marker = ctx.actions.declare_file(ctx.label.name + ".json")
    ctx.actions.write(marker, "{}\n")
    path = _PAYLOAD_ROOT_SYMLINK
    if ctx.attr.package_path:
        path = "%s/%s/%s" % (ctx.workspace_name, ctx.label.package, ctx.attr.package_path)
    runfiles = ctx.runfiles(root_symlinks = {path: marker})
    for dep in ctx.attr.data:
        runfiles = runfiles.merge(dep[DefaultInfo].default_runfiles)
    if not ctx.attr.executable:
        return [DefaultInfo(files = depset([marker]), runfiles = runfiles)]
    exe = ctx.actions.declare_file(ctx.label.name + ".sh")
    ctx.actions.write(exe, "#!/bin/sh\nexit 0\n", is_executable = True)
    return [DefaultInfo(files = depset([exe]), runfiles = runfiles, executable = exe)]

_payload_root_symlink = rule(
    implementation = _payload_root_symlink_impl,
    attrs = {"data": attr.label_list(), "executable": attr.bool(), "package_path": attr.string()},
)

_payload_root_symlink_executable = rule(
    implementation = _payload_root_symlink_impl,
    attrs = {"data": attr.label_list(), "executable": attr.bool(default = True), "package_path": attr.string()},
    executable = True,
)

def _full_payload_impl(ctx):
    full = ctx.actions.declare_file(ctx.label.name + "/known_tests.json")
    ctx.actions.write(full, "{}\n")
    return [DefaultInfo(files = depset([full]), runfiles = ctx.runfiles(files = [full]))]

_full_payload = rule(implementation = _full_payload_impl)

def _wrapper_keeps_own_payloads_test_impl(ctx):
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    entries = [e for e in target[DefaultInfo].default_runfiles.root_symlinks.to_list() if e.path == _PAYLOAD_ROOT_SYMLINK]
    asserts.equals(env, ["wrapper_keeps_own_payloads_own.json"], [e.target_file.basename for e in entries])

    # The raw test's Python helper keeps its generated __init__.py files.
    runfiles = target[DefaultInfo].default_runfiles
    linked = [e.path for e in runfiles.symlinks.to_list()] + ["../" + e.path for e in runfiles.root_symlinks.to_list()]
    empty_filenames = ctx.attr.raw[DefaultInfo].default_runfiles.empty_filenames.to_list()
    asserts.true(env, len(empty_filenames) > 0, "expected the Python helper to need empty files")
    asserts.equals(env, [], [path for path in empty_filenames if path not in linked])
    return analysistest.end(env)

wrapper_keeps_own_payloads_test = analysistest.make(
    _wrapper_keeps_own_payloads_test_impl,
    attrs = {"raw": attr.label(default = ":wrapper_keeps_own_payloads_raw")},
)

def wrapper_keeps_own_payloads_targets():
    """Define a wrapper whose raw test inherits a dependency's payload root symlink."""
    _payload_root_symlink_executable(
        name = "wrapper_keeps_own_payloads_raw",
        data = ["//tools/tests/python:mock_dd_server"],
        tags = ["manual"],
    )
    _payload_root_symlink(name = "wrapper_keeps_own_payloads_own", tags = ["manual"])
    topt_test_wrapper(
        name = "wrapper_keeps_own_payloads_target",
        actual = ":wrapper_keeps_own_payloads_raw",
        metadata = ":wrapper_keeps_own_payloads_own",
        payloads = [":wrapper_keeps_own_payloads_own"],
        tags = ["manual"],
    )

_FULL_PAYLOAD = "wrapper_keeps_full_payloads_own/known_tests.json"

def _wrapper_keeps_full_payloads_test_impl(ctx):
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    runfiles = target[DefaultInfo].default_runfiles
    path = "%s/%s/%s" % (ctx.workspace_name, ctx.label.package, _FULL_PAYLOAD)
    asserts.equals(env, [], [e.target_file.basename for e in runfiles.root_symlinks.to_list() if e.path == path])
    asserts.equals(env, [ctx.label.package + "/" + _FULL_PAYLOAD], [f.short_path for f in runfiles.files.to_list() if f.short_path.endswith(_FULL_PAYLOAD)])
    return analysistest.end(env)

wrapper_keeps_full_payloads_test = analysistest.make(_wrapper_keeps_full_payloads_test_impl)

def wrapper_keeps_full_payloads_targets():
    """Define a wrapper with full payloads whose raw test inherits a root symlink over them."""
    _payload_root_symlink_executable(
        name = "wrapper_keeps_full_payloads_raw",
        package_path = _FULL_PAYLOAD,
        tags = ["manual"],
    )
    _full_payload(name = "wrapper_keeps_full_payloads_own", tags = ["manual"])
    topt_test_wrapper(
        name = "wrapper_keeps_full_payloads_target",
        actual = ":wrapper_keeps_full_payloads_raw",
        metadata = ":wrapper_keeps_own_payloads_own",
        payloads = [":wrapper_keeps_full_payloads_own"],
        tags = ["manual"],
    )
