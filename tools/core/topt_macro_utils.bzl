# Unless explicitly stated otherwise all files in this repository are licensed under
# the Apache 2.0 License.
#
# This product includes software developed at Datadog
# (https://www.datadoghq.com/) Copyright 2025-Present Datadog, Inc.

"""Shared helpers for language-specific Test Optimization macros.

Maintainers:
- This is core-owned shared logic and must stay language-rule agnostic.
- Keep this file free from `rules_<lang>` imports; companion modules depend on
  core helpers, not the other way around.
"""

load(
    "//tools/core:common_utils.bzl",
    "LABEL_FRAGMENT_ALLOWED_CHARS",
    "fail_with_prefix",
    "sanitize_label_fragment",
    _is_dict = "is_dict",
    _is_list = "is_list",
    _is_string = "is_string",
)

is_dict = _is_dict
is_list = _is_list
is_string = _is_string

_WRAPPER_ONLY_ATTRS = [
    "args",
    "flaky",
    "local",
    "shard_count",
    "size",
    "tags",
    "timeout",
    "visibility",
]

# Since Bazel 9 a test action runs in the "test" exec group, which ignores the
# target's exec_compatible_with, so the public label needs both.
_SHARED_TEST_ATTRS = [
    "compatible_with",
    "exec_compatible_with",
    "exec_group_compatible_with",
    "restricted_to",
    "target_compatible_with",
    "testonly",
]

def is_select(value):
    """Return True when value is a configurable `select(...)` expression."""
    return type(value) == "select"

def service_mapping_entries(topt_data):
    """Extract service-shaped entries from an aggregator mapping.

    The multi-service export may contain helper/meta keys. A service entry is
    identified by a dict value that includes `repo_name`.

    Args:
      topt_data: Aggregator mapping exported by multi-service sync.

    Returns:
      Dict containing only service entries keyed by service selector.
    """
    entries = {}
    for key, value in topt_data.items():
        if is_dict(value) and value.get("repo_name"):
            entries[key] = value
    return entries

def normalize_user_data(user_data):
    """Normalize caller-provided `data` into a mutable list.

    Args:
      user_data: Value from macro `data` attribute (None/string/list/tuple).

    Returns:
      Mutable list of labels suitable for downstream augmentation.
    """
    if user_data == None:
        return []

    if is_select(user_data):
        return user_data

    # A single label can be passed as a string; keep it atomic.
    if is_string(user_data):
        return [user_data]
    if is_list(user_data):
        return list(user_data)
    fail_with_prefix("topt_macro_utils", "normalize_user_data: expected None, string, list, tuple, or select; got %s" % type(user_data))
    return []

def append_data_dependencies(user_data, extra_labels):
    """Append generated data labels while preserving `select(...)` configurability."""

    labels = list(extra_labels or [])
    normalized = normalize_user_data(user_data)
    if is_select(normalized):
        return normalized + labels
    out = list(normalized)
    out.extend(labels)
    return out

def append_list_attribute(user_value, extra_items):
    """Append extra items to a caller-provided list attribute, preserving `select(...)` configurability.

    Args:
      user_value: Value from a macro list attribute (None/string/list/tuple/select).
      extra_items: Items to append.

    Returns:
      Merged list (or select + list) containing both caller and extra items.
    """
    normalized = normalize_user_data(user_value)
    items = list(extra_items or [])
    if is_select(normalized):
        return normalized + items
    out = list(normalized)
    out.extend(items)
    return out

def split_test_wrapper_kwargs(kwargs):
    """Split macro kwargs between a hidden raw test and its public wrapper.

    The raw target keeps language-rule attrs plus Datadog env/data wiring. The
    wrapper receives only Bazel test attrs that belong on the public label, and
    the shared compatibility/testonly attrs that must stay visible on both.
    """
    wrapper_kwargs = {}
    raw_passthrough = {}

    for key in _WRAPPER_ONLY_ATTRS:
        if key in kwargs:
            wrapper_kwargs[key] = kwargs.pop(key)

    for key in _SHARED_TEST_ATTRS:
        if key in kwargs:
            value = kwargs.pop(key)
            wrapper_kwargs[key] = value
            raw_passthrough[key] = value

    return wrapper_kwargs, raw_passthrough

