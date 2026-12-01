{{/*
Expand the name of the chart.
*/}}
{{- define "krateo-oas-gitops.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "krateo-oas-gitops.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "krateo-oas-gitops.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
The reconciler-runtime name (ServiceAccount + Role + RoleBinding). MUST differ from the
chart fullname / helm release name: the CDC's rbacgen creates a Role/RoleBinding named after
the release (== fullname here) to grant the per-composition install-SA "*" over every kind the
chart renders (Deployment, ServiceAccount, Role, RoleBinding). If our own runtime RBAC reused
that name, our chart would overwrite rbacgen's objects and strip the install-SA's apps/deployments
grant — the composition then can't create/self-heal the reconciler Deployment. The `-reconciler`
suffix keeps the two disjoint. See memory: krateo-oas-gitops-reconciler.
*/}}
{{- define "krateo-oas-gitops.serviceAccountName" -}}
{{- default (printf "%s-reconciler" (include "krateo-oas-gitops.fullname" .)) .Values.serviceAccount.name }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "krateo-oas-gitops.labels" -}}
helm.sh/chart: {{ include "krateo-oas-gitops.chart" . }}
{{ include "krateo-oas-gitops.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: krateo-api-builder
{{- end }}

{{/*
Selector labels
*/}}
{{- define "krateo-oas-gitops.selectorLabels" -}}
app.kubernetes.io/name: {{ include "krateo-oas-gitops.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}
