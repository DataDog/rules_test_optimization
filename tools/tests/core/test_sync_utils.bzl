# Unless explicitly stated otherwise all files in this repository are licensed under
# the Apache 2.0 License.
#
# This product includes software developed at Datadog
# (https://www.datadoghq.com/) Copyright 2025-Present Datadog, Inc.

"""Unit tests for sync utility helpers."""

load("@bazel_skylib//lib:unittest.bzl", "analysistest", "asserts", "unittest")
load(
    "//tools/core:test_optimization_sync.bzl",
    "all_sync_env_keys_for_tests",
    "append_telemetry_count_for_tests",
    "append_telemetry_distribution_for_tests",
    "apply_dd_git_overrides_for_tests",
    "apply_github_event_payload_for_tests",
    "build_context_tags_for_tests",
    "build_module_group_by_identifier_for_tests",
    "build_module_group_members_for_tests",
    "build_module_label_map_for_tests",
    "build_settings_response_tags_for_tests",
    "build_unix_read_abs_file_command_for_tests",
    "build_windows_read_abs_file_command_for_tests",
    "canonicalize_test_management_response_for_tests",
    "collect_env_for_tests",
    "collect_env_from_environ_for_tests",
    "collect_flaky_tests_modules_for_tests",
    "collect_known_tests_modules_for_tests",
    "collect_test_management_modules_for_tests",
    "compute_dd_api_base_for_tests",
    "count_flaky_tests_response_tests_for_tests",
    "count_known_tests_response_tests_for_tests",
    "count_test_management_response_tests_for_tests",
    "decode_json_object_or_fail_for_tests",
    "detect_go_module_path_for_tests",
    "detect_runtime_module_path_for_tests",
    "dirname_for_tests",
    "first_env_for_tests",
    "first_env_from_environ_for_tests",
    "fnv1a_32_for_tests",
    "go_settings_for_tests",
    "http_execute_timeout_buffer_seconds_for_tests",
    "http_execute_timeout_seconds_for_tests",
    "http_max_time_seconds_for_tests",
    "http_retry_attempts_for_tests",
    "http_retry_delay_seconds_for_tests",
    "load_github_event_payload_for_tests",
    "merge_known_tests_pages_for_tests",
    "missing_required_git_metadata_for_tests",
    "new_telemetry_facts_for_tests",
    "nonreproducible_repository_metadata_for_tests",
    "normalize_out_dir_or_fail_for_tests",
    "normalize_ref_for_tests",
    "parse_curl_time_ms_for_tests",
    "parse_go_module_path_for_tests",
    "partition_unix_headers_for_tests",
    "populate_local_git_metadata_for_tests",
    "record_sync_extension_repo_owner_or_fail_for_tests",
    "redact_url_userinfo_for_tests",
    "render_export_bzl_for_tests",
    "render_module_runfiles_bzl_for_tests",
    "resolve_dd_api_base_for_tests",
    "runtime_module_path_from_environ_for_tests",
    "sanitize_repository_url_for_tests",
    "set_context_tag_from_env_for_tests",
    "split_flaky_tests_by_module_for_tests",
    "split_known_tests_by_module_for_tests",
    "split_test_management_by_module_for_tests",
)
load(
    "//tools/tests:example_stub_repo.bzl",
    "bzl_string_literal_for_tests",
    "render_stub_build_for_tests",
    "render_stub_context_for_tests",
    "render_stub_export_for_tests",
    "render_stub_telemetry_facts_for_tests",
    "stub_manifest_content_for_tests",
)

def _contains_stripped_line(lines, expected):
    for line in lines:
        if line.strip() == expected:
            return True
    return False

def _test_management_response_id_canonicalization_test(ctx):
    """Equivalent responses remain byte-identical despite opaque API ids."""
    env = unittest.begin(ctx)
    attributes = {
        "modules": {
            "example.com/pkg": {
                "suite": {
                    "tests": {
                        "test": {"properties": {"quarantined": True}},
                    },
                },
            },
        },
    }
    first = {
        "data": {
            "id": "first-request-id",
            "type": "ci_app_libraries_tests",
            "attributes": attributes,
        },
    }
    second = {
        "data": {
            "id": "second-request-id",
            "type": "ci_app_libraries_tests",
            "attributes": attributes,
        },
    }

    first_normalized = canonicalize_test_management_response_for_tests(first)
    second_normalized = canonicalize_test_management_response_for_tests(second)
    asserts.equals(env, json.encode(first_normalized), json.encode(second_normalized))
    asserts.equals(env, "1", first_normalized["data"]["id"])
    asserts.equals(env, "first-request-id", first["data"]["id"])

    without_id = {"data": {"attributes": attributes}}
    asserts.equals(
        env,
        without_id,
        canonicalize_test_management_response_for_tests(without_id),
    )
    return unittest.end(env)

def _known_tests_pages_merge_test(ctx):
    """Known-tests pages merge into one response in the unpaginated shape."""
    env = unittest.begin(ctx)
    first = {
        "data": {
            "id": "page-1",
            "type": "ci_app_libraries_tests",
            "attributes": {
                "tests": {
                    "module-a": {"suite_a": ["TestOne"]},
                },
                "page_info": {"cursor": "c1", "size": 1, "has_next": True},
            },
        },
    }
    second = {
        "data": {
            "id": "page-2",
            "type": "ci_app_libraries_tests",
            "attributes": {
                "tests": {
                    "module-a": {"suite_a": ["TestTwo"], "suite_b": ["TestThree"]},
                    "module-b": {"suite_c": ["TestFour"]},
                },
                "page_info": {"cursor": "c2", "size": 3, "has_next": False},
            },
        },
    }
    asserts.equals(
        env,
        {
            "data": {
                "id": "page-1",
                "type": "ci_app_libraries_tests",
                "attributes": {
                    "tests": {
                        "module-a": {"suite_a": ["TestOne", "TestTwo"], "suite_b": ["TestThree"]},
                        "module-b": {"suite_c": ["TestFour"]},
                    },
                },
            },
        },
        merge_known_tests_pages_for_tests([first, second]),
    )
    asserts.equals(
        env,
        "c1",
        first["data"]["attributes"]["page_info"]["cursor"],
        "merging must not change the pages",
    )

    # A malformed module is left out rather than merged as an empty one.
    asserts.equals(
        env,
        {"module_a": {"suite": ["TestOne"]}},
        merge_known_tests_pages_for_tests([
            {"data": {"attributes": {"tests": {"module-a": None, "module_a": {"suite": ["TestOne"]}}}}},
        ])["data"]["attributes"]["tests"],
    )

    # An unpaginated response keeps its shape, including maps of test names.
    unpaginated = {"data": {"attributes": {"tests": {"module": {"suite": {"TestOne": {}}}}}}}
    asserts.equals(env, unpaginated, merge_known_tests_pages_for_tests([unpaginated]))
    asserts.equals(
        env,
        {"module": {"suite": {"TestOne": {}, "TestTwo": {}}}},
        merge_known_tests_pages_for_tests([
            unpaginated,
            {"data": {"attributes": {"tests": {"module": {"suite": {"TestTwo": {}}}}}}},
        ])["data"]["attributes"]["tests"],
    )

    # Pages without tests add nothing, and a response without data is kept as is.
    asserts.equals(
        env,
        {"data": {"attributes": {"tests": {"module": {"suite": ["TestOne"]}}}}},
        merge_known_tests_pages_for_tests([
            {"data": {"attributes": {"tests": {"module": {"suite": ["TestOne"]}}, "page_info": {"cursor": "c", "has_next": True}}}},
            {"data": {"attributes": {"page_info": {"has_next": False}}}},
            {"data": []},
        ]),
    )
    asserts.equals(env, {"errors": []}, merge_known_tests_pages_for_tests([{"errors": []}]))
    return unittest.end(env)

def _fake_read_ctx(file_map):
    """Build a minimal fake ctx that supports path/read for parser helpers."""

    def _path(path):
        return path

    def _read(path):
        return file_map.get(path, "")

    return struct(
        path = _path,
        read = _read,
    )

def _fake_git_ctx(workspace_root, command_map, file_map = None):
    """Build a fake repository ctx for local git metadata tests."""
    files = file_map or {}
    watched = []

    def _path(path):
        return struct(
            path = path,
            exists = path in files,
            is_dir = files.get(path) == "<dir>",
        )

    def _read(path):
        return files.get(path.path, "")

    def _watch(path):
        watched.append(path.path)

    def _execute(args, timeout = 10):
        key = " ".join(args[3:])
        value = command_map.get(key)
        if value == None:
            return struct(return_code = 1, stdout = "", stderr = "missing command")
        return struct(return_code = 0, stdout = value, stderr = "")

    return struct(
        os = struct(name = "linux", environ = {}),
        workspace_root = workspace_root,
        path = _path,
        read = _read,
        watch = _watch,
        execute = _execute,
        watched = watched,
    )

def _fake_module_path_ctx(environ):
    """Build a fake repository ctx for module-path precedence tests."""

    def _execute(args, timeout = 10):
        return struct(return_code = 1, stdout = "", stderr = "unexpected execute")

    return struct(
        os = struct(name = "linux", environ = environ),
        workspace_root = "",
        execute = _execute,
    )

def _nonreproducible_repository_metadata_test(ctx):
    """Live sync results are metadata, never repository attribute overrides."""
    env = unittest.begin(ctx)
    calls = []

    def _repo_metadata(reproducible):
        calls.append(reproducible)
        return struct(reproducible = reproducible)

    metadata = nonreproducible_repository_metadata_for_tests(struct(
        repo_metadata = _repo_metadata,
    ))
    asserts.equals(env, [False], calls)
    asserts.false(env, metadata.reproducible)

    # Bazel versions before repository_ctx.repo_metadata remain supported.
    asserts.equals(
        env,
        None,
        nonreproducible_repository_metadata_for_tests(struct()),
    )
    return unittest.end(env)

def _dd_site_normalization_test(ctx):
    """Validate DD_SITE normalization into canonical API base URL."""
    env = unittest.begin(ctx)
    asserts.equals(env, "https://api.datadoghq.com", compute_dd_api_base_for_tests("datadoghq.com"))
    asserts.equals(env, "https://api.datadoghq.com", compute_dd_api_base_for_tests("app.datadoghq.com"))
    asserts.equals(env, "https://api.datadoghq.com", compute_dd_api_base_for_tests("api.datadoghq.com"))
    asserts.equals(env, "https://api.datadoghq.com", compute_dd_api_base_for_tests("https://app.datadoghq.com"))
    asserts.equals(env, "https://api.us5.datadoghq.com", compute_dd_api_base_for_tests("https://api.us5.datadoghq.com/"))
    asserts.equals(env, "https://api.datadoghq.com", compute_dd_api_base_for_tests(""))
    asserts.equals(env, "https://api.datadoghq.com", compute_dd_api_base_for_tests("   "))
    asserts.equals(env, "https://api.datadoghq.com", compute_dd_api_base_for_tests("https://api.datadoghq.com/path"))
    asserts.equals(env, "https://api.datadoghq.eu", compute_dd_api_base_for_tests("http://app.datadoghq.eu/foo"))
    return unittest.end(env)

def _resolve_dd_api_base_test(ctx):
    """Validate DD_TEST_OPTIMIZATION_AGENTLESS_URL override precedence."""
    env = unittest.begin(ctx)

    # Ensure overrides take precedence over DD_SITE-derived defaults.
    asserts.equals(
        env,
        "https://api.datadoghq.com",
        resolve_dd_api_base_for_tests("datadoghq.com", ""),
    )
    asserts.equals(
        env,
        "https://api.datadoghq.com",
        resolve_dd_api_base_for_tests("app.datadoghq.com", None),
    )
    asserts.equals(
        env,
        "https://example.com",
        resolve_dd_api_base_for_tests("datadoghq.com", "https://example.com"),
    )
    asserts.equals(
        env,
        "https://example.com",
        resolve_dd_api_base_for_tests("datadoghq.com", "https://example.com/"),
    )

    # None/empty inputs should still resolve to the default site endpoint.
    asserts.equals(
        env,
        "https://api.datadoghq.com",
        resolve_dd_api_base_for_tests(None, None),
    )
    asserts.equals(
        env,
        "https://api.datadoghq.com",
        resolve_dd_api_base_for_tests(None, ""),
    )
    return unittest.end(env)

def _redact_url_userinfo_test(ctx):
    """Validate URL userinfo redaction used by sync logging/error paths."""
    env = unittest.begin(ctx)
    asserts.equals(
        env,
        "https://api.datadoghq.com/v1/test",
        redact_url_userinfo_for_tests("https://user:pass@api.datadoghq.com/v1/test"),
    )
    asserts.equals(
        env,
        "https://api.datadoghq.com?x=1",
        redact_url_userinfo_for_tests("https://token@api.datadoghq.com?x=1"),
    )
    asserts.equals(
        env,
        "https://api.datadoghq.com",
        redact_url_userinfo_for_tests("https://api.datadoghq.com"),
    )
    asserts.equals(
        env,
        "not-a-url",
        redact_url_userinfo_for_tests("not-a-url"),
    )
    asserts.equals(env, "", redact_url_userinfo_for_tests(""))
    return unittest.end(env)

def _module_label_map_collision_test(ctx):
    """Validate deterministic dedup when module labels collide."""
    env = unittest.begin(ctx)
    label_map = build_module_label_map_for_tests(["Foo-Bar"], ["Foo_Bar"])
    asserts.equals(env, 2, len(label_map))
    label_a = label_map.get("Foo-Bar")
    label_b = label_map.get("Foo_Bar")
    asserts.true(env, label_a != None)
    asserts.true(env, label_b != None)
    asserts.true(env, label_a != label_b)

    # Ensure ordering of inputs does not change the mapping
    label_map_rev = build_module_label_map_for_tests(["Foo_Bar"], ["Foo-Bar"])
    asserts.equals(env, label_a, label_map_rev.get("Foo-Bar"))
    asserts.equals(env, label_b, label_map_rev.get("Foo_Bar"))

    # Multiple collisions should dedup deterministically
    multi = build_module_label_map_for_tests(["a-b", "a_b"], ["a b"])
    asserts.equals(env, 3, len(multi))
    labels = [multi.get("a-b"), multi.get("a_b"), multi.get("a b")]
    asserts.true(env, labels[0] != labels[1])
    asserts.true(env, labels[0] != labels[2])
    asserts.true(env, labels[1] != labels[2])
    return unittest.end(env)

