#!/usr/bin/env python3
"""GitOps pull reconciler for merged Krateo API-Builder RestDefinitions.

Closes the API-Builder "merge PR -> live Kubernetes kind" loop the Krateo-native way: an
in-cluster controller that reconciles DECLARED GIT STATE onto the cluster (NOT a push-CI
`kubectl apply`, which violates the platform's no-out-of-band-writes rule).

The frontend's KOG publish flow (kogPublish.ts) opens a PR against krateo-platformops/oas whose
merged layout is, per kind:

    apis/<kind>/restdefinition.yaml    a COMPLETE RestDefinition CR (ogen.krateo.io/v1alpha1).
                                       ALWAYS present.
    configmaps/<kind>-oas.yaml         a COMPLETE ConfigMap manifest (name: <kind>-oas, key
                                       openapi.yaml holding the OAS document). PASTE case only
                                       (URL-case RestDefinitions carry an http oasPath and ship
                                       no ConfigMap).

Both committed files are already-valid k8s manifests; this reconciler applies them AS-IS (never
synthesizes them). The paste-case RestDefinition's spec.oasPath is
`configmap://krateo-system/<kind>-oas/openapi.yaml`, so the ConfigMap MUST be applied to
TARGET_NAMESPACE with name `<kind>-oas`, and BEFORE the RestDefinition (oasgen-provider reads it).

Every RECONCILE_INTERVAL seconds:
  1. GET repos/{OAS_REPO}/contents/apis?ref={OAS_BRANCH}  -> the set of <kind> dirs.
     404 / empty -> no kinds declared (log, continue; not an error).
  2. For each <kind>: fetch apis/<kind>/restdefinition.yaml (+ configmaps/<kind>-oas.yaml if it
     exists), base64-decode, yaml.safe_load.
  3. Server-side apply (SSA, field_manager=krateo-oas-gitops, force): the ConfigMap FIRST (if
     present), then the RestDefinition. Both are pinned to TARGET_NAMESPACE and STAMPED with
       app.kubernetes.io/managed-by=krateo-oas-gitops
       app.kubernetes.io/part-of=krateo-api-builder
       krateo.io/oas-kind=<kind>
     SSA makes re-runs idempotent and does not fight oasgen-provider's status writes.
  4. PRUNE (if enabled): any managed-by=krateo-oas-gitops RestDefinition/ConfigMap in
     TARGET_NAMESPACE whose krateo.io/oas-kind is NOT in the repo's current <kind> set is DELETED
     (a merged PR that removed apis/<kind>/ retracts the kind). Objects WITHOUT our managed-by
     label are never touched.

Robustness: each reconcile is wrapped in try/except and one bad kind (bad YAML, RBAC-denied,
repo-unreachable) never stops the others or kills the loop. Structured JSON logs throughout.
"""
import base64
import json
import os
import sys
import time
import traceback

import requests
import yaml
from kubernetes import client, config
from kubernetes.client.rest import ApiException

# ---- config (env) --------------------------------------------------------------------------
GITHUB_API = os.environ.get("GITHUB_API", "https://api.github.com").rstrip("/")
OAS_REPO = os.environ.get("OAS_REPO", "krateo-platformops/oas")
OAS_BRANCH = os.environ.get("OAS_BRANCH", "main")
TARGET_NAMESPACE = os.environ.get("TARGET_NAMESPACE", "krateo-system")
INTERVAL_SECONDS = int(os.environ.get("INTERVAL_SECONDS", "60"))
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
PRUNE = os.environ.get("PRUNE", "true").strip().lower() in ("1", "true", "yes", "on")
HTTP_TIMEOUT = int(os.environ.get("HTTP_TIMEOUT_SECONDS", "30"))

# ---- RestDefinition GVK (oasgen-provider watches these) ------------------------------------
RD_GROUP = "ogen.krateo.io"
RD_VERSION = "v1alpha1"
RD_PLURAL = "restdefinitions"

FIELD_MANAGER = "krateo-oas-gitops"
MANAGED_BY = "krateo-oas-gitops"
PART_OF = "krateo-api-builder"
MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"
PART_OF_LABEL = "app.kubernetes.io/part-of"
OAS_KIND_LABEL = "krateo.io/oas-kind"
MANAGED_SELECTOR = f"{MANAGED_BY_LABEL}={MANAGED_BY}"

APPLY_CONTENT_TYPE = "application/apply-patch+yaml"


