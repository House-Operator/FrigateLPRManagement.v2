{{/*
Expand the name of the chart.
*/}}
{{- define "frigate-lpr.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Fully qualified app name.
*/}}
{{- define "frigate-lpr.fullname" -}}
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

{{- define "frigate-lpr.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels.
*/}}
{{- define "frigate-lpr.labels" -}}
helm.sh/chart: {{ include "frigate-lpr.chart" . }}
{{ include "frigate-lpr.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: frigate-lpr
{{- end }}

{{/*
Selector labels (stable across upgrades — do NOT add version here).
*/}}
{{- define "frigate-lpr.selectorLabels" -}}
app.kubernetes.io/name: {{ include "frigate-lpr.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
ServiceAccount name.
*/}}
{{- define "frigate-lpr.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "frigate-lpr.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
The component that serves HTTP (and is targeted by the Service/HTTPRoute):
"monolith" in monolith topology, "web" in split.
*/}}
{{- define "frigate-lpr.servingComponent" -}}
{{- if eq .Values.topology "split" }}web{{- else }}monolith{{- end }}
{{- end }}

{{/*
Container image reference. A digest, when set, wins over the tag.
*/}}
{{- define "frigate-lpr.image" -}}
{{- $tag := .Values.image.tag | default .Chart.AppVersion -}}
{{- if .Values.image.digest -}}
{{- printf "%s@%s" .Values.image.repository .Values.image.digest -}}
{{- else -}}
{{- printf "%s:%s" .Values.image.repository $tag -}}
{{- end -}}
{{- end }}

{{/*
Name of the Secret the app reads its env from.
*/}}
{{- define "frigate-lpr.secretName" -}}
{{- if .Values.secrets.existingSecret -}}
{{- .Values.secrets.existingSecret -}}
{{- else -}}
{{- include "frigate-lpr.fullname" . -}}
{{- end -}}
{{- end }}

{{/*
WebAuthn rp_id: the served hostname (no scheme/port). Derived from the
HTTPRoute hostname unless explicitly overridden, so it can never drift from
where the app is reachable.
*/}}
{{- define "frigate-lpr.webauthnRpId" -}}
{{- .Values.webauthn.rpId | default .Values.httpRoute.hostname -}}
{{- end }}

{{/*
WebAuthn origin: full scheme+host. Derived as https://<route host> unless set.
*/}}
{{- define "frigate-lpr.webauthnOrigin" -}}
{{- if .Values.webauthn.origin -}}
{{- .Values.webauthn.origin -}}
{{- else -}}
{{- printf "https://%s" .Values.httpRoute.hostname -}}
{{- end -}}
{{- end }}

{{/*
Datastore service names (chart-native StatefulSet services).
*/}}
{{- define "frigate-lpr.postgresServiceName" -}}
{{- printf "%s-postgresql" (include "frigate-lpr.fullname" .) -}}
{{- end }}

{{- define "frigate-lpr.redisServiceName" -}}
{{- printf "%s-redis" (include "frigate-lpr.fullname" .) -}}
{{- end }}

{{/*
PostgreSQL host (bundled service or external).
*/}}
{{- define "frigate-lpr.postgresHost" -}}
{{- if .Values.postgresql.enabled -}}
{{- include "frigate-lpr.postgresServiceName" . -}}
{{- else -}}
{{- .Values.externalDatabase.host -}}
{{- end -}}
{{- end }}

{{- define "frigate-lpr.databaseUrl" -}}
{{- if .Values.postgresql.enabled -}}
{{- $h := include "frigate-lpr.postgresServiceName" . -}}
{{- printf "postgresql+asyncpg://%s:%s@%s:5432/%s" .Values.postgresql.auth.username .Values.postgresql.auth.password $h .Values.postgresql.auth.database -}}
{{- else -}}
{{- printf "postgresql+asyncpg://%s:%s@%s:%v/%s" .Values.externalDatabase.user .Values.externalDatabase.password .Values.externalDatabase.host (.Values.externalDatabase.port | int) .Values.externalDatabase.database -}}
{{- end -}}
{{- end }}

{{/*
Redis URL (bundled service or external).
*/}}
{{- define "frigate-lpr.redisUrl" -}}
{{- if .Values.redis.enabled -}}
{{- $h := include "frigate-lpr.redisServiceName" . -}}
{{- printf "redis://:%s@%s:6379/0" .Values.redis.auth.password $h -}}
{{- else -}}
{{- $pw := .Values.externalRedis.password -}}
{{- if $pw -}}
{{- printf "redis://:%s@%s:%v/%v" $pw .Values.externalRedis.host (.Values.externalRedis.port | int) (.Values.externalRedis.db | int) -}}
{{- else -}}
{{- printf "redis://%s:%v/%v" .Values.externalRedis.host (.Values.externalRedis.port | int) (.Values.externalRedis.db | int) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
Whether the standalone retention CronJob should be created.
null (default) => false: a workload with ENABLE_INGEST=true (the monolith, and
the split INGEST deployment) always runs the in-process APScheduler purge, so
the CronJob would double-run it. Only create it when explicitly enabled (e.g.
for a future ingest build that disables the in-process scheduler).
*/}}
{{- define "frigate-lpr.retentionCronEnabled" -}}
{{- $e := .Values.app.retention.cronJob.enabled -}}
{{- if kindIs "bool" $e -}}
{{- $e -}}
{{- else -}}
{{- false -}}
{{- end -}}
{{- end }}

{{/*
RUN_MIGRATIONS value for runtime pods: "false" when a hook Job owns migrations,
else "true" (pods migrate on start via the advisory-locked entrypoint).
*/}}
{{- define "frigate-lpr.runMigrations" -}}
{{- if .Values.migrations.runInHook -}}false{{- else -}}true{{- end -}}
{{- end }}