def _module_label_map_empty_inputs_test(ctx):
    """Validate empty/None module lists do not produce label entries."""
    env = unittest.begin(ctx)
    asserts.equals(env, {}, build_module_label_map_for_tests([], []))
    asserts.equals(env, {}, build_module_label_map_for_tests(None, []))
    asserts.equals(env, {}, build_module_label_map_for_tests([], None))
    asserts.equals(env, {}, build_module_label_map_for_tests(None, None))
    return unittest.end(env)

def _normalize_ref_test(ctx):
    """Validate ref-prefix normalization helper."""
    env = unittest.begin(ctx)
    asserts.equals(env, "main", normalize_ref_for_tests("refs/heads/main"))
    asserts.equals(env, "v1.2.3", normalize_ref_for_tests("refs/tags/v1.2.3"))
    asserts.equals(env, "feature/foo", normalize_ref_for_tests("origin/feature/foo"))
    asserts.equals(env, "main", normalize_ref_for_tests("origin/refs/heads/main"))
    asserts.equals(env, "main", normalize_ref_for_tests("refs/remotes/origin/main"))
    asserts.equals(env, "main", normalize_ref_for_tests("main"))
    asserts.equals(env, "", normalize_ref_for_tests(""))
    return unittest.end(env)

def _normalize_ref_edge_cases_test(ctx):
    """Validate additional refs/heads and refs/tags normalization paths."""
    env = unittest.begin(ctx)
    asserts.equals(env, "feature/test", normalize_ref_for_tests("refs/heads/feature/test"))
    asserts.equals(env, "release/v2", normalize_ref_for_tests("refs/tags/release/v2"))
    asserts.equals(env, "release/v3", normalize_ref_for_tests("origin/refs/tags/release/v3"))
    asserts.equals(env, "hotfix", normalize_ref_for_tests("refs/remotes/origin/hotfix"))
    return unittest.end(env)

def _sanitize_repository_url_test(ctx):
    """Validate repository URL userinfo stripping behavior."""
    env = unittest.begin(ctx)
    asserts.equals(
        env,
        "https://github.com/org/repo.git",
        sanitize_repository_url_for_tests("https://token@github.com/org/repo.git"),
    )
    asserts.equals(
        env,
        "https://host/repo.git",
        sanitize_repository_url_for_tests("https://user@domain:pass@host/repo.git"),
    )
    asserts.equals(
        env,
        "https://host/repo.git",
        sanitize_repository_url_for_tests("https://user:pa@ss@host/repo.git"),
    )
    asserts.equals(
        env,
        "git@github.com:org/repo.git",
        sanitize_repository_url_for_tests("git@github.com:org/repo.git"),
    )
    asserts.equals(env, "", sanitize_repository_url_for_tests(""))
    return unittest.end(env)

def _first_env_from_environ_test(ctx):
    """Validate dict-based first-non-empty environment lookup."""
    env = unittest.begin(ctx)
    vals = {
        "FIRST": "",
        "SECOND": "chosen",
        "THIRD": "backup",
    }
    asserts.equals(env, "chosen", first_env_from_environ_for_tests(vals, ["FIRST", "SECOND", "THIRD"]))
    asserts.equals(env, "", first_env_from_environ_for_tests(vals, ["MISSING_A", "MISSING_B"]))
    return unittest.end(env)

def _first_env_ctx_test(ctx):
    """Validate ctx-based first-non-empty environment lookup."""
    env = unittest.begin(ctx)
    fake_ctx = struct(os = struct(environ = {
        "A": "",
        "B": "value-b",
    }))
    asserts.equals(env, "value-b", first_env_for_tests(fake_ctx, ["A", "B"]))
    asserts.equals(env, "", first_env_for_tests(fake_ctx, ["X", "Y"]))
    return unittest.end(env)

def _local_git_metadata_fills_empty_fields_test(ctx):
    """Validate local git fallback fills only missing settings metadata."""
    env = unittest.begin(ctx)
    repo = "/tmp/repo"
    fake_ctx = _fake_git_ctx(
        repo,
        {
            "config --get remote.origin.url": "https://token@github.com/DataDog/example.git\n",
            "rev-parse --verify HEAD": "abc123\n",
            "symbolic-ref --quiet --short HEAD": "feature/local\n",
            "log -1 --date=iso-strict --pretty=%s abc123": "subject\n",
            "log -1 --date=iso-strict --pretty=%an abc123": "Author\n",
            "log -1 --date=iso-strict --pretty=%ae abc123": "author@example.com\n",
            "log -1 --date=iso-strict --pretty=%aI abc123": "2026-04-25T00:00:00Z\n",
            "log -1 --date=iso-strict --pretty=%cn abc123": "Committer\n",
            "log -1 --date=iso-strict --pretty=%ce abc123": "committer@example.com\n",
            "log -1 --date=iso-strict --pretty=%cI abc123": "2026-04-25T00:00:01Z\n",
        },
        {
            repo + "/.git": "<dir>",
            repo + "/.git/HEAD": "ref: refs/heads/feature/local\n",
            repo + "/.git/config": "[remote \"origin\"]\n",
            repo + "/.git/refs/heads/feature/local": "abc123\n",
        },
    )
    env_data = {
        "repository_url": "",
        "branch": "",
        "tag": "",
        "sha": "",
        "head_sha": "",
        "commit_message": "",
        "commit_author_name": "",
        "commit_author_email": "",
        "commit_author_date": "",
        "commit_committer_name": "",
        "commit_committer_email": "",
        "commit_committer_date": "",
        "head_message": "",
        "head_author_name": "",
        "head_author_email": "",
        "head_author_date": "",
        "head_committer_name": "",
        "head_committer_email": "",
        "head_committer_date": "",
    }
    populate_local_git_metadata_for_tests(fake_ctx, env_data)
    asserts.equals(env, "https://github.com/DataDog/example.git", env_data.get("repository_url"))
    asserts.equals(env, "feature/local", env_data.get("branch"))
    asserts.equals(env, "abc123", env_data.get("sha"))
    asserts.equals(env, "abc123", env_data.get("head_sha"))
    asserts.equals(env, "subject", env_data.get("commit_message"))
    asserts.true(env, repo + "/.git/refs/heads/feature/local" in fake_ctx.watched)
    return unittest.end(env)

def _local_git_metadata_preserves_existing_fields_test(ctx):
    """Validate fallback does not overwrite provider or explicit metadata."""
    env = unittest.begin(ctx)
    repo = "/tmp/repo"
    fake_ctx = _fake_git_ctx(
        repo,
        {
            "config --get remote.origin.url": "https://github.com/DataDog/local.git\n",
            "rev-parse --verify HEAD": "localsha\n",
            "symbolic-ref --quiet --short HEAD": "local-branch\n",
        },
        {repo + "/.git": "<dir>"},
    )
    env_data = {
        "repository_url": "https://github.com/DataDog/provider.git",
        "branch": "provider-branch",
        "tag": "",
        "sha": "providersha",
        "head_sha": "",
    }
    populate_local_git_metadata_for_tests(fake_ctx, env_data)
    asserts.equals(env, "https://github.com/DataDog/provider.git", env_data.get("repository_url"))
    asserts.equals(env, "provider-branch", env_data.get("branch"))
    asserts.equals(env, "providersha", env_data.get("sha"))
    asserts.equals(env, "providersha", env_data.get("head_sha"))
    return unittest.end(env)

def _local_git_metadata_detached_head_has_no_branch_test(ctx):
    """Validate detached HEAD does not synthesize a fake backend branch."""
    env = unittest.begin(ctx)
    repo = "/tmp/repo"
    fake_ctx = _fake_git_ctx(
        repo,
        {
            "config --get remote.origin.url": "https://github.com/DataDog/example.git\n",
            "rev-parse --verify HEAD": "abc123\n",
        },
        {
            repo + "/.git": "<dir>",
            repo + "/.git/HEAD": "abc123\n",
        },
    )
    env_data = {
        "repository_url": "",
        "branch": "",
        "tag": "",
        "sha": "",
        "head_sha": "",
    }
    populate_local_git_metadata_for_tests(fake_ctx, env_data)
    asserts.equals(env, "", env_data.get("branch"))
    asserts.equals(env, "abc123", env_data.get("sha"))
    asserts.equals(env, ["branch_or_tag/DD_GIT_BRANCH or DD_GIT_TAG"], missing_required_git_metadata_for_tests(env_data))
    return unittest.end(env)

def _required_git_metadata_missing_fields_test(ctx):
    """Validate strict-mode missing-field reporting."""
    env = unittest.begin(ctx)
    asserts.equals(
        env,
        [
            "repository_url/DD_GIT_REPOSITORY_URL",
            "branch_or_tag/DD_GIT_BRANCH or DD_GIT_TAG",
            "sha/DD_GIT_COMMIT_SHA",
        ],
        missing_required_git_metadata_for_tests({}),
    )
    asserts.equals(
        env,
        [],
        missing_required_git_metadata_for_tests({
            "repository_url": "https://github.com/DataDog/example.git",
            "branch": "main",
            "sha": "abc123",
        }),
    )
    asserts.equals(
        env,
        [],
        missing_required_git_metadata_for_tests({
            "repository_url": "https://github.com/DataDog/example.git",
            "tag": "v1.2.3",
            "sha": "abc123",
        }),
    )
    return unittest.end(env)

def _apply_dd_git_overrides_test(ctx):
    """Validate DD_GIT_* override precedence + normalization behavior."""
    env = unittest.begin(ctx)
    data = {
        "repository_url": "https://github.com/original/repo.git",
        "branch": "refs/heads/main",
        "tag": "",
        "sha": "original-sha",
        "head_sha": "",
        "commit_message": "",
        "head_message": "",
        "commit_author_name": "",
        "commit_author_email": "",
        "commit_author_date": "",
        "commit_committer_name": "",
        "commit_committer_email": "",
        "commit_committer_date": "",
        "head_author_name": "",
        "head_author_email": "",
        "head_author_date": "",
        "head_committer_name": "",
        "head_committer_email": "",
        "head_committer_date": "",
        "pr_base_branch": "",
        "pr_base_branch_sha": "",
        "pr_base_branch_head_sha": "",
        "pr_number": "",
    }
    apply_dd_git_overrides_for_tests(data, {
        "DD_GIT_REPOSITORY_URL": "https://token@github.com/override/repo.git",
        "DD_GIT_BRANCH": "refs/remotes/origin/release",
        "DD_GIT_TAG": "refs/tags/v2.0.0",
        "DD_GIT_COMMIT_SHA": "override-sha",
        "DD_GIT_HEAD_COMMIT": "override-head",
        "DD_GIT_COMMIT_MESSAGE": "override-message",
        "DD_GIT_HEAD_MESSAGE": "override-head-message",
        "DD_GIT_COMMIT_AUTHOR_NAME": "Author Name",
        "DD_GIT_COMMIT_AUTHOR_EMAIL": "author@example.com",
        "DD_GIT_COMMIT_AUTHOR_DATE": "2026-03-27T11:31:46+01:00",
        "DD_GIT_COMMIT_COMMITTER_NAME": "Committer Name",
        "DD_GIT_COMMIT_COMMITTER_EMAIL": "committer@example.com",
        "DD_GIT_COMMIT_COMMITTER_DATE": "2026-03-27T11:35:00+01:00",
        "DD_GIT_HEAD_AUTHOR_NAME": "Head Author",
        "DD_GIT_HEAD_AUTHOR_EMAIL": "head-author@example.com",
        "DD_GIT_HEAD_AUTHOR_DATE": "2026-03-27T11:36:00+01:00",
        "DD_GIT_HEAD_COMMITTER_NAME": "Head Committer",
        "DD_GIT_HEAD_COMMITTER_EMAIL": "head-committer@example.com",
        "DD_GIT_HEAD_COMMITTER_DATE": "2026-03-27T11:37:00+01:00",
        "DD_GIT_PR_BASE_BRANCH": "refs/remotes/origin/main",
        "DD_GIT_PR_BASE_BRANCH_SHA": "base-sha",
        "DD_GIT_PR_BASE_BRANCH_HEAD_SHA": "base-head-sha",
        "DD_PR_NUMBER": "42",
    })
    asserts.equals(env, "https://github.com/override/repo.git", data.get("repository_url"))
    asserts.equals(env, "release", data.get("branch"))
    asserts.equals(env, "v2.0.0", data.get("tag"))
    asserts.equals(env, "override-sha", data.get("sha"))
    asserts.equals(env, "override-head", data.get("head_sha"))
    asserts.equals(env, "override-message", data.get("commit_message"))
    asserts.equals(env, "override-head-message", data.get("head_message"))
    asserts.equals(env, "Author Name", data.get("commit_author_name"))
    asserts.equals(env, "author@example.com", data.get("commit_author_email"))
    asserts.equals(env, "2026-03-27T11:31:46+01:00", data.get("commit_author_date"))
    asserts.equals(env, "Committer Name", data.get("commit_committer_name"))
    asserts.equals(env, "committer@example.com", data.get("commit_committer_email"))
    asserts.equals(env, "2026-03-27T11:35:00+01:00", data.get("commit_committer_date"))
    asserts.equals(env, "Head Author", data.get("head_author_name"))
    asserts.equals(env, "head-author@example.com", data.get("head_author_email"))
    asserts.equals(env, "2026-03-27T11:36:00+01:00", data.get("head_author_date"))
    asserts.equals(env, "Head Committer", data.get("head_committer_name"))
    asserts.equals(env, "head-committer@example.com", data.get("head_committer_email"))
    asserts.equals(env, "2026-03-27T11:37:00+01:00", data.get("head_committer_date"))
    asserts.equals(env, "main", data.get("pr_base_branch"))
    asserts.equals(env, "base-sha", data.get("pr_base_branch_sha"))
    asserts.equals(env, "base-head-sha", data.get("pr_base_branch_head_sha"))
    asserts.equals(env, "42", data.get("pr_number"))
    return unittest.end(env)