def log(event, **kw):
    """Single-line structured JSON log to stdout (flushed)."""
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event}
    rec.update(kw)
    print(json.dumps(rec, default=str), flush=True)


# ---- git repo access -----------------------------------------------------------------------
def _gh_headers():
    h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if GITHUB_TOKEN:
        h["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    return h


def _contents(path):
    """GET repos/{OAS_REPO}/contents/{path}?ref={OAS_BRANCH}. Returns the parsed JSON (a list for
    a directory, an object for a file), or None on 404. Raises for other HTTP errors."""
    url = f"{GITHUB_API}/repos/{OAS_REPO}/contents/{path}"
    resp = requests.get(url, headers=_gh_headers(), params={"ref": OAS_BRANCH}, timeout=HTTP_TIMEOUT)
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json()


def _decode_file(entry):
    """Decode a GitHub contents file object's base64 `content` to text. If the payload omitted the
    inline content (large files), fall back to the download_url."""
    if entry.get("encoding") == "base64" and entry.get("content"):
        return base64.b64decode(entry["content"]).decode("utf-8")
    dl = entry.get("download_url")
    if dl:
        r = requests.get(dl, headers=_gh_headers(), timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        return r.text
    raise ValueError("file entry has neither inline content nor download_url")


def list_kinds():
    """Return the sorted list of <kind> directory names under apis/. Empty (no dir / no subdirs)."""
    listing = _contents("apis")
    if not listing or not isinstance(listing, list):
        return []
    return sorted(e["name"] for e in listing if e.get("type") == "dir")


def fetch_kind_manifests(kind):
    """Fetch (configmap_manifest_or_None, restdefinition_manifest) for a kind. The RestDefinition is
    required; a missing/undecodable one raises. The ConfigMap is optional (URL-case kinds omit it)."""
    cm = None
    cm_entry = _contents(f"configmaps/{kind}-oas.yaml")
    if cm_entry and isinstance(cm_entry, dict):
        cm = yaml.safe_load(_decode_file(cm_entry))

    rd_entry = _contents(f"apis/{kind}/restdefinition.yaml")
    if not rd_entry or not isinstance(rd_entry, dict):
        raise FileNotFoundError(f"apis/{kind}/restdefinition.yaml missing")
    rd = yaml.safe_load(_decode_file(rd_entry))
    return cm, rd


# ---- manifest stamping ---------------------------------------------------------------------
def _stamp(manifest, kind):
    """Force namespace + our management labels onto a manifest (in place). Returns it."""
    manifest.setdefault("metadata", {})
    manifest["metadata"]["namespace"] = TARGET_NAMESPACE
    labels = manifest["metadata"].setdefault("labels", {})
    labels[MANAGED_BY_LABEL] = MANAGED_BY
    labels[PART_OF_LABEL] = PART_OF
    labels[OAS_KIND_LABEL] = kind
    return manifest


# ---- server-side apply ---------------------------------------------------------------------
def apply_configmap(core, manifest, kind):
    _stamp(manifest, kind)
    name = manifest["metadata"]["name"]
    core.patch_namespaced_config_map(
        name=name,
        namespace=TARGET_NAMESPACE,
        body=manifest,
        field_manager=FIELD_MANAGER,
        force=True,
        _content_type=APPLY_CONTENT_TYPE,
    )
    return name


def apply_restdefinition(custom, manifest, kind):
    _stamp(manifest, kind)
    name = manifest["metadata"]["name"]
    custom.patch_namespaced_custom_object(
        group=RD_GROUP,
        version=RD_VERSION,
        namespace=TARGET_NAMESPACE,
        plural=RD_PLURAL,
        name=name,
        body=manifest,
        field_manager=FIELD_MANAGER,
        force=True,
        _content_type=APPLY_CONTENT_TYPE,
    )
    return name


# ---- prune ---------------------------------------------------------------------------------
def _managed_oas_kind(labels):
    labels = labels or {}
    if labels.get(MANAGED_BY_LABEL) != MANAGED_BY:
        return None
    return labels.get(OAS_KIND_LABEL)


def prune(core, custom, live_kinds):
    """Delete managed RestDefinitions/ConfigMaps whose oas-kind is no longer declared in the repo.
    Only touches objects carrying our managed-by label. Returns the count deleted."""
    deleted = 0

    # RestDefinitions
    try:
        rds = custom.list_namespaced_custom_object(
            RD_GROUP, RD_VERSION, TARGET_NAMESPACE, RD_PLURAL, label_selector=MANAGED_SELECTOR
        ).get("items", [])
    except ApiException as e:
        log("prune.list_restdefinitions.error", status=e.status, reason=str(e.reason))
        rds = []
    for rd in rds:
        meta = rd.get("metadata", {})
        oas_kind = _managed_oas_kind(meta.get("labels"))
        if oas_kind is None or oas_kind in live_kinds:
            continue
        try:
            custom.delete_namespaced_custom_object(
                RD_GROUP, RD_VERSION, TARGET_NAMESPACE, RD_PLURAL, meta["name"]
            )
            deleted += 1
            log("pruned", type="restdefinition", name=meta["name"], oas_kind=oas_kind)
        except ApiException as e:
            log("prune.delete.error", type="restdefinition", name=meta.get("name"),
                status=e.status, reason=str(e.reason))

    # ConfigMaps
    try:
        cms = core.list_namespaced_config_map(
            TARGET_NAMESPACE, label_selector=MANAGED_SELECTOR
        ).items
    except ApiException as e:
        log("prune.list_configmaps.error", status=e.status, reason=str(e.reason))
        cms = []
    for cm in cms:
        labels = cm.metadata.labels or {}
        oas_kind = _managed_oas_kind(labels)
        if oas_kind is None or oas_kind in live_kinds:
            continue
        try:
            core.delete_namespaced_config_map(cm.metadata.name, TARGET_NAMESPACE)
            deleted += 1
            log("pruned", type="configmap", name=cm.metadata.name, oas_kind=oas_kind)
        except ApiException as e:
            log("prune.delete.error", type="configmap", name=cm.metadata.name,
                status=e.status, reason=str(e.reason))

    return deleted


# ---- one reconcile pass --------------------------------------------------------------------
def reconcile(core, custom):
    kinds = list_kinds()
    if not kinds:
        log("reconcile.no_kinds", repo=OAS_REPO, branch=OAS_BRANCH)

    applied, errors = 0, 0
    for kind in kinds:
        try:
            cm, rd = fetch_kind_manifests(kind)
            if cm is not None:
                cm_name = apply_configmap(core, cm, kind)
                log("applied", type="configmap", name=cm_name, oas_kind=kind)
            rd_name = apply_restdefinition(custom, rd, kind)
            log("applied", type="restdefinition", name=rd_name, oas_kind=kind)
            applied += 1
        except Exception as e:  # noqa: BLE001 -- one bad kind must not stop the rest
            errors += 1
            log("apply.error", oas_kind=kind, error=str(e)[:400],
                trace=traceback.format_exc(limit=2))

    pruned = 0
    # SAFETY: only prune when we actually observed >=1 kind this cycle. list_kinds() returns []
    # for BOTH a legitimately-empty repo AND a transient GitHub failure/404 — indistinguishable —
    # and pruning against an empty live-set would delete EVERY managed RestDefinition/ConfigMap.
    # So a zero-listing cycle never prunes: a real "last kind removed" simply lingers one deploy
    # (harmless, re-evaluated next time a kind is present), while a transient blip can't nuke the
    # estate. Removed-but-not-last kinds still prune normally (they're absent from a non-empty set).
    if PRUNE and kinds:
        try:
            pruned = prune(core, custom, set(kinds))
        except Exception as e:  # noqa: BLE001
            errors += 1
            log("prune.error", error=str(e)[:400], trace=traceback.format_exc(limit=2))

    log("reconcile.done", kinds=len(kinds), applied=applied, pruned=pruned,
        errors=errors, prune_enabled=PRUNE)


def run_forever():
    config.load_incluster_config()
    core = client.CoreV1Api()
    custom = client.CustomObjectsApi()
    log("started", repo=OAS_REPO, branch=OAS_BRANCH, target_namespace=TARGET_NAMESPACE,
        interval_seconds=INTERVAL_SECONDS, prune=PRUNE, github_api=GITHUB_API,
        token_present=bool(GITHUB_TOKEN))
    if not GITHUB_TOKEN:
        log("warn.no_token", msg="GITHUB_TOKEN unset; private repos will 404 as 'no kinds'")
    while True:
        try:
            reconcile(core, custom)
        except Exception as e:  # noqa: BLE001 -- NEVER let the loop die
            log("reconcile.fatal_caught", error=str(e)[:400],
                trace=traceback.format_exc(limit=3))
        time.sleep(INTERVAL_SECONDS)


if __name__ == "__main__":
    try:
        run_forever()
    except KeyboardInterrupt:
        log("stopped", reason="SIGINT")
        sys.exit(0)