split_test_wrapper_kwargs_for_tests = split_test_wrapper_kwargs

def merge_user_env(user_env, required_env, macro_name = "dd_topt_macro"):
    """Merge caller env with required env keys, supporting `select(...)` values."""

    if required_env == None or not is_dict(required_env):
        fail_with_prefix("topt_macro_utils", "%s: required_env must be a dict" % macro_name)

    if user_env == None:
        base = {}
    elif is_dict(user_env) or is_select(user_env):
        base = user_env
    else:
        fail_with_prefix("topt_macro_utils", "%s: env must be None, dict, or select; got %s" % (macro_name, type(user_env)))

    # Required keys intentionally win over caller-provided values.
    return base | required_env

def merge_optional_env_defaults(user_env, default_env, macro_name = "dd_topt_macro"):
    """Merge optional env defaults without overriding caller-provided values.

    Args:
      user_env: Caller-provided env value (None/dict/select).
      default_env: Dict containing optional default env values.
      macro_name: Macro name included in validation error text.

    Returns:
      A dict/select preserving caller-provided values while adding only missing
      non-empty defaults.
    """
    if default_env == None or not is_dict(default_env):
        fail_with_prefix("topt_macro_utils", "%s: default_env must be a dict" % macro_name)

    filtered_defaults = {}
    for key, value in default_env.items():
        if value != None and value != "":
            filtered_defaults[key] = value

    if user_env == None:
        return filtered_defaults
    if is_dict(user_env):
        merged = dict(user_env)
        for key, value in filtered_defaults.items():
            if key not in merged:
                merged[key] = value
        return merged
    if is_select(user_env):
        return user_env

    fail_with_prefix("topt_macro_utils", "%s: env must be None, dict, or select; got %s" % (macro_name, type(user_env)))
    return {}

def build_module_labels(sync_repo_name, labels, macro_name = "dd_topt_macro"):
    """Build per-module filegroup labels from sanitized module fragments.

    Args:
      sync_repo_name: Name of the generated sync repository.
      labels: List/tuple of sanitized module label fragments.
      macro_name: Macro name included in validation error text.

    Returns:
      List of `@repo//:module_<label>` filegroup labels.
    """
    if labels == None:
        return []
    if not is_list(labels):
        fail_with_prefix("topt_macro_utils", "%s: selected service topt_data['labels'] must be a list or tuple" % macro_name)

    module_labels = []
    for lab in labels:
        if not is_string(lab):
            fail_with_prefix("topt_macro_utils", "%s: selected service topt_data['labels'] entries must be strings" % macro_name)
        if not lab:
            fail_with_prefix("topt_macro_utils", "%s: selected service topt_data['labels'] entries must be non-empty" % macro_name)
        for i in range(len(lab)):
            ch = lab[i]
            if ch not in LABEL_FRAGMENT_ALLOWED_CHARS:
                fail_with_prefix("topt_macro_utils", "%s: selected service topt_data['labels'] entries must be sanitized ([a-z0-9_]): '%s'" % (macro_name, lab))
        module_labels.append("@%s//:module_%s" % (sync_repo_name, lab))
    return module_labels

def _validate_explicit_label(value, field_name, macro_name):
    if not is_string(value) or not value:
        fail_with_prefix(
            "topt_macro_utils",
            "%s: selected service topt_data['%s'] must be a non-empty label string" %
            (macro_name, field_name),
        )
    return value

def resolve_files_label(topt_data, sync_repo_name, macro_name = "dd_topt_macro"):
    """Prefer a generated explicit files label, preserving static fallback."""
    explicit = topt_data.get("files_label")
    if explicit != None:
        return _validate_explicit_label(explicit, "files_label", macro_name)
    return "@%s//:test_optimization_files" % sync_repo_name