def _set_context_tag_from_env_test(ctx):
    """Validate optional context tag extraction from environment."""
    env = unittest.begin(ctx)
    tags = {}
    set_context_tag_from_env_for_tests({"FOO": "bar"}, tags, "FOO", "foo.tag")
    set_context_tag_from_env_for_tests({"EMPTY": ""}, tags, "EMPTY", "empty.tag")
    set_context_tag_from_env_for_tests({}, tags, "MISSING", "missing.tag")
    asserts.equals(env, "bar", tags.get("foo.tag"))
    asserts.equals(env, None, tags.get("empty.tag"))
    asserts.equals(env, None, tags.get("missing.tag"))
    return unittest.end(env)

def _collect_env_from_environ_provider_mapping_test(ctx):
    """Validate provider extraction and DD_* override precedence."""
    env = unittest.begin(ctx)

    github = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "GITHUB_SHA": "abc123",
        "GITHUB_REPOSITORY": "org/repo",
        "GITHUB_SERVER_URL": "https://github.example",
        "GITHUB_REF": "refs/heads/main",
    }, None)
    asserts.equals(env, "github", github.get("ci_provider_name"))
    asserts.equals(env, "https://github.example/org/repo.git", github.get("repository_url"))
    asserts.equals(env, "main", github.get("branch"))
    asserts.equals(env, "abc123", github.get("sha"))
    asserts.equals(env, "unnamed-service", github.get("service"))

    github_pr = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "GITHUB_SHA": "def456",
        "GITHUB_REPOSITORY": "org/repo",
        "GITHUB_SERVER_URL": "https://github.example",
        "GITHUB_REF": "refs/pull/42/merge",
        "GITHUB_HEAD_REF": "feature/pr-branch",
    }, None)
    asserts.equals(env, "github", github_pr.get("ci_provider_name"))
    asserts.equals(env, "feature/pr-branch", github_pr.get("branch"))
    asserts.equals(env, "def456", github_pr.get("sha"))

    github_base_ref = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "GITHUB_SHA": "def456",
        "GITHUB_REPOSITORY": "org/repo",
        "GITHUB_SERVER_URL": "https://github.example",
        "GITHUB_REF": "refs/pull/42/merge",
        "GITHUB_HEAD_REF": "feature/pr-branch",
        "GITHUB_BASE_REF": "refs/heads/main",
    }, None)
    asserts.equals(env, "github", github_base_ref.get("ci_provider_name"))
    asserts.equals(env, "main", github_base_ref.get("pr_base_branch"))

    github_event = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "GITHUB_SHA": "11223344",
        "GITHUB_REPOSITORY": "org/repo",
        "GITHUB_SERVER_URL": "https://github.example",
        "GITHUB_REF": "refs/pull/42/merge",
        "GITHUB_BASE_REF": "refs/heads/main",
    }, None, json.encode({
        "number": 42,
        "pull_request": {
            "head": {
                "sha": "head-sha-42",
            },
            "base": {
                "ref": "release/1.2",
                "sha": "base-head-sha-42",
            },
        },
    }))
    asserts.equals(env, "github", github_event.get("ci_provider_name"))
    asserts.equals(env, "head-sha-42", github_event.get("head_sha"))
    asserts.equals(env, "release/1.2", github_event.get("pr_base_branch"))
    asserts.equals(env, "base-head-sha-42", github_event.get("pr_base_branch_head_sha"))
    asserts.equals(env, "42", github_event.get("pr_number"))

    github_tag = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "GITHUB_SHA": "ffeeddcc",
        "GITHUB_REPOSITORY": "org/repo",
        "GITHUB_SERVER_URL": "https://github.example",
        "GITHUB_REF": "refs/tags/v1.2.3",
    }, None)
    asserts.equals(env, "github", github_tag.get("ci_provider_name"))
    asserts.equals(env, "v1.2.3", github_tag.get("tag"))
    asserts.equals(env, "ffeeddcc", github_tag.get("sha"))

    overridden = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "DD_SERVICE": "service-from-env",
        "GITHUB_SHA": "abc123",
        "GITHUB_REPOSITORY": "org/repo",
        "GITHUB_REF": "refs/heads/main",
        "DD_GIT_REPOSITORY_URL": "https://override/repo.git",
        "DD_GIT_BRANCH": "refs/remotes/origin/release",
        "DD_GIT_COMMIT_SHA": "deadbeef",
    }, "service-from-attr")
    asserts.equals(env, "service-from-attr", overridden.get("service"))
    asserts.equals(env, "https://override/repo.git", overridden.get("repository_url"))
    asserts.equals(env, "release", overridden.get("branch"))
    asserts.equals(env, "deadbeef", overridden.get("sha"))

    overridden_with_token = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "GITHUB_SHA": "abc123",
        "GITHUB_REPOSITORY": "org/repo",
        "GITHUB_REF": "refs/heads/main",
        "DD_GIT_REPOSITORY_URL": "https://token@override/repo.git",
    }, None)
    asserts.equals(env, "https://override/repo.git", overridden_with_token.get("repository_url"))

    appveyor = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "APPVEYOR": "True",
        "APPVEYOR_REPO_PROVIDER": "github",
        "APPVEYOR_REPO_NAME": "team/repo",
        "APPVEYOR_REPO_COMMIT": "cafebabe",
        "APPVEYOR_PULL_REQUEST_HEAD_REPO_BRANCH": "refs/heads/pr-branch",
        "APPVEYOR_REPO_BRANCH": "refs/heads/fallback",
    }, None)
    asserts.equals(env, "appveyor", appveyor.get("ci_provider_name"))
    asserts.equals(env, "https://github.com/team/repo.git", appveyor.get("repository_url"))
    asserts.equals(env, "pr-branch", appveyor.get("branch"))
    asserts.equals(env, "cafebabe", appveyor.get("sha"))

    buildkite = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "BUILDKITE": "true",
        "BUILDKITE_REPO": "https://buildkite.example/org/repo.git",
        "BUILDKITE_BRANCH": "refs/heads/release",
        "BUILDKITE_COMMIT": "beadfeed",
    }, None)
    asserts.equals(env, "buildkite", buildkite.get("ci_provider_name"))
    asserts.equals(env, "https://buildkite.example/org/repo.git", buildkite.get("repository_url"))
    asserts.equals(env, "release", buildkite.get("branch"))
    asserts.equals(env, "beadfeed", buildkite.get("sha"))

    gitlab = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "GITLAB_CI": "true",
        "CI_REPOSITORY_URL": "https://gitlab.example/org/repo.git",
        "CI_COMMIT_BRANCH": "refs/heads/main",
        "CI_COMMIT_SHA": "f00dbabe",
        "CI_COMMIT_AUTHOR": "Jane Doe <jane@example.com>",
        "CI_COMMIT_TIMESTAMP": "2026-03-27T12:00:00Z",
    }, None)
    asserts.equals(env, "gitlab", gitlab.get("ci_provider_name"))
    asserts.equals(env, "https://gitlab.example/org/repo.git", gitlab.get("repository_url"))
    asserts.equals(env, "main", gitlab.get("branch"))
    asserts.equals(env, "f00dbabe", gitlab.get("sha"))
    asserts.equals(env, "Jane Doe", gitlab.get("commit_author_name"))
    asserts.equals(env, "jane@example.com", gitlab.get("commit_author_email"))
    asserts.equals(env, "2026-03-27T12:00:00Z", gitlab.get("commit_author_date"))

    jenkins = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "JENKINS_URL": "https://jenkins.example/",
        "GIT_URL": "https://github.example/org/repo.git",
        "GIT_BRANCH": "refs/heads/dev",
        "GIT_COMMIT": "00112233",
    }, None)
    asserts.equals(env, "jenkins", jenkins.get("ci_provider_name"))
    asserts.equals(env, "https://github.example/org/repo.git", jenkins.get("repository_url"))
    asserts.equals(env, "dev", jenkins.get("branch"))
    asserts.equals(env, "00112233", jenkins.get("sha"))

    azure = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "TF_BUILD": "True",
        "BUILD_REPOSITORY_URI": "https://dev.azure.com/org/repo",
        "BUILD_SOURCEVERSION": "aabbccdd",
        "BUILD_SOURCEBRANCH": "refs/heads/main",
        "BUILD_SOURCEVERSIONMESSAGE": "merge commit",
    }, None)
    asserts.equals(env, "azurepipelines", azure.get("ci_provider_name"))
    asserts.equals(env, "https://dev.azure.com/org/repo", azure.get("repository_url"))
    asserts.equals(env, "main", azure.get("branch"))
    asserts.equals(env, "aabbccdd", azure.get("sha"))

    bitbucket = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "BITBUCKET_COMMIT": "11223344",
        "BITBUCKET_REPO_SLUG": "team/repo",
        "BITBUCKET_BRANCH": "refs/heads/feature/bb",
    }, None)
    asserts.equals(env, "bitbucket", bitbucket.get("ci_provider_name"))
    asserts.equals(env, "https://bitbucket.org/team/repo.git", bitbucket.get("repository_url"))
    asserts.equals(env, "feature/bb", bitbucket.get("branch"))
    asserts.equals(env, "11223344", bitbucket.get("sha"))

    buddy = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "BUDDY": "true",
        "BUDDY_SCM_URL": "https://github.example/org/repo.git",
        "BUDDY_EXECUTION_REVISION": "cafed00d",
        "BUDDY_EXECUTION_BRANCH": "refs/heads/buddy",
    }, None)
    asserts.equals(env, "buddy", buddy.get("ci_provider_name"))
    asserts.equals(env, "https://github.example/org/repo.git", buddy.get("repository_url"))
    asserts.equals(env, "buddy", buddy.get("branch"))
    asserts.equals(env, "cafed00d", buddy.get("sha"))

    circle = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "CIRCLECI": "true",
        "CIRCLE_REPOSITORY_URL": "https://github.com/org/repo.git",
        "CIRCLE_SHA1": "ccddeeff",
        "CIRCLE_BRANCH": "refs/heads/circle-main",
    }, None)
    asserts.equals(env, "circleci", circle.get("ci_provider_name"))
    asserts.equals(env, "https://github.com/org/repo.git", circle.get("repository_url"))
    asserts.equals(env, "circle-main", circle.get("branch"))
    asserts.equals(env, "ccddeeff", circle.get("sha"))

    teamcity = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "TEAMCITY_VERSION": "2025.01",
        "GIT_URL": "https://tc.example/org/repo.git",
        "GIT_COMMIT": "feed1234",
        "GIT_BRANCH": "refs/heads/tc-branch",
    }, None)
    asserts.equals(env, "teamcity", teamcity.get("ci_provider_name"))
    asserts.equals(env, "", teamcity.get("repository_url"))
    asserts.equals(env, "", teamcity.get("branch"))
    asserts.equals(env, "", teamcity.get("sha"))

    travis = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "TRAVIS": "true",
        "TRAVIS_REPO_SLUG": "org/repo",
        "TRAVIS_COMMIT": "77889900",
        "TRAVIS_PULL_REQUEST_BRANCH": "refs/heads/pr-branch",
    }, None)
    asserts.equals(env, "travisci", travis.get("ci_provider_name"))
    asserts.equals(env, "https://github.com/org/repo.git", travis.get("repository_url"))
    asserts.equals(env, "pr-branch", travis.get("branch"))
    asserts.equals(env, "77889900", travis.get("sha"))

    bitrise = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "BITRISE_BUILD_SLUG": "build-slug",
        "BITRISE_GIT_REPOSITORY_URL": "https://github.com/org/repo.git",
        "BITRISE_GIT_COMMIT": "1234abcd",
        "BITRISE_GIT_BRANCH": "refs/heads/bitrise-main",
    }, None)
    asserts.equals(env, "bitrise", bitrise.get("ci_provider_name"))
    asserts.equals(env, "https://github.com/org/repo.git", bitrise.get("repository_url"))
    asserts.equals(env, "bitrise-main", bitrise.get("branch"))
    asserts.equals(env, "1234abcd", bitrise.get("sha"))

    codefresh = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "CF_BUILD_ID": "build-1",
        "CF_BRANCH": "refs/heads/cf-main",
        "CF_REVISION": "cf-rev-1234",
        "CF_REPO_OWNER": "cf-org",
        "CF_REPO_NAME": "cf-repo",
    }, None)
    asserts.equals(env, "codefresh", codefresh.get("ci_provider_name"))
    asserts.equals(env, "cf-main", codefresh.get("branch"))
    asserts.equals(env, "", codefresh.get("sha"))
    asserts.equals(env, "", codefresh.get("repository_url"))

    codebuild = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "CODEBUILD_INITIATOR": "codepipeline/repo",
        "CODEBUILD_SOURCE_REPO_URL": "https://github.com/org/repo.git",
        "CODEBUILD_RESOLVED_SOURCE_VERSION": "abcdef12",
        "CODEBUILD_WEBHOOK_HEAD_REF": "refs/heads/cb-main",
    }, None)
    asserts.equals(env, "awscodepipeline", codebuild.get("ci_provider_name"))
    asserts.equals(env, "", codebuild.get("repository_url"))
    asserts.equals(env, "", codebuild.get("branch"))
    asserts.equals(env, "", codebuild.get("sha"))

    drone = collect_env_from_environ_for_tests({
        "DD_SITE": "datadoghq.com",
        "DRONE": "true",
        "DRONE_GIT_HTTP_URL": "https://github.com/org/repo.git",
        "DRONE_COMMIT_SHA": "beefbeef",
        "DRONE_BRANCH": "refs/heads/drone-main",
        "DRONE_COMMIT_MESSAGE": "drone message",
    }, None)
    asserts.equals(env, "drone", drone.get("ci_provider_name"))
    asserts.equals(env, "https://github.com/org/repo.git", drone.get("repository_url"))
    asserts.equals(env, "drone-main", drone.get("branch"))
    asserts.equals(env, "beefbeef", drone.get("sha"))
    return unittest.end(env)

