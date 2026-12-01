# krateo-oas-gitops

In-cluster **GitOps pull reconciler** that turns merged Krateo **API-Builder RestDefinitions**
(committed to the git repo `krateo-platformops/oas`) into **live Kubernetes kinds** on the cluster.

This closes the API-Builder "merge PR → live kind" loop the **Krateo-native way** — a controller
reconciling declared git state — NOT a push-CI `kubectl apply` (which violates the platform's
no-out-of-band-writes rule).

```
frontend KOG publish → PR to krateo-platformops/oas → merge
    → krateo-oas-gitops (polls the repo) → applies RestDefinition (+ OAS ConfigMap) to the cluster
        → oasgen-provider generates the CRD + controller → the API kind materializes
```

## Repo layout it consumes
Per kind, the merged `krateo-oas` repo carries (exactly what `kogPublish.ts` commits):

```
apis/<kind>/restdefinition.yaml    a COMPLETE RestDefinition CR (ogen.krateo.io/v1alpha1). ALWAYS present.
configmaps/<kind>-oas.yaml         a COMPLETE ConfigMap (name <kind>-oas, key openapi.yaml holding the OAS).
                                   PASTE case only — URL-case RestDefinitions carry an http oasPath and
                                   ship no ConfigMap.
```

Both are already-valid k8s manifests; the reconciler applies them **AS-IS** (never synthesizes).
The paste-case `spec.oasPath` is `configmap://<targetNamespace>/<kind>-oas/openapi.yaml`, so the
ConfigMap is applied to `TARGET_NAMESPACE` **BEFORE** the RestDefinition (oasgen-provider reads it).

## What each reconcile does
1. Lists the `<kind>` dirs under `apis/` in `OAS_REPO@OAS_BRANCH` (404/empty → no kinds, not an error).
2. For each kind: fetches + base64-decodes `restdefinition.yaml` (+ `configmaps/<kind>-oas.yaml` if present).
3. **Server-side apply** (SSA, `field_manager=krateo-oas-gitops`, force): ConfigMap first, then the
   RestDefinition — both pinned to `TARGET_NAMESPACE` and stamped:
   `app.kubernetes.io/managed-by=krateo-oas-gitops`, `app.kubernetes.io/part-of=krateo-api-builder`,
   `krateo.io/oas-kind=<kind>`. SSA keeps re-runs idempotent and doesn't fight oasgen's status writes.
4. **Prune** (if `PRUNE=true`): any managed object whose `krateo.io/oas-kind` is no longer declared in
   the repo is deleted (a merged PR that removed `apis/<kind>/` retracts the kind). Objects without the
   `managed-by` label are never touched.

One bad kind (bad YAML / RBAC-denied / repo-unreachable) never stops the others or kills the loop.
Structured JSON logs throughout.

## Configuration (env)
| var | default | meaning |
|---|---|---|
| `GITHUB_API` | `https://api.github.com` | GitHub API base |
| `OAS_REPO` | `krateo-platformops/oas` | merged API-Builder repo |
| `OAS_BRANCH` | `main` | branch merged PRs land on |
| `TARGET_NAMESPACE` | `krateo-system` | namespace RestDefinitions + OAS ConfigMaps are applied to |
| `INTERVAL_SECONDS` | `60` | poll interval |
| `PRUNE` | `true` | delete retracted kinds |
| `GITHUB_TOKEN` | *(from Secret)* | read-only PAT (chart pulls it from `github-api-oas`) |

## Build
Image + Helm chart are published by CI on a bare-semver tag (`vX.Y.Z` for the image via
`release-image.yaml`; `X.Y.Z` for the chart via `release-oci.yaml`). No local docker push.

## Deploy
Shipped as a Krateo **installer component** (the CDC generates a CRD from `chart/values.schema.json`
and mints a `KrateoOasGitops` controller). It is NOT installed via `helm install` — the installer
wires it through `component-pins.yaml`.
