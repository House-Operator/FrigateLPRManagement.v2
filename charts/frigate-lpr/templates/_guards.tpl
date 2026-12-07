{{/*
Render-time guards. Included once from configmap.yaml (which always renders).
Each `fail` aborts `helm template`/`install` with an actionable message.
*/}}
{{- define "frigate-lpr.guards" -}}

{{- /* 1. topology must be a known value */ -}}
{{- if not (or (eq .Values.topology "monolith") (eq .Values.topology "split")) -}}
{{- fail (printf "frigate-lpr: topology must be \"monolith\" or \"split\", got %q" .Values.topology) -}}
{{- end -}}

{{- /* 2. split REQUIRES a ReadWriteMany snapshot volume */ -}}
{{- if and (eq .Values.topology "split") .Values.persistence.enabled (not .Values.persistence.existingClaim) -}}
{{- if ne .Values.persistence.accessMode "ReadWriteMany" -}}
{{- fail "frigate-lpr: topology=split needs persistence.accessMode=ReadWriteMany (ingest writes snapshots, web pods read them, and they may land on different nodes). Provide an RWX StorageClass (NFS/CephFS/Longhorn) or use topology=monolith." -}}
{{- end -}}
{{- end -}}

{{- /* 3. must have exactly one secret source */ -}}
{{- if and (not .Values.secrets.create) (not .Values.secrets.existingSecret) -}}
{{- fail "frigate-lpr: set secrets.create=true (chart renders the Secret) OR secrets.existingSecret=<name> (you provide it)." -}}
{{- end -}}

{{- /* 3b. delivery mode */ -}}
{{- if not (or (eq .Values.secrets.delivery "env") (eq .Values.secrets.delivery "files")) -}}
{{- fail (printf "frigate-lpr: secrets.delivery must be \"env\" or \"files\", got %q" .Values.secrets.delivery) -}}
{{- end -}}
{{- if and (eq .Values.secrets.delivery "files") (not (hasPrefix "/" .Values.secrets.mountPath)) -}}
{{- fail "frigate-lpr: secrets.mountPath must be an absolute path." -}}
{{- end -}}

{{- /* 4. when the chart renders the Secret, the required app secrets must be present */ -}}
{{- if .Values.secrets.create -}}
{{- if not .Values.secrets.secretKey -}}
{{- fail "frigate-lpr: secrets.secretKey is required (>=32 bytes). Generate: python -c \"import secrets; print(secrets.token_urlsafe(48))\"" -}}
{{- end -}}
{{- if not .Values.secrets.encryptionKey -}}
{{- fail "frigate-lpr: secrets.encryptionKey is required (Fernet key). Generate: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\"" -}}
{{- end -}}
{{- end -}}

{{- /* 5. bundled datastores need their password set (single source for subchart + app URL).
     Skip when an existingSecret is provided — the secret supplies the password at runtime. */ -}}
{{- if .Values.postgresql.enabled -}}
{{- if and (not .Values.postgresql.auth.password) (not .Values.postgresql.auth.existingSecret) (not .Values.secrets.existingSecret) -}}
{{- fail "frigate-lpr: postgresql.auth.password is required when postgresql.enabled and no postgresql.auth.existingSecret / secrets.existingSecret is set." -}}
{{- end -}}
{{- else -}}
{{- if not .Values.externalDatabase.host -}}
{{- fail "frigate-lpr: externalDatabase.host is required when postgresql.enabled=false." -}}
{{- end -}}
{{- end -}}
{{- if .Values.redis.enabled -}}
{{- if and (not .Values.redis.auth.password) (not .Values.redis.auth.existingSecret) (not .Values.secrets.existingSecret) -}}
{{- fail "frigate-lpr: redis.auth.password is required when redis.enabled and no redis.auth.existingSecret / secrets.existingSecret is set." -}}
{{- end -}}
{{- else -}}
{{- if not .Values.externalRedis.host -}}
{{- fail "frigate-lpr: externalRedis.host is required when redis.enabled=false." -}}
{{- end -}}
{{- end -}}

{{- /* 6. webauthn rp_id must be derivable */ -}}
{{- if and (not .Values.webauthn.rpId) (not .Values.httpRoute.hostname) -}}
{{- fail "frigate-lpr: set httpRoute.hostname (webauthn.rpId/origin derive from it) or webauthn.rpId explicitly." -}}
{{- end -}}

{{- /* 7. an enabled HTTPRoute needs at least one parentRef Gateway name */ -}}
{{- if .Values.httpRoute.enabled -}}
{{- $hasParent := false -}}
{{- range .Values.httpRoute.parentRefs -}}
{{- if .name -}}{{- $hasParent = true -}}{{- end -}}
{{- end -}}
{{- if not $hasParent -}}
{{- fail "frigate-lpr: httpRoute.enabled requires at least one httpRoute.parentRefs entry with a Gateway name." -}}
{{- end -}}
{{- end -}}

{{- /* 7b. a source checkout carries a placeholder appVersion: no image to default to */ -}}
{{- if and (eq .Chart.AppVersion "0.0.0-dev") (not .Values.image.tag) (not .Values.image.digest) -}}
{{- fail "frigate-lpr: this chart is an unreleased checkout (version 0.0.0-dev) — set image.tag (or image.digest), or install a released chart from oci://ghcr.io/house-operator/charts." -}}
{{- end -}}

{{- /* 8. an enabled HTTPRoute needs a hostname (also the WebAuthn rp_id) */ -}}
{{- if and .Values.httpRoute.enabled (not .Values.httpRoute.hostname) -}}
{{- fail "frigate-lpr: httpRoute.hostname is required when httpRoute.enabled (the public hostname; it is also the WebAuthn rp_id)." -}}
{{- end -}}

{{- /* 9. the ServiceMonitor scrapes /metrics with a bearer token */ -}}
{{- if and .Values.serviceMonitor.enabled (not .Values.secrets.metricsToken) (not .Values.secrets.existingSecret) -}}
{{- fail "frigate-lpr: serviceMonitor.enabled needs secrets.metricsToken (or an existingSecret containing METRICS_TOKEN) — /metrics is disabled without a token." -}}
{{- end -}}

{{- end -}}