def _collect_env_from_environ_empty_test(ctx):
    """Validate empty/minimal env mapping returns stable defaults."""
    env = unittest.begin(ctx)
    empty = collect_env_from_environ_for_tests({}, None)
    asserts.equals(env, "", empty.get("ci_provider_name"))
    asserts.equals(env, "", empty.get("repository_url"))
    asserts.equals(env, "", empty.get("branch"))
    asserts.equals(env, "", empty.get("sha"))
    asserts.equals(env, "unnamed-service", empty.get("service"))
    asserts.equals(env, "CI", empty.get("environment"))
    return unittest.end(env)

def _collect_env_ctx_wrapper_test(ctx):
    """Validate repository-context wrapper delegates to environ collector."""
    env = unittest.begin(ctx)
    fake_ctx = struct(
        os = struct(environ = {
            "DD_SITE": "datadoghq.com",
            "GITHUB_SHA": "abc999",
            "GITHUB_REPOSITORY": "org/repo",
            "GITHUB_REF": "refs/heads/main",
        }),
        attr = struct(service = "svc-from-ctx"),
    )
    collected = collect_env_for_tests(fake_ctx)
    asserts.equals(env, "svc-from-ctx", collected.get("service"))
    asserts.equals(env, "github", collected.get("ci_provider_name"))
    asserts.equals(env, "abc999", collected.get("sha"))
    return unittest.end(env)

def _collect_env_ctx_git_fallback_test(ctx):
    """Validate missing GitHub commit metadata falls back to workspace git data."""
    env = unittest.begin(ctx)

    git_outputs = {
        ("merge-sha", "%s"): "Merge head-sha into base-sha",
        ("merge-sha", "%an"): "Tony Redondo",
        ("merge-sha", "%ae"): "tonyredondo@gmail.com",
        ("merge-sha", "%aI"): "2026-04-09T17:50:56Z",
        ("merge-sha", "%cn"): "GitHub",
        ("merge-sha", "%ce"): "noreply@github.com",
        ("merge-sha", "%cI"): "2026-04-09T17:50:56Z",
        ("head-sha", "%s"): "Pin rules_test_optimization to rebased rules_go fork",
        ("head-sha", "%an"): "Tony Redondo",
        ("head-sha", "%ae"): "tonyredondo@gmail.com",
        ("head-sha", "%aI"): "2026-04-09T17:48:12Z",
        ("head-sha", "%cn"): "Tony Redondo",
        ("head-sha", "%ce"): "tonyredondo@gmail.com",
        ("head-sha", "%cI"): "2026-04-09T17:48:12Z",
    }

    def _execute(args, timeout = 0):
        if args[:3] != ["git", "-C", "/workspace/repo"]:
            fail("unexpected execute args: %s" % args)
        if len(args) != 8 or args[3:6] != ["log", "-1", "--date=iso-strict"]:
            fail("unexpected git args: %s" % args)
        pretty = args[6].replace("--pretty=", "", 1)
        revision = args[7]
        value = git_outputs.get((revision, pretty))
        if value == None:
            return struct(return_code = 1, stdout = "", stderr = "missing")
        return struct(return_code = 0, stdout = value + "\n", stderr = "")

    fake_ctx = struct(
        execute = _execute,
        os = struct(environ = {
            "GITHUB_SHA": "merge-sha",
            "GITHUB_REPOSITORY": "org/repo",
            "GITHUB_REF": "refs/pull/31/merge",
            "GITHUB_BASE_REF": "main",
            "GITHUB_WORKSPACE": "/workspace/repo",
            "DD_GIT_HEAD_COMMIT": "head-sha",
        }),
        attr = struct(service = "svc-from-ctx"),
    )
    collected = collect_env_for_tests(fake_ctx)
    asserts.equals(env, "Merge head-sha into base-sha", collected.get("commit_message"))
    asserts.equals(env, "Tony Redondo", collected.get("commit_author_name"))
    asserts.equals(env, "tonyredondo@gmail.com", collected.get("commit_author_email"))
    asserts.equals(env, "2026-04-09T17:50:56Z", collected.get("commit_author_date"))
    asserts.equals(env, "GitHub", collected.get("commit_committer_name"))
    asserts.equals(env, "noreply@github.com", collected.get("commit_committer_email"))
    asserts.equals(env, "2026-04-09T17:50:56Z", collected.get("commit_committer_date"))
    asserts.equals(env, "Pin rules_test_optimization to rebased rules_go fork", collected.get("head_message"))
    asserts.equals(env, "Tony Redondo", collected.get("head_author_name"))
    asserts.equals(env, "tonyredondo@gmail.com", collected.get("head_author_email"))
    asserts.equals(env, "2026-04-09T17:48:12Z", collected.get("head_author_date"))
    asserts.equals(env, "Tony Redondo", collected.get("head_committer_name"))
    asserts.equals(env, "tonyredondo@gmail.com", collected.get("head_committer_email"))
    asserts.equals(env, "2026-04-09T17:48:12Z", collected.get("head_committer_date"))
    return unittest.end(env)

def _load_github_event_payload_ctx_test(ctx):
    """Validate event-payload loading accepts the file-read helper contract."""
    env = unittest.begin(ctx)

    def _execute(cmd):
        rendered = " ".join(cmd)
        if "Test-Path -LiteralPath" in rendered:
            return struct(return_code = 0, stdout = "True", stderr = "")
        if "Get-Content -Raw -LiteralPath" in rendered:
            return struct(
                return_code = 0,
                stdout = json.encode({
                    "number": 42,
                    "pull_request": {
                        "head": {"sha": "head-sha-42"},
                        "base": {
                            "ref": "release/1.2",
                            "sha": "base-head-sha-42",
                        },
                    },
                }),
                stderr = "",
            )
        fail("unexpected execute command: %s" % rendered)

    fake_ctx = struct(
        execute = _execute,
        os = struct(environ = {
            "ComSpec": "C:\\Windows\\System32\\cmd.exe",
            "GITHUB_EVENT_PATH": "C:/tmp/github_event.json",
        }),
    )
    payload = load_github_event_payload_for_tests(fake_ctx)
    asserts.true(env, payload != None)

    env_data = {
        "head_sha": "",
        "pr_base_branch": "",
        "pr_base_branch_head_sha": "",
        "pr_number": "",
        "repository_url": "https://github.example/org/repo.git",
        "sha": "merge-sha",
    }
    apply_github_event_payload_for_tests(env_data, payload)
    asserts.equals(env, "head-sha-42", env_data.get("head_sha"))
    asserts.equals(env, "release/1.2", env_data.get("pr_base_branch"))
    asserts.equals(env, "base-head-sha-42", env_data.get("pr_base_branch_head_sha"))
    asserts.equals(env, "42", env_data.get("pr_number"))
    return unittest.end(env)

def _apply_github_event_payload_defensive_test(ctx):
    """Validate non-PR GitHub event payloads leave existing metadata intact."""
    env = unittest.begin(ctx)
    env_data = {
        "repository_url": "https://github.example/org/repo.git",
        "sha": "merge-sha",
        "pr_base_branch": "main",
    }
    apply_github_event_payload_for_tests(env_data, json.encode({"workflow_run": {"id": 1}}))
    asserts.equals(env, "https://github.example/org/repo.git", env_data.get("repository_url"))
    asserts.equals(env, "merge-sha", env_data.get("sha"))
    asserts.equals(env, "main", env_data.get("pr_base_branch"))
    return unittest.end(env)

def _sync_environment_keys_allowlist_test(ctx):
    """Validate the repository-rule environ contract includes parity inputs."""
    env = unittest.begin(ctx)
    for key in [
        "DD_GIT_COMMIT_AUTHOR_NAME",
        "DD_GIT_COMMIT_COMMITTER_EMAIL",
        "DD_GIT_HEAD_COMMITTER_DATE",
        "DD_GIT_PR_BASE_BRANCH_HEAD_SHA",
        "DD_PR_NUMBER",
        "GITHUB_EVENT_PATH",
        "GITHUB_BASE_REF",
        "GITHUB_RUN_ATTEMPT",
        "CI_COMMIT_AUTHOR",
        "CI_COMMIT_TIMESTAMP",
        "CI_MERGE_REQUEST_DIFF_BASE_SHA",
        "BUILDKITE_BUILD_AUTHOR",
        "BITRISE_GIT_REPOSITORY_URL",
        "SYSTEM_PULLREQUEST_TARGETBRANCH",
        "CODEBUILD_INITIATOR",
    ]:
        asserts.true(env, key in all_sync_env_keys_for_tests, "missing allowlisted env key: %s" % key)
    return unittest.end(env)

def _read_abs_file_command_escaping_test(ctx):
    """Validate read-command construction escapes single quotes safely."""
    env = unittest.begin(ctx)
    unix_cmd = build_unix_read_abs_file_command_for_tests("/tmp/it's/test.txt")
    asserts.true(env, "'\\''" in unix_cmd)
    asserts.true(env, unix_cmd.startswith("cat '"))

    ps_cmd = build_windows_read_abs_file_command_for_tests("C:\\tmp\\it's\\file.txt")
    asserts.true(env, "''" in ps_cmd)
    asserts.true(env, "$p = '" in ps_cmd)
    asserts.true(env, "Get-Content -Raw -LiteralPath $p" in ps_cmd)
    return unittest.end(env)

def _parse_go_module_path_test(ctx):
    """Validate go.mod module path extraction helper."""
    env = unittest.begin(ctx)
    asserts.equals(env, "github.com/foo/bar", parse_go_module_path_for_tests("module github.com/foo/bar"))
    asserts.equals(env, "github.com/foo/bar", parse_go_module_path_for_tests("module\tgithub.com/foo/bar"))
    asserts.equals(env, "github.com/foo/bar", parse_go_module_path_for_tests("module \"github.com/foo/bar\""))
    asserts.equals(env, "'github.com/foo/bar'", parse_go_module_path_for_tests("// comment\nmodule 'github.com/foo/bar'\n"))
    asserts.equals(env, "github.com/foo/v2", parse_go_module_path_for_tests("module github.com/foo/v2"))
    asserts.equals(env, "github.com/first/mod", parse_go_module_path_for_tests("module github.com/first/mod\nmodule github.com/second/mod"))
    asserts.equals(env, "", parse_go_module_path_for_tests("module"))
    asserts.equals(env, "", parse_go_module_path_for_tests("mod github.com/foo/bar"))
    asserts.equals(env, "", parse_go_module_path_for_tests("// module github.com/foo/bar"))
    asserts.equals(env, "", parse_go_module_path_for_tests(""))
    return unittest.end(env)

def _runtime_module_path_from_environ_test(ctx):
    """Validate runtime module path env helper normalization for set/unset values."""
    env = unittest.begin(ctx)
    asserts.equals(
        env,
        "",
        runtime_module_path_from_environ_for_tests({}, "PYTHON_MODULE_PATH"),
    )
    asserts.equals(
        env,
        "pkg.subpkg",
        runtime_module_path_from_environ_for_tests({"PYTHON_MODULE_PATH": "  pkg.subpkg  "}, "PYTHON_MODULE_PATH"),
    )
    asserts.equals(
        env,
        "",
        runtime_module_path_from_environ_for_tests({"JAVA_MODULE_PATH": "   "}, "JAVA_MODULE_PATH"),
    )
    asserts.equals(
        env,
        "com.example.app",
        runtime_module_path_from_environ_for_tests({"JAVA_MODULE_PATH": "com.example.app"}, "JAVA_MODULE_PATH"),
    )
    asserts.equals(
        env,
        "packages/api",
        runtime_module_path_from_environ_for_tests({"NODEJS_MODULE_PATH": " packages/api "}, "NODEJS_MODULE_PATH"),
    )
    asserts.equals(
        env,
        "My.Product.Service",
        runtime_module_path_from_environ_for_tests({"DOTNET_MODULE_PATH": "My.Product.Service"}, "DOTNET_MODULE_PATH"),
    )
    asserts.equals(
        env,
        "apps/web",
        runtime_module_path_from_environ_for_tests({"RUBY_MODULE_PATH": "apps/web"}, "RUBY_MODULE_PATH"),
    )
    asserts.equals(
        env,
        "example.com/env",
        detect_runtime_module_path_for_tests(
            _fake_module_path_ctx({"GO_MODULE_PATH": " example.com/env "}),
            False,
            "go",
            "GO_MODULE_PATH",
            "example.com/attr",
        ),
    )
    asserts.equals(
        env,
        "example.com/attr",
        detect_runtime_module_path_for_tests(
            _fake_module_path_ctx({}),
            False,
            "go",
            "GO_MODULE_PATH",
            " example.com/attr ",
        ),
    )
    asserts.equals(
        env,
        "example.com/attr",
        detect_go_module_path_for_tests(
            _fake_module_path_ctx({"GO_MODULE_PATH": "   "}),
            False,
            " example.com/attr ",
        ),
    )
    asserts.equals(
        env,
        "example.com/go-env",
        detect_go_module_path_for_tests(
            _fake_module_path_ctx({"GO_MODULE_PATH": "example.com/go-env"}),
            False,
            "example.com/go-attr",
        ),
    )
    asserts.equals(
        env,
        "example.com/go-attr",
        detect_go_module_path_for_tests(
            _fake_module_path_ctx({}),
            False,
            " example.com/go-attr ",
        ),
    )
    return unittest.end(env)

def _dirname_test(ctx):
    """Validate dirname helper behavior across path forms."""
    env = unittest.begin(ctx)
    asserts.equals(env, "foo/bar", dirname_for_tests("foo/bar/baz.txt"))
    asserts.equals(env, "foo", dirname_for_tests("/foo/bar"))
    asserts.equals(env, "foo", dirname_for_tests("./foo/bar"))
    asserts.equals(env, "", dirname_for_tests("/"))
    asserts.equals(env, "", dirname_for_tests(".."))
    asserts.equals(env, "", dirname_for_tests("foo"))
    asserts.equals(env, "", dirname_for_tests(""))
    return unittest.end(env)