def resolve_manifest_label(topt_data, sync_repo_name, macro_name = "dd_topt_macro"):
    """Prefer a generated explicit manifest label, preserving static fallback."""
    explicit = topt_data.get("manifest_label")
    if explicit != None:
        return _validate_explicit_label(explicit, "manifest_label", macro_name)
    manifest_path = topt_data.get("manifest_path") or ".testoptimization/manifest.txt"
    return "@%s//:%s" % (sync_repo_name, manifest_path)

def resolve_module_labels(topt_data, sync_repo_name, macro_name = "dd_topt_macro"):
    """Prefer generated explicit module labels, preserving static fallback."""
    explicit = topt_data.get("module_labels")
    if explicit != None:
        if not is_list(explicit):
            fail_with_prefix(
                "topt_macro_utils",
                "%s: selected service topt_data['module_labels'] must be a list or tuple" %
                macro_name,
            )
        return [
            _validate_explicit_label(label, "module_labels", macro_name)
            for label in explicit
        ]
    return build_module_labels(sync_repo_name, topt_data.get("labels"), macro_name = macro_name)

def resolve_module_group_names(topt_data, module_labels, macro_name = "dd_topt_macro"):
    """Return optional logical names for explicitly namespaced module labels."""
    explicit = topt_data.get("module_group_names")
    if explicit == None:
        return []
    if not is_list(explicit):
        fail_with_prefix(
            "topt_macro_utils",
            "%s: selected service topt_data['module_group_names'] must be a list or tuple" %
            macro_name,
        )
    if len(explicit) != len(module_labels):
        fail_with_prefix(
            "topt_macro_utils",
            (
                "%s: selected service topt_data['module_group_names'] must contain " +
                "one entry per module_labels entry"
            ) % macro_name,
        )
    names = []
    for name in explicit:
        if not is_string(name) or not name.startswith("module_"):
            fail_with_prefix(
                "topt_macro_utils",
                (
                    "%s: selected service topt_data['module_group_names'] entries " +
                    "must be non-empty strings beginning with 'module_'"
                ) % macro_name,
            )
        names.append(name)
    return names

def select_service_entry_or_fail(topt_data, topt_service, macro_name = "dd_topt_macro"):
    """Select single-service payload data from single or aggregated exports.

    Args:
      topt_data: Exported single-service dict or multi-service mapping.
      topt_service: Optional selected service key for aggregator mappings.
      macro_name: Macro name included in validation error text.

    Returns:
      The selected single-service `topt_data` entry.
    """
    if topt_data == None or not is_dict(topt_data):
        fail_with_prefix("topt_macro_utils", "%s: topt_data is required and must be the dict from @<repo>//:export.bzl (single-service) or the aggregator mapping" % macro_name)

    if topt_data.get("repo_name"):
        return topt_data

    service_entries = service_mapping_entries(topt_data)
    if not service_entries:
        fail_with_prefix("topt_macro_utils", "%s: topt_data mapping did not contain any service entries" % macro_name)
    selected_key = resolve_topt_service_key(service_entries, topt_service, macro_name = macro_name)
    return service_entries[selected_key]

def resolve_topt_service_key(service_entries, topt_service, macro_name = "dd_topt_macro"):
    """Resolve a requested service key within a multi-service mapping.

    Args:
      service_entries: Filtered mapping of service key to exported topt_data.
      topt_service: Optional user-selected service key.
      macro_name: Macro name used to render actionable failure messages.

    Returns:
      Resolved service key (exact match or sanitized fallback).
    """
    keys = sorted(service_entries.keys())
    if topt_service == None:
        if len(keys) == 1:
            return keys[0]
        fail_with_prefix("topt_macro_utils", "%s: topt_data looks like a multi-service mapping; please pass topt_service (one of: %s)" % (macro_name, ", ".join(keys)))

    if service_entries.get(topt_service) != None:
        return topt_service

    sanitized = sanitize_label_fragment(topt_service)
    if service_entries.get(sanitized) != None:
        return sanitized

    fail_with_prefix("topt_macro_utils", "%s: topt_service '%s' not found. Available: %s" % (macro_name, topt_service, ", ".join(keys)))
    return ""