def _normalize_out_dir_or_fail_test(ctx):
    """Validate out_dir normalization and accepted relative-path forms."""
    env = unittest.begin(ctx)
    asserts.equals(env, ".testoptimization", normalize_out_dir_or_fail_for_tests(".testoptimization"))
    asserts.equals(env, "custom_topt", normalize_out_dir_or_fail_for_tests(" custom_topt "))
    asserts.equals(env, "foo/bar", normalize_out_dir_or_fail_for_tests("./foo//bar/"))
    asserts.equals(env, "foo/bar", normalize_out_dir_or_fail_for_tests("foo\\bar"))
    return unittest.end(env)

def _collect_known_tests_modules_defensive_shape_test(ctx):
    """Validate known-tests module collection tolerates malformed nested shapes."""
    env = unittest.begin(ctx)
    fake_ctx = _fake_read_ctx({
        "known_tests.json": json.encode({
            "data": {
                "attributes": {
                    "tests": {
                        "module_a": {"suite": ["test"]},
                        "module_b": "not-a-map",
                    },
                },
            },
        }),
        "known_tests_bad_data.json": json.encode({
            "data": [],
        }),
        "known_tests_bad_attrs.json": json.encode({
            "data": {
                "attributes": "not-a-map",
            },
        }),
    })
    asserts.equals(
        env,
        ["module_a"],
        collect_known_tests_modules_for_tests(fake_ctx, "known_tests.json"),
    )
    asserts.equals(
        env,
        [],
        collect_known_tests_modules_for_tests(fake_ctx, "known_tests_bad_data.json"),
    )
    asserts.equals(
        env,
        [],
        collect_known_tests_modules_for_tests(fake_ctx, "known_tests_bad_attrs.json"),
    )
    return unittest.end(env)

def _collect_test_management_modules_defensive_shape_test(ctx):
    """Validate test-management module collection tolerates malformed shapes."""
    env = unittest.begin(ctx)
    fake_ctx = _fake_read_ctx({
        "test_management.json": json.encode({
            "data": {
                "attributes": {
                    "modules": {
                        "module_a": {"suite": {"test": {}}},
                        "module_b": [],
                    },
                },
            },
        }),
        "test_management_bad_data.json": json.encode({
            "data": "not-a-map",
        }),
        "test_management_bad_attrs.json": json.encode({
            "data": {
                "attributes": [],
            },
        }),
    })
    asserts.equals(
        env,
        ["module_a"],
        collect_test_management_modules_for_tests(fake_ctx, "test_management.json"),
    )
    asserts.equals(
        env,
        [],
        collect_test_management_modules_for_tests(fake_ctx, "test_management_bad_data.json"),
    )
    asserts.equals(
        env,
        [],
        collect_test_management_modules_for_tests(fake_ctx, "test_management_bad_attrs.json"),
    )
    return unittest.end(env)

def _export_bzl_manifest_path_test(ctx):
    """Validate manifest_path emission in generated export.bzl."""
    env = unittest.begin(ctx)
    content = render_export_bzl_for_tests(
        "repo",
        "service-name",
        ["a"],
        "{}",
        "example.com/mod",
        "example_com_mod",
        True,
        ".testoptimization/manifest.txt",
        python_module_path = "example.python.mod",
        sanitized_python_module_path = "example_python_mod",
        python_module_included = False,
        java_module_path = "com.example.mod",
        sanitized_java_module_path = "com_example_mod",
        java_module_included = True,
        nodejs_module_path = "packages/service",
        sanitized_nodejs_module_path = "packages_service",
        nodejs_module_included = False,
        dotnet_module_path = "Company.Product.Service",
        sanitized_dotnet_module_path = "company_product_service",
        dotnet_module_included = True,
        ruby_module_path = "apps/ruby_service",
        sanitized_ruby_module_path = "apps_ruby_service",
        ruby_module_included = False,
        module_group_by_identifier = {
            "example.com/mod": "module_example_com_mod",
        },
    )
    asserts.true(env, '"enabled": True' in content)
    asserts.true(env, "\"service_name\": \"service-name\"" in content)
    asserts.true(env, "\"manifest_path\": \".testoptimization/manifest.txt\"" in content)
    asserts.true(env, "\"runtimes\": {" in content)
    asserts.true(env, "\"go\": {" in content)
    asserts.true(env, "\"python\": {" in content)
    asserts.true(env, "\"java\": {" in content)
    asserts.true(env, "\"nodejs\": {" in content)
    asserts.true(env, "\"dotnet\": {" in content)
    asserts.true(env, "\"ruby\": {" in content)
    asserts.true(env, "\"module_path\": \"example.python.mod\"" in content)
    asserts.true(env, "\"module_path\": \"com.example.mod\"" in content)
    asserts.true(env, "\"module_path\": \"packages/service\"" in content)
    asserts.true(env, "\"module_path\": \"Company.Product.Service\"" in content)
    asserts.true(env, "\"module_path\": \"apps/ruby_service\"" in content)
    asserts.true(env, '"module_group_by_identifier": {"example.com/mod": "module_example_com_mod"}' in content)
    asserts.false(env, "\n    \"go\": {\n" in content)
    return unittest.end(env)

def _export_bzl_escaping_test(ctx):
    """Validate generated export.bzl escapes quote/backslash safely."""
    env = unittest.begin(ctx)
    content = render_export_bzl_for_tests(
        "repo\"name",
        "service\\\"name",
        ["a"],
        "{}",
        "go\"mod",
        "sanitized\\path",
        True,
        "path\\to\\manifest.txt",
        python_module_path = "py\"mod",
        sanitized_python_module_path = "py\\sanitized",
        python_module_included = False,
        java_module_path = "java\"mod",
        sanitized_java_module_path = "java\\sanitized",
        java_module_included = True,
        nodejs_module_path = "node\"mod",
        sanitized_nodejs_module_path = "node\\sanitized",
        nodejs_module_included = False,
        dotnet_module_path = "dotnet\"mod",
        sanitized_dotnet_module_path = "dotnet\\sanitized",
        dotnet_module_included = True,
        ruby_module_path = "ruby\"mod",
        sanitized_ruby_module_path = "ruby\\sanitized",
        ruby_module_included = False,
    )
    asserts.true(env, "\"repo_name\": \"repo\\\"name\"" in content)
    asserts.true(env, "\"service_name\": \"service\\\\\\\"name\"" in content)
    asserts.true(env, "\"manifest_path\": \"path\\\\to\\\\manifest.txt\"" in content)
    asserts.true(env, "\"module_path\": \"go\\\"mod\"" in content)
    asserts.true(env, "\"sanitized_module_path\": \"sanitized\\\\path\"" in content)
    asserts.true(env, "\"module_path\": \"py\\\"mod\"" in content)
    asserts.true(env, "\"sanitized_module_path\": \"py\\\\sanitized\"" in content)
    asserts.true(env, "\"module_path\": \"java\\\"mod\"" in content)
    asserts.true(env, "\"sanitized_module_path\": \"java\\\\sanitized\"" in content)
    asserts.true(env, "\"module_path\": \"node\\\"mod\"" in content)
    asserts.true(env, "\"sanitized_module_path\": \"node\\\\sanitized\"" in content)
    asserts.true(env, "\"module_path\": \"dotnet\\\"mod\"" in content)
    asserts.true(env, "\"sanitized_module_path\": \"dotnet\\\\sanitized\"" in content)
    asserts.true(env, "\"module_path\": \"ruby\\\"mod\"" in content)
    asserts.true(env, "\"sanitized_module_path\": \"ruby\\\\sanitized\"" in content)
    return unittest.end(env)

def _go_settings(attributes):
    return {"data": {"id": "settings", "type": "ci_app_tracers_test_service_settings", "attributes": attributes}}

def _go_management(properties):
    return {"data": {"attributes": {"modules": {"example.com/pkg": {"suites": {"pkg_test.go": {"tests": {"TestA": {"properties": properties}}}}}}}}}

def _go_settings_drop_what_mini_ignores_test(ctx):
    """Go tests' settings omit what Mini ignores in Bazel, so it changes no cache key."""
    env = unittest.begin(ctx)
    settings = _go_settings({"di_enabled": True, "tests_skipping": True, "impacted_tests_enabled": True, "known_tests_enabled": True})
    got = go_settings_for_tests(settings, _go_management({}))
    asserts.equals(env, {"data": {"attributes": {"tests_skipping": False, "impacted_tests_enabled": False, "known_tests_enabled": True}}}, got)
    asserts.equals(env, True, settings["data"]["attributes"]["di_enabled"], "the response itself changed")
    return unittest.end(env)

def _go_settings_attempt_to_fix_count_test(ctx):
    """Only a package with an attempt-to-fix test keeps the retry count."""
    env = unittest.begin(ctx)
    management = {"enabled": True, "attempt_to_fix_retries": 7}
    for properties, keeps in [
        ({"attempt_to_fix": True}, True),
        ({"quarantined": True}, False),
        ({}, False),
    ]:
        got = go_settings_for_tests(_go_settings({"test_management": dict(management)}), _go_management(properties))
        asserts.equals(env, keeps, "attempt_to_fix_retries" in got["data"]["attributes"]["test_management"], "properties %s" % properties)
    disabled = go_settings_for_tests(_go_settings({"test_management": {"enabled": False, "attempt_to_fix_retries": 7}}), _go_management({"attempt_to_fix": True}))
    asserts.false(env, "attempt_to_fix_retries" in disabled["data"]["attributes"]["test_management"])

    # An unexpected catalog shape keeps the count, conservatively.
    for unexpected in [{"data": []}, {"data": {"attributes": {"modules": {"example.com/pkg": []}}}}, _go_management([])]:
        got = go_settings_for_tests(_go_settings({"test_management": dict(management)}), unexpected)
        asserts.equals(env, 7, got["data"]["attributes"]["test_management"].get("attempt_to_fix_retries"), "catalog %s" % unexpected)
    return unittest.end(env)

def _go_settings_without_attributes_test(ctx):
    """Settings without attributes pass through unchanged."""
    env = unittest.begin(ctx)
    for settings in [{"data": None}, {"data": {"attributes": []}}, {}]:
        asserts.equals(env, settings, go_settings_for_tests(settings, _go_management({})))
    return unittest.end(env)

def _fnv1a_symbol_distinguishes_common_symbols_test(ctx):
    """Validate FNV-1a determinism and common-symbol distinction."""
    env = unittest.begin(ctx)

    # Known vector for stable regression protection.
    asserts.equals(env, 0xc1a2b2aa, fnv1a_32_for_tests("abc"))

    # Determinism: repeated input must yield identical output.
    first = fnv1a_32_for_tests("abc0def")
    second = fnv1a_32_for_tests("abc0def")
    asserts.equals(env, first, second)

    base = fnv1a_32_for_tests("abc0def")
    asserts.true(env, fnv1a_32_for_tests("abc=def") != base)
    asserts.true(env, fnv1a_32_for_tests("abc@def") != base)
    asserts.true(env, fnv1a_32_for_tests("abc#def") != base)
    return unittest.end(env)

def _example_stub_includes_manifest_in_files_test(ctx):
    """Ensure stub test_optimization_files includes manifest for contract parity."""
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
    asserts.true(env, "srcs = [" in filegroup_block)
    asserts.true(env, settings in filegroup_block)
    asserts.true(env, manifest in filegroup_block)
    asserts.true(env, known_tests in filegroup_block)
    asserts.true(env, test_management in filegroup_block)
    exports_start = content.find("exports_files(")
    asserts.true(env, exports_start > context_group_start)
    context_group_block = content[context_group_start:exports_start]
    asserts.true(env, context in context_group_block)
    asserts.true(env, telemetry_facts in context_group_block)
    return unittest.end(env)

def _example_stub_manifest_content_matches_sync_contract_test(ctx):
    """Ensure the stub manifest stays compatible with real sync output."""
    env = unittest.begin(ctx)
    asserts.equals(env, "version=1\n", stub_manifest_content_for_tests())
    return unittest.end(env)

def _example_stub_context_contains_doctor_metadata_test(ctx):
    """Ensure the stub context satisfies doctor git and Bazel metadata checks."""
    env = unittest.begin(ctx)
    context = render_stub_context_for_tests("stub-service")
    asserts.true(env, '"git.repository_url":"https://github.com/DataDog/rules-test-optimization-fixture.git"' in context)
    asserts.true(env, '"git.commit.sha":"1234567890abcdef1234567890abcdef12345678"' in context)
    asserts.true(env, '"git.branch":"main"' in context)
    asserts.true(env, '"bazel.rule_name":"datadog-rules-test-optimization"' in context)
    asserts.true(env, '"service.name":"stub-service"' in context)
    return unittest.end(env)

def _example_stub_service_keys_targets_test(ctx):
    """Validate service-suffixed filegroups are emitted for service keys."""
    env = unittest.begin(ctx)
    content = render_stub_build_for_tests(
        ".testoptimization/cache/http/settings.json",
        ".testoptimization/manifest.txt",
        ".testoptimization/cache/http/known_tests.json",
        ".testoptimization/cache/http/test_management.json",
        ".testoptimization/context.json",
        ".testoptimization/telemetry_facts.json",
        service_keys = ["go_service", "ruby_service"],
    )
    asserts.true(env, 'name = "test_optimization_files_go_service"' in content)
    asserts.true(env, 'name = "test_optimization_context_go_service"' in content)
    asserts.true(env, 'name = "test_optimization_files_ruby_service"' in content)
    asserts.true(env, 'name = "test_optimization_context_ruby_service"' in content)
    return unittest.end(env)

def _example_stub_module_targets_test(ctx):
    """Validate module_<label> targets are emitted for module-aware fixtures."""
    env = unittest.begin(ctx)
    content = render_stub_build_for_tests(
        ".testoptimization/cache/http/settings.json",
        ".testoptimization/manifest.txt",
        ".testoptimization/cache/http/known_tests.json",
        ".testoptimization/cache/http/test_management.json",
        ".testoptimization/context.json",
        ".testoptimization/telemetry_facts.json",
        module_labels = ["example_com_workspace_go_integration"],
    )
    asserts.true(env, 'load(":module_runfiles.bzl", "topt_module_files")' in content)
    asserts.true(env, 'name = "module_example_com_workspace_go_integration"' in content)
    asserts.true(
        env,
        'known_tests = ".testoptimization/module_example_com_workspace_go_integration/known_tests.json"' in content,
    )
    asserts.true(
        env,
        'test_management = ".testoptimization/module_example_com_workspace_go_integration/test_management.json"' in content,
    )
    return unittest.end(env)

def _example_stub_custom_out_dir_test(ctx):
    """Validate the stub repo can emit custom manifest/output roots."""
    env = unittest.begin(ctx)
    content = render_stub_build_for_tests(
        "custom_topt/cache/http/settings.json",
        "custom_topt/manifest.txt",
        "custom_topt/cache/http/known_tests.json",
        "custom_topt/cache/http/test_management.json",
        "custom_topt/context.json",
        "custom_topt/telemetry_facts.json",
        module_labels = ["example_com_workspace_go_integration"],
        manifest_root = "custom_topt",
    )
    asserts.true(env, 'known_tests = "custom_topt/module_example_com_workspace_go_integration/known_tests.json"' in content)
    asserts.true(env, 'test_management = "custom_topt/module_example_com_workspace_go_integration/test_management.json"' in content)
    asserts.true(env, "exports_files(" in content)
    asserts.true(env, "custom_topt/manifest.txt" in content)
    return unittest.end(env)

def _example_stub_export_string_escaping_test(ctx):
    """Validate stub export string literal escaping for unsafe characters."""
    env = unittest.begin(ctx)
    escaped = bzl_string_literal_for_tests('repo"\\name\nline')
    asserts.equals(env, "\"repo\\\"\\\\name\\nline\"", escaped)
    return unittest.end(env)

def _example_stub_export_manifest_path_test(ctx):
    """Validate stub exports keep repo identity and manifest path aligned."""
    env = unittest.begin(ctx)
    content = render_stub_export_for_tests(
        repo_name = "test_optimization_data",
        service_name = "workspace-go-service",
        service_keys = ["go_service"],
        labels = ["example_com_workspace_go_integration"],
        manifest_path = "custom_topt/manifest.txt",
        go_module_path = "example.com/workspace-go-integration",
        go_sanitized_module_path = "example_com_workspace_go_integration",
        go_module_included = True,
        enabled = False,
    )
    asserts.true(env, '"enabled": False' in content)
    asserts.true(env, '"repo_name": "test_optimization_data"' in content)
    asserts.true(env, '"manifest_path": "custom_topt/manifest.txt"' in content)
    asserts.true(env, '"service_name": "workspace-go-service"' in content)
    return unittest.end(env)

def _example_stub_telemetry_facts_service_name_test(ctx):
    """Validate the stub telemetry facts mirror the configured service name."""
    env = unittest.begin(ctx)
    content = render_stub_telemetry_facts_for_tests('svc-"quoted"')
    asserts.true(env, '"service_name": "svc-\\"quoted\\""' in content)
    return unittest.end(env)

def _http_execute_timeout_seconds_test(ctx):
    """Guard execute-timeout derivation against retry-policy drift."""
    env = unittest.begin(ctx)

    # Keep execute timeout derived from retry policy + explicit buffer instead
    # of a magic number to avoid accidentally clipping retries in CI.
    expected = (
        ((http_retry_attempts_for_tests + 1) * http_max_time_seconds_for_tests) +
        (http_retry_attempts_for_tests * http_retry_delay_seconds_for_tests) +
        http_execute_timeout_buffer_seconds_for_tests
    )
    asserts.equals(env, expected, http_execute_timeout_seconds_for_tests)
    asserts.true(env, http_execute_timeout_seconds_for_tests > (http_retry_attempts_for_tests * http_max_time_seconds_for_tests))
    return unittest.end(env)

def _parse_curl_time_ms_test(ctx):
    """Validate curl seconds parsing into integer milliseconds."""
    env = unittest.begin(ctx)
    asserts.equals(env, 0, parse_curl_time_ms_for_tests(""))
    asserts.equals(env, 1200, parse_curl_time_ms_for_tests("1.2"))
    asserts.equals(env, 1234, parse_curl_time_ms_for_tests("1.2349"))
    asserts.equals(env, 250, parse_curl_time_ms_for_tests("0.25"))
    return unittest.end(env)

def _telemetry_facts_document_test(ctx):
    """Validate normalized sync telemetry facts document helpers."""
    env = unittest.begin(ctx)
    facts = new_telemetry_facts_for_tests("svc-a", runtime_name = "go", env = "prod")
    append_telemetry_count_for_tests(facts, "git_requests.settings", tags = ["coverage_enabled"])
    append_telemetry_distribution_for_tests(facts, "known_tests.request_ms", 42, tags = ["status_code:200"])
    asserts.equals(env, 1, facts.get("schema_version"))
    asserts.equals(env, "svc-a", facts.get("service_name"))
    asserts.equals(env, "go", facts.get("runtime_name"))
    asserts.equals(env, "prod", facts.get("env"))
    asserts.equals(env, "git_requests.settings", facts.get("counts")[0].get("name"))
    asserts.equals(env, ["coverage_enabled"], facts.get("counts")[0].get("tags"))
    asserts.equals(env, 42, facts.get("distributions")[0].get("value"))
    return unittest.end(env)

def _build_context_tags_test(ctx):
    """Validate Bazel context tags use the `bazel.*` namespace."""
    env = unittest.begin(ctx)
    fake_ctx = struct(attr = struct(
        runtime_name = "go",
        runtime_version = "1.24.0",
        runtime_arch = "arm64",
    ))
    tags = build_context_tags_for_tests(
        fake_ctx,
        {},
        "",
        False,
        osinfo = {
            "platform": "darwin",
            "version": "24.0.0",
            "arch": "arm64",
        },
    )

    asserts.equals(env, "datadog-rules-test-optimization", tags.get("bazel.rule_name"))
    asserts.true(env, bool(tags.get("bazel.rule_version")))
    asserts.equals(env, "darwin", tags.get("bazel.os"))
    asserts.equals(env, "arm64", tags.get("bazel.arch"))
    asserts.equals(env, None, tags.get("test.bazel.rule_name"))
    asserts.equals(env, None, tags.get("test.bazel.rule_version"))
    asserts.equals(env, "darwin", tags.get("os.platform"))
    asserts.equals(env, "24.0.0", tags.get("os.version"))
    asserts.equals(env, "arm64", tags.get("os.architecture"))
    asserts.equals(env, "go", tags.get("runtime.name"))
    asserts.equals(env, "1.24.0", tags.get("runtime.version"))
    asserts.equals(env, "arm64", tags.get("runtime.architecture"))
    asserts.equals(env, tags.get("os.platform"), tags.get("bazel.os"))
    asserts.equals(env, tags.get("os.architecture"), tags.get("bazel.arch"))
    return unittest.end(env)

def _settings_response_tags_test(ctx):
    """Validate combined settings-response tags match the tracer contract."""
    env = unittest.begin(ctx)
    tags = build_settings_response_tags_for_tests({
        "code_coverage": True,
        "tests_skipping": True,
        "early_flake_detection": {"enabled": True},
        "flaky_test_retries_enabled": True,
        "test_management": {"enabled": True},
    })
    asserts.equals(
        env,
        [
            "coverage_enabled",
            "itrskip_enabled",
            "early_flake_detection_enabled:true",
            "flaky_test_retries_enabled:true",
            "test_management_enabled:true",
        ],
        tags,
    )
    return unittest.end(env)

def _sync_success_metric_tags_parity_test(ctx):
    """Validate sync success metrics keep the tracer's current tag parity."""
    env = unittest.begin(ctx)
    facts = new_telemetry_facts_for_tests("svc-a", runtime_name = "go", env = "ci")

    # dd-trace-go only tags these metrics on the successful path when
    # compression is enabled, which Bazel sync does not do today.
    append_telemetry_count_for_tests(facts, "git_requests.settings")
    append_telemetry_distribution_for_tests(facts, "git_requests.settings_ms", 12)
    append_telemetry_count_for_tests(
        facts,
        "git_requests.settings_response",
        tags = build_settings_response_tags_for_tests({"test_management": {"enabled": True}}),
    )
    append_telemetry_count_for_tests(facts, "known_tests.request")
    append_telemetry_distribution_for_tests(facts, "known_tests.request_ms", 15)
    append_telemetry_distribution_for_tests(facts, "known_tests.response_bytes", 128)
    append_telemetry_distribution_for_tests(facts, "known_tests.response_tests", 3)
    append_telemetry_count_for_tests(facts, "test_management_tests.request")
    append_telemetry_distribution_for_tests(facts, "test_management_tests.request_ms", 20)
    append_telemetry_distribution_for_tests(facts, "test_management_tests.response_bytes", 96)
    append_telemetry_distribution_for_tests(facts, "test_management_tests.response_tests", 2)
    append_telemetry_count_for_tests(facts, "flaky_tests.request")
    append_telemetry_distribution_for_tests(facts, "flaky_tests.request_ms", 18)
    append_telemetry_distribution_for_tests(facts, "flaky_tests.response_bytes", 64)
    append_telemetry_distribution_for_tests(facts, "flaky_tests.response_tests", 5)

    count_tags = {}
    for metric in facts.get("counts"):
        count_tags[metric.get("name")] = metric.get("tags")
    distribution_tags = {}
    for metric in facts.get("distributions"):
        distribution_tags[metric.get("name")] = metric.get("tags")

    asserts.equals(env, [], count_tags.get("git_requests.settings"))
    asserts.equals(env, ["test_management_enabled:true"], count_tags.get("git_requests.settings_response"))
    asserts.equals(env, [], count_tags.get("known_tests.request"))
    asserts.equals(env, [], count_tags.get("test_management_tests.request"))
    asserts.equals(env, [], count_tags.get("flaky_tests.request"))

    asserts.equals(env, [], distribution_tags.get("git_requests.settings_ms"))
    asserts.equals(env, [], distribution_tags.get("known_tests.request_ms"))
    asserts.equals(env, [], distribution_tags.get("known_tests.response_bytes"))
    asserts.equals(env, [], distribution_tags.get("known_tests.response_tests"))
    asserts.equals(env, [], distribution_tags.get("test_management_tests.request_ms"))
    asserts.equals(env, [], distribution_tags.get("test_management_tests.response_bytes"))
    asserts.equals(env, [], distribution_tags.get("test_management_tests.response_tests"))
    asserts.equals(env, [], distribution_tags.get("flaky_tests.request_ms"))
    asserts.equals(env, [], distribution_tags.get("flaky_tests.response_bytes"))
    asserts.equals(env, [], distribution_tags.get("flaky_tests.response_tests"))
    return unittest.end(env)

def _telemetry_response_counts_test(ctx):
    """Validate response test counters for known-tests and test-management."""
    env = unittest.begin(ctx)
    known_tests = {
        "data": {
            "attributes": {
                "tests": {
                    "module_a": {
                        "suite_one": ["a", "b"],
                        "suite_two": ["c"],
                    },
                },
            },
        },
    }
    test_management = {
        "data": {
            "attributes": {
                "modules": {
                    "module_a": {
                        "suites": {
                            "suite_one": {
                                "tests": {
                                    "test_a": {},
                                    "test_b": {},
                                },
                            },
                        },
                    },
                },
            },
        },
    }
    asserts.equals(env, 3, count_known_tests_response_tests_for_tests(known_tests))
    asserts.equals(env, 2, count_test_management_response_tests_for_tests(test_management))
    return unittest.end(env)

def _count_flaky_tests_response_tests_test(ctx):
    """Validate response test counter for flaky-tests array-based payload."""
    env = unittest.begin(ctx)

    # Normal array-based response
    flaky = {
        "data": [
            {"attributes": {"name": "t1", "suite": "s1", "configurations": {"test": {"bundle": "mod"}}}},
            {"attributes": {"name": "t2", "suite": "s1", "configurations": {"test": {"bundle": "mod"}}}},
            {"attributes": {"name": "t3", "suite": "s2", "configurations": {"test": {"bundle": "mod2"}}}},
        ],
    }
    asserts.equals(env, 3, count_flaky_tests_response_tests_for_tests(flaky))

    # Empty array
    asserts.equals(env, 0, count_flaky_tests_response_tests_for_tests({"data": []}))

    # data is not an array (unexpected shape)
    asserts.equals(env, 0, count_flaky_tests_response_tests_for_tests({"data": {"attributes": {}}}))

    # Missing data key
    asserts.equals(env, 0, count_flaky_tests_response_tests_for_tests({}))
    return unittest.end(env)

def _split_flaky_tests_by_module_test(ctx):
    """Validate raw per-module flaky split preserves envelope and filters data."""
    env = unittest.begin(ctx)

    # Build a fake ctx that supports path/read/file for the raw splitter
    written = {}

    def _fake_path(p):
        return p

    def _fake_read(p):
        return written.get(p, "")

    def _fake_file(p, content):
        written[p] = content

    def _noop_execute(_args, **_kwargs):
        return struct(return_code = 0, stdout = "", stderr = "")

    fake_ctx = struct(
        path = _fake_path,
        read = _fake_read,
        file = _fake_file,
        execute = _noop_execute,
        os = struct(name = "linux", environ = {}),
    )

    # Seed the source file with a raw response containing extra top-level keys
    raw = {
        "data": [
            {"id": "1", "type": "flaky_test", "attributes": {"name": "test_a", "suite": "suite_one", "configurations": {"test": {"bundle": "module_a"}}}},
            {"id": "2", "type": "flaky_test", "attributes": {"name": "test_b", "suite": "suite_one", "configurations": {"test": {"bundle": "module_a"}}}},
            {"id": "3", "type": "flaky_test", "attributes": {"name": "test_c", "suite": "suite_two", "configurations": {"test": {"bundle": "module_b"}}}},
            {"not_an_entry": True},
            {"id": "4", "type": "flaky_test", "attributes": {"name": "test_d", "suite": "suite_three"}},
        ],
        "meta": {"request_id": "abc123"},
    }
    written["flaky_tests.json"] = json.encode(raw)

    specs = split_flaky_tests_by_module_for_tests(fake_ctx, "flaky_tests.json", False)

    # Two modules should be produced
    asserts.equals(env, 2, len(specs))
    asserts.equals(env, "module_a", specs[0]["module"])
    asserts.equals(env, "module_b", specs[1]["module"])

    # Verify per-module file for module_a preserves envelope and filters data
    mod_a_content = written.get(specs[0]["file"], "")
    mod_a_obj = json.decode(mod_a_content.strip())
    asserts.equals(env, "abc123", mod_a_obj["meta"]["request_id"])
    asserts.equals(env, 2, len(mod_a_obj["data"]))
    asserts.equals(env, "1", mod_a_obj["data"][0]["id"])
    asserts.equals(env, "2", mod_a_obj["data"][1]["id"])

    # Verify per-module file for module_b
    mod_b_content = written.get(specs[1]["file"], "")
    mod_b_obj = json.decode(mod_b_content.strip())
    asserts.equals(env, "abc123", mod_b_obj["meta"]["request_id"])
    asserts.equals(env, 1, len(mod_b_obj["data"]))
    asserts.equals(env, "3", mod_b_obj["data"][0]["id"])

    # Empty data array -> no specs
    written["empty.json"] = json.encode({"data": []})
    empty_specs = split_flaky_tests_by_module_for_tests(fake_ctx, "empty.json", False)
    asserts.equals(env, 0, len(empty_specs))

    # data is not an array -> no specs
    written["bad.json"] = json.encode({"data": "not-an-array"})
    bad_specs = split_flaky_tests_by_module_for_tests(fake_ctx, "bad.json", False)
    asserts.equals(env, 0, len(bad_specs))

    return unittest.end(env)

def _collect_flaky_tests_modules_defensive_shape_test(ctx):
    """Validate flaky-tests module collection from raw array response."""
    env = unittest.begin(ctx)
    fake_ctx = _fake_read_ctx({
        # Normal raw response with valid entries
        "flaky_tests.json": json.encode({
            "data": [
                {"attributes": {"name": "t1", "suite": "s1", "configurations": {"test": {"bundle": "module_a"}}}},
                {"attributes": {"name": "t2", "suite": "s1", "configurations": {"test": {"bundle": "module_b"}}}},
                # Malformed entry (no attributes) - should be ignored
                {"not_valid": True},
                # Entry with missing configurations - should be ignored
                {"attributes": {"name": "t3", "suite": "s2"}},
                # Entry with empty bundle - should be ignored
                {"attributes": {"name": "t4", "suite": "s3", "configurations": {"test": {"bundle": ""}}}},
            ],
        }),
        # Empty data array
        "flaky_tests_empty.json": json.encode({
            "data": [],
        }),
        # data is not an array (object shape)
        "flaky_tests_bad_data.json": json.encode({
            "data": {"attributes": {}},
        }),
        # Missing data key entirely
        "flaky_tests_no_data.json": json.encode({
            "meta": {"request_id": "abc"},
        }),
    })
    asserts.equals(
        env,
        ["module_a", "module_b"],
        collect_flaky_tests_modules_for_tests(fake_ctx, "flaky_tests.json"),
    )
    asserts.equals(
        env,
        [],
        collect_flaky_tests_modules_for_tests(fake_ctx, "flaky_tests_empty.json"),
    )
    asserts.equals(
        env,
        [],
        collect_flaky_tests_modules_for_tests(fake_ctx, "flaky_tests_bad_data.json"),
    )
    asserts.equals(
        env,
        [],
        collect_flaky_tests_modules_for_tests(fake_ctx, "flaky_tests_no_data.json"),
    )
    return unittest.end(env)

def _module_label_map_flaky_modules_test(ctx):
    """Validate _build_module_label_map includes flaky_modules in the union."""
    env = unittest.begin(ctx)

    # flaky_modules adds new modules to the map
    label_map = build_module_label_map_for_tests(["mod_a"], ["mod_b"], ["mod_c"])
    asserts.equals(env, 3, len(label_map))
    asserts.true(env, label_map.get("mod_a") != None)
    asserts.true(env, label_map.get("mod_b") != None)
    asserts.true(env, label_map.get("mod_c") != None)

    # Duplicate modules across all three lists are deduplicated
    label_map2 = build_module_label_map_for_tests(["mod_a"], ["mod_a"], ["mod_a"])
    asserts.equals(env, 1, len(label_map2))

    # flaky_modules=None preserves backward compat
    label_map3 = build_module_label_map_for_tests(["mod_a"], ["mod_b"])
    asserts.equals(env, 2, len(label_map3))
    return unittest.end(env)

def _go_module_group_members_test(ctx):
    """A Go package group also carries its external-test package payloads."""
    env = unittest.begin(ctx)
    label_map = {
        "example.com/pkg": "example_com_pkg",
        "example.com/pkg_test": "example_com_pkg_test",
        "example.com/other": "example_com_other",
    }
    asserts.equals(
        env,
        {
            "example.com/other": ["example.com/other"],
            "example.com/pkg": ["example.com/pkg", "example.com/pkg_test"],
            "example.com/pkg_test": ["example.com/pkg_test"],
        },
        build_module_group_members_for_tests(label_map, "go"),
    )
    asserts.equals(
        env,
        {
            "example.com/other": ["example.com/other"],
            "example.com/pkg": ["example.com/pkg"],
            "example.com/pkg_test": ["example.com/pkg_test"],
        },
        build_module_group_members_for_tests(label_map, "python"),
    )
    asserts.equals(
        env,
        {
            "example.com/pkg": "module_example_com_pkg",
        },
        build_module_group_by_identifier_for_tests({
            "": "empty",
            "example.com/pkg": "example_com_pkg",
        }),
    )
    return unittest.end(env)

def _go_grouped_payload_split_test(ctx):
    """Go base shards contain both internal and external test-package data."""
    env = unittest.begin(ctx)
    written = {}

    def _path(path):
        return path

    def _read(path):
        return written.get(path, "")

    def _file(path, content):
        written[path] = content

    def _execute(_args, **_kwargs):
        return struct(return_code = 0, stdout = "", stderr = "")

    fake_ctx = struct(
        path = _path,
        read = _read,
        file = _file,
        execute = _execute,
        os = struct(name = "linux", environ = {}),
    )

    def _file_for(module, specs):
        for spec in specs:
            if spec["module"] == module:
                return spec["file"]
        fail("missing split output for %s" % module)

    label_map = {
        "example.com/pkg": "example_com_pkg",
        "example.com/pkg_test": "example_com_pkg_test",
        "example.com/other": "example_com_other",
    }
    members = build_module_group_members_for_tests(label_map, "go")
    written["known.json"] = json.encode({
        "data": {"attributes": {"tests": {
            "example.com/pkg": {"internal": {}},
            "example.com/pkg_test": {"external": {}},
            "example.com/other": {"other": {}},
        }}},
    })
    written["management.json"] = json.encode({
        "data": {"attributes": {"modules": {
            "example.com/pkg": {"internal": {}},
            "example.com/pkg_test": {"external": {}},
            "example.com/other": {"other": {}},
        }}},
    })
    written["flaky.json"] = json.encode({
        "data": [
            {"id": "internal", "attributes": {"configurations": {"test": {"bundle": "example.com/pkg"}}}},
            {"id": "other", "attributes": {"configurations": {"test": {"bundle": "example.com/other"}}}},
            {"id": "external", "attributes": {"configurations": {"test": {"bundle": "example.com/pkg_test"}}}},
        ],
    })

    known_specs = split_known_tests_by_module_for_tests(
        fake_ctx,
        "known.json",
        False,
        label_map = label_map,
        group_members_by_module = members,
    )
    management_specs = split_test_management_by_module_for_tests(
        fake_ctx,
        "management.json",
        False,
        label_map = label_map,
        group_members_by_module = members,
    )
    flaky_specs = split_flaky_tests_by_module_for_tests(
        fake_ctx,
        "flaky.json",
        False,
        label_map = label_map,
        group_members_by_module = members,
    )

    base_known = json.decode(written[_file_for("example.com/pkg", known_specs)])["data"]["attributes"]["tests"]
    base_management = json.decode(written[_file_for("example.com/pkg", management_specs)])["data"]["attributes"]["modules"]
    base_flaky = json.decode(written[_file_for("example.com/pkg", flaky_specs)])["data"]
    asserts.equals(env, ["example.com/pkg", "example.com/pkg_test"], sorted(base_known.keys()))
    asserts.equals(env, ["example.com/pkg", "example.com/pkg_test"], sorted(base_management.keys()))
    asserts.equals(env, ["internal", "external"], [entry["id"] for entry in base_flaky])

    external_known = json.decode(written[_file_for("example.com/pkg_test", known_specs)])["data"]["attributes"]["tests"]
    asserts.equals(env, ["example.com/pkg_test"], sorted(external_known.keys()))
    return unittest.end(env)

def _render_module_runfiles_bzl_respects_manifest_root_test(ctx):
    """Validate module runfiles helper returns raw payload files for the selector."""
    env = unittest.begin(ctx)
    default_content = render_module_runfiles_bzl_for_tests("test_optimization_data", ".testoptimization")
    asserts.true(env, "files = [ctx.file.settings, ctx.file.manifest]" in default_content)
    asserts.true(env, "files.append(kt)" in default_content)
    asserts.true(env, "files.append(tm)" in default_content)
    asserts.true(env, "files.append(ft)" in default_content)
    asserts.true(env, "DefaultInfo(files = depset(files), runfiles = ctx.runfiles(files = files))" in default_content)

    custom_content = render_module_runfiles_bzl_for_tests("custom_repo", "custom_topt")
    asserts.equals(env, default_content, custom_content)
    return unittest.end(env)

def _render_module_runfiles_bzl_escaping_test(ctx):
    """Validate helper output is independent of repo-name and manifest-root escaping."""
    env = unittest.begin(ctx)
    escaped_content = render_module_runfiles_bzl_for_tests("quoted_repo", 'custom"root\\path')
    default_content = render_module_runfiles_bzl_for_tests("test_optimization_data", ".testoptimization")
    asserts.equals(env, default_content, escaped_content)
    return unittest.end(env)

def _partition_unix_headers_test(ctx):
    """Validate Unix header partitioning keeps DD-API-KEY out of public headers."""
    env = unittest.begin(ctx)
    out = partition_unix_headers_for_tests({
        "DD-API-KEY": "super-secret",
        "Accept": "application/json",
        "Content-Type": "application/json",
    })
    asserts.true(env, out.get("has_dd_api_key"))
    asserts.equals(env, "super-secret", out.get("dd_api_key"))
    public_headers = out.get("public_headers") or {}
    asserts.equals(env, None, public_headers.get("DD-API-KEY"))
    asserts.equals(env, "application/json", public_headers.get("Accept"))
    asserts.equals(env, "application/json", public_headers.get("Content-Type"))
    return unittest.end(env)

def _partition_unix_headers_without_api_key_test(ctx):
    """Validate header partitioning when DD-API-KEY is absent."""
    env = unittest.begin(ctx)
    out = partition_unix_headers_for_tests({
        "Accept": "application/json",
        "X-Test": "1",
    })
    asserts.false(env, out.get("has_dd_api_key"))
    asserts.equals(env, "", out.get("dd_api_key"))
    public_headers = out.get("public_headers") or {}
    asserts.equals(env, "application/json", public_headers.get("Accept"))
    asserts.equals(env, "1", public_headers.get("X-Test"))
    return unittest.end(env)

def _record_sync_extension_repo_owner_success_test(ctx):
    """Validate sync-extension repo owner tracking success path."""
    env = unittest.begin(ctx)
    seen = {}
    record_sync_extension_repo_owner_or_fail_for_tests(seen, "repo_a", "module_a")
    record_sync_extension_repo_owner_or_fail_for_tests(seen, "repo_b", "module_a")
    asserts.equals(env, "module_a", seen.get("repo_a"))
    asserts.equals(env, "module_a", seen.get("repo_b"))
    return unittest.end(env)

def _decode_json_object_valid_test(ctx):
    """Validate JSON decode helper success path."""
    env = unittest.begin(ctx)
    obj = decode_json_object_or_fail_for_tests(
        "{\"data\": {\"attributes\": {\"marker\": \"ok\"}}}",
        "settings.json",
    )
    asserts.equals(env, "dict", type(obj))
    attrs = ((obj.get("data") or {}).get("attributes") or {})
    asserts.equals(env, "ok", attrs.get("marker"))
    return unittest.end(env)

def _decode_json_object_empty_target_impl(_ctx):
    """Target expected to fail on empty JSON payload."""
    decode_json_object_or_fail_for_tests("", "settings.json")
    return []

def _dd_site_invalid_target_impl(_ctx):
    """Target expected to fail on invalid DD_SITE hostname input."""
    compute_dd_api_base_for_tests("invalid site value")
    return []

def _read_abs_file_command_control_chars_target_impl(_ctx):
    """Target expected to fail when absolute path contains control characters."""
    build_unix_read_abs_file_command_for_tests("/tmp/bad\nfile.txt")
    return []

def _normalize_out_dir_empty_target_impl(_ctx):
    """Target expected to fail when out_dir is empty/whitespace."""
    normalize_out_dir_or_fail_for_tests("   ")
    return []

def _normalize_out_dir_absolute_target_impl(_ctx):
    """Target expected to fail when out_dir is absolute."""
    normalize_out_dir_or_fail_for_tests("/tmp/out")
    return []

def _normalize_out_dir_traversal_target_impl(_ctx):
    """Target expected to fail when out_dir includes traversal segments."""
    normalize_out_dir_or_fail_for_tests("foo/../bar")
    return []

def _normalize_out_dir_windows_drive_target_impl(_ctx):
    """Target expected to fail when out_dir includes a drive prefix."""
    normalize_out_dir_or_fail_for_tests("C:/tmp/out")
    return []

def _normalize_out_dir_control_chars_target_impl(_ctx):
    """Target expected to fail when out_dir includes control characters."""
    normalize_out_dir_or_fail_for_tests("foo\nbar")
    return []

def _decode_json_object_non_json_target_impl(_ctx):
    """Target expected to fail on non-JSON payload."""
    decode_json_object_or_fail_for_tests("NOT_JSON", "settings.json")
    return []

def _decode_json_object_array_target_impl(_ctx):
    """Target expected to fail when top-level JSON is an array."""
    decode_json_object_or_fail_for_tests("[]", "settings.json")
    return []

def _decode_json_object_malformed_object_target_impl(_ctx):
    """Target expected to fail on deterministic malformed object-like JSON."""
    decode_json_object_or_fail_for_tests("{bad", "settings.json")
    return []

def _decode_json_object_malformed_array_target_impl(_ctx):
    """Target expected to fail on deterministic malformed array-like JSON."""
    decode_json_object_or_fail_for_tests("[bad", "settings.json")
    return []

def _record_sync_extension_repo_owner_duplicate_target_impl(_ctx):
    """Target expected to fail when sync extension repo names collide."""
    seen = {}
    record_sync_extension_repo_owner_or_fail_for_tests(seen, "repo_a", "module_a")
    record_sync_extension_repo_owner_or_fail_for_tests(seen, "repo_a", "module_b")
    return []

decode_json_object_empty_target_rule = rule(
    implementation = _decode_json_object_empty_target_impl,
)
dd_site_invalid_target_rule = rule(
    implementation = _dd_site_invalid_target_impl,
)
read_abs_file_command_control_chars_target_rule = rule(
    implementation = _read_abs_file_command_control_chars_target_impl,
)
normalize_out_dir_empty_target_rule = rule(
    implementation = _normalize_out_dir_empty_target_impl,
)
normalize_out_dir_absolute_target_rule = rule(
    implementation = _normalize_out_dir_absolute_target_impl,
)
normalize_out_dir_traversal_target_rule = rule(
    implementation = _normalize_out_dir_traversal_target_impl,
)
normalize_out_dir_windows_drive_target_rule = rule(
    implementation = _normalize_out_dir_windows_drive_target_impl,
)
normalize_out_dir_control_chars_target_rule = rule(
    implementation = _normalize_out_dir_control_chars_target_impl,
)
decode_json_object_non_json_target_rule = rule(
    implementation = _decode_json_object_non_json_target_impl,
)
decode_json_object_array_target_rule = rule(
    implementation = _decode_json_object_array_target_impl,
)
decode_json_object_malformed_object_target_rule = rule(
    implementation = _decode_json_object_malformed_object_target_impl,
)
decode_json_object_malformed_array_target_rule = rule(
    implementation = _decode_json_object_malformed_array_target_impl,
)
record_sync_extension_repo_owner_duplicate_target_rule = rule(
    implementation = _record_sync_extension_repo_owner_duplicate_target_impl,
)

def _decode_json_object_empty_failure_test_impl(ctx):
    """Assert empty-response failure message remains actionable."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "settings.json response is empty; expected JSON object")
    return analysistest.end(env)

def _dd_site_invalid_failure_test_impl(ctx):
    """Assert DD_SITE validation rejects malformed hostnames."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "DD_SITE")
    asserts.expect_failure(env, "hostname")
    return analysistest.end(env)

def _read_abs_file_command_control_chars_failure_test_impl(ctx):
    """Assert command builder rejects control characters in absolute paths."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "absolute path contains unsupported control characters")
    return analysistest.end(env)

def _normalize_out_dir_empty_failure_test_impl(ctx):
    """Assert empty out_dir failure keeps guidance explicit."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "out_dir must be a non-empty relative path")
    return analysistest.end(env)

def _normalize_out_dir_absolute_failure_test_impl(ctx):
    """Assert absolute out_dir failure stays actionable."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "absolute paths are not allowed")
    return analysistest.end(env)

def _normalize_out_dir_traversal_failure_test_impl(ctx):
    """Assert traversal out_dir failure stays actionable."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "must not contain '..' path traversal segments")
    return analysistest.end(env)

def _normalize_out_dir_windows_drive_failure_test_impl(ctx):
    """Assert drive-prefixed out_dir failure stays actionable."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "must not include a Windows drive prefix")
    return analysistest.end(env)

def _normalize_out_dir_control_chars_failure_test_impl(ctx):
    """Assert control-char out_dir failure stays actionable."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "must not contain control characters")
    return analysistest.end(env)

def _decode_json_object_non_json_failure_test_impl(ctx):
    """Assert non-JSON failure message remains actionable."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "settings.json response is not JSON")
    return analysistest.end(env)

def _decode_json_object_array_failure_test_impl(ctx):
    """Assert non-object JSON failure message remains actionable."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "settings.json response must be a JSON object")
    return analysistest.end(env)

def _decode_json_object_malformed_object_failure_test_impl(ctx):
    """Assert malformed object-like JSON gets actionable diagnostics."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "Error in decode:")
    asserts.expect_failure(env, "unexpected character")
    return analysistest.end(env)

def _decode_json_object_malformed_array_failure_test_impl(ctx):
    """Assert malformed array-like JSON gets actionable diagnostics."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "Error in decode:")
    asserts.expect_failure(env, "unexpected character")
    return analysistest.end(env)

def _record_sync_extension_repo_owner_duplicate_failure_test_impl(ctx):
    """Assert sync extension duplicate-repo failure remains actionable."""
    env = analysistest.begin(ctx)
    asserts.expect_failure(env, "duplicate repository name 'repo_a' declared")
    return analysistest.end(env)

dd_site_normalization_test = unittest.make(_dd_site_normalization_test)
resolve_dd_api_base_test = unittest.make(_resolve_dd_api_base_test)
redact_url_userinfo_test = unittest.make(_redact_url_userinfo_test)
module_label_map_collision_test = unittest.make(_module_label_map_collision_test)
module_label_map_empty_inputs_test = unittest.make(_module_label_map_empty_inputs_test)
normalize_ref_test = unittest.make(_normalize_ref_test)
normalize_ref_edge_cases_test = unittest.make(_normalize_ref_edge_cases_test)
sanitize_repository_url_test = unittest.make(_sanitize_repository_url_test)
first_env_from_environ_test = unittest.make(_first_env_from_environ_test)
first_env_ctx_test = unittest.make(_first_env_ctx_test)
local_git_metadata_fills_empty_fields_test = unittest.make(_local_git_metadata_fills_empty_fields_test)
local_git_metadata_preserves_existing_fields_test = unittest.make(_local_git_metadata_preserves_existing_fields_test)
local_git_metadata_detached_head_has_no_branch_test = unittest.make(_local_git_metadata_detached_head_has_no_branch_test)
required_git_metadata_missing_fields_test = unittest.make(_required_git_metadata_missing_fields_test)
apply_dd_git_overrides_test = unittest.make(_apply_dd_git_overrides_test)
set_context_tag_from_env_test = unittest.make(_set_context_tag_from_env_test)
collect_env_from_environ_provider_mapping_test = unittest.make(_collect_env_from_environ_provider_mapping_test)
collect_env_from_environ_empty_test = unittest.make(_collect_env_from_environ_empty_test)
collect_env_ctx_wrapper_test = unittest.make(_collect_env_ctx_wrapper_test)
collect_env_ctx_git_fallback_test = unittest.make(_collect_env_ctx_git_fallback_test)
load_github_event_payload_ctx_test = unittest.make(_load_github_event_payload_ctx_test)
apply_github_event_payload_defensive_test = unittest.make(_apply_github_event_payload_defensive_test)
sync_environment_keys_allowlist_test = unittest.make(_sync_environment_keys_allowlist_test)
read_abs_file_command_escaping_test = unittest.make(_read_abs_file_command_escaping_test)
parse_go_module_path_test = unittest.make(_parse_go_module_path_test)
runtime_module_path_from_environ_test = unittest.make(_runtime_module_path_from_environ_test)
nonreproducible_repository_metadata_test = unittest.make(_nonreproducible_repository_metadata_test)
dirname_test = unittest.make(_dirname_test)
normalize_out_dir_or_fail_test = unittest.make(_normalize_out_dir_or_fail_test)
collect_known_tests_modules_defensive_shape_test = unittest.make(_collect_known_tests_modules_defensive_shape_test)
collect_test_management_modules_defensive_shape_test = unittest.make(_collect_test_management_modules_defensive_shape_test)
test_management_response_id_canonicalization_test = unittest.make(_test_management_response_id_canonicalization_test)
known_tests_pages_merge_test = unittest.make(_known_tests_pages_merge_test)
collect_flaky_tests_modules_defensive_shape_test = unittest.make(_collect_flaky_tests_modules_defensive_shape_test)
export_bzl_manifest_path_test = unittest.make(_export_bzl_manifest_path_test)
export_bzl_escaping_test = unittest.make(_export_bzl_escaping_test)
fnv1a_symbol_distinguishes_common_symbols_test = unittest.make(_fnv1a_symbol_distinguishes_common_symbols_test)
go_settings_drop_what_mini_ignores_test = unittest.make(_go_settings_drop_what_mini_ignores_test)
go_settings_attempt_to_fix_count_test = unittest.make(_go_settings_attempt_to_fix_count_test)
go_settings_without_attributes_test = unittest.make(_go_settings_without_attributes_test)
example_stub_includes_manifest_in_files_test = unittest.make(_example_stub_includes_manifest_in_files_test)
example_stub_manifest_content_matches_sync_contract_test = unittest.make(_example_stub_manifest_content_matches_sync_contract_test)
example_stub_context_contains_doctor_metadata_test = unittest.make(_example_stub_context_contains_doctor_metadata_test)
example_stub_service_keys_targets_test = unittest.make(_example_stub_service_keys_targets_test)
example_stub_module_targets_test = unittest.make(_example_stub_module_targets_test)
example_stub_custom_out_dir_test = unittest.make(_example_stub_custom_out_dir_test)
example_stub_export_string_escaping_test = unittest.make(_example_stub_export_string_escaping_test)
example_stub_export_manifest_path_test = unittest.make(_example_stub_export_manifest_path_test)
example_stub_telemetry_facts_service_name_test = unittest.make(_example_stub_telemetry_facts_service_name_test)
http_execute_timeout_seconds_test = unittest.make(_http_execute_timeout_seconds_test)
parse_curl_time_ms_test = unittest.make(_parse_curl_time_ms_test)
telemetry_facts_document_test = unittest.make(_telemetry_facts_document_test)
build_context_tags_test = unittest.make(_build_context_tags_test)
settings_response_tags_test = unittest.make(_settings_response_tags_test)
sync_success_metric_tags_parity_test = unittest.make(_sync_success_metric_tags_parity_test)
telemetry_response_counts_test = unittest.make(_telemetry_response_counts_test)
count_flaky_tests_response_tests_test = unittest.make(_count_flaky_tests_response_tests_test)
split_flaky_tests_by_module_test = unittest.make(_split_flaky_tests_by_module_test)
module_label_map_flaky_modules_test = unittest.make(_module_label_map_flaky_modules_test)
go_module_group_members_test = unittest.make(_go_module_group_members_test)
go_grouped_payload_split_test = unittest.make(_go_grouped_payload_split_test)
render_module_runfiles_bzl_respects_manifest_root_test = unittest.make(_render_module_runfiles_bzl_respects_manifest_root_test)
render_module_runfiles_bzl_escaping_test = unittest.make(_render_module_runfiles_bzl_escaping_test)
partition_unix_headers_test = unittest.make(_partition_unix_headers_test)
partition_unix_headers_without_api_key_test = unittest.make(_partition_unix_headers_without_api_key_test)
record_sync_extension_repo_owner_success_test = unittest.make(_record_sync_extension_repo_owner_success_test)
decode_json_object_valid_test = unittest.make(_decode_json_object_valid_test)
decode_json_object_empty_failure_test = analysistest.make(
    _decode_json_object_empty_failure_test_impl,
    expect_failure = True,
)
dd_site_invalid_failure_test = analysistest.make(
    _dd_site_invalid_failure_test_impl,
    expect_failure = True,
)
read_abs_file_command_control_chars_failure_test = analysistest.make(
    _read_abs_file_command_control_chars_failure_test_impl,
    expect_failure = True,
)
normalize_out_dir_empty_failure_test = analysistest.make(
    _normalize_out_dir_empty_failure_test_impl,
    expect_failure = True,
)
normalize_out_dir_absolute_failure_test = analysistest.make(
    _normalize_out_dir_absolute_failure_test_impl,
    expect_failure = True,
)
normalize_out_dir_traversal_failure_test = analysistest.make(
    _normalize_out_dir_traversal_failure_test_impl,
    expect_failure = True,
)
normalize_out_dir_windows_drive_failure_test = analysistest.make(
    _normalize_out_dir_windows_drive_failure_test_impl,
    expect_failure = True,
)
normalize_out_dir_control_chars_failure_test = analysistest.make(
    _normalize_out_dir_control_chars_failure_test_impl,
    expect_failure = True,
)
decode_json_object_non_json_failure_test = analysistest.make(
    _decode_json_object_non_json_failure_test_impl,
    expect_failure = True,
)
decode_json_object_array_failure_test = analysistest.make(
    _decode_json_object_array_failure_test_impl,
    expect_failure = True,
)
decode_json_object_malformed_object_failure_test = analysistest.make(
    _decode_json_object_malformed_object_failure_test_impl,
    expect_failure = True,
)
decode_json_object_malformed_array_failure_test = analysistest.make(
    _decode_json_object_malformed_array_failure_test_impl,
    expect_failure = True,
)
record_sync_extension_repo_owner_duplicate_failure_test = analysistest.make(
    _record_sync_extension_repo_owner_duplicate_failure_test_impl,
    expect_failure = True,
)
