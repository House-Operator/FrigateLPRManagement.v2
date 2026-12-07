{{/*
Shared pod-spec fragments for the app workloads (monolith / web / ingest /
migrate / retention). Keeps image, env wiring, volumes and security identical.
*/}}

{{/* envFrom: the non-secret ConfigMap + the app Secret. */}}
{{- define "frigate-lpr.envFrom" -}}
- configMapRef:
    name: {{ include "frigate-lpr.fullname" . }}
{{- if ne .Values.secrets.delivery "files" }}
- secretRef:
    name: {{ include "frigate-lpr.secretName" . }}
{{- end }}
{{- end }}

{{/* Volumes: the snapshot/data PVC (or emptyDir when persistence off) + writable /tmp. */}}
{{- define "frigate-lpr.volumes" -}}
- name: data
  {{- if .Values.persistence.enabled }}
  persistentVolumeClaim:
    claimName: {{ .Values.persistence.existingClaim | default (printf "%s-snapshots" (include "frigate-lpr.fullname" .)) }}
  {{- else }}
  emptyDir: {}
  {{- end }}
- name: tmp
  emptyDir: {}
{{- if eq .Values.secrets.delivery "files" }}
- name: app-secrets
  secret:
    secretName: {{ include "frigate-lpr.secretName" . }}
    defaultMode: 0440 # group-readable via the pod fsGroup; not world-readable
{{- end }}
{{- end }}

{{/* VolumeMounts matching the volumes above. */}}
{{- define "frigate-lpr.volumeMounts" -}}
- name: data
  mountPath: /data
- name: tmp
  mountPath: /tmp
{{- if eq .Values.secrets.delivery "files" }}
- name: app-secrets
  mountPath: {{ .Values.secrets.mountPath }}
  readOnly: true
{{- end }}
{{- end }}

{{/* Image pull secrets block. */}}
{{- define "frigate-lpr.imagePullSecrets" -}}
{{- with .Values.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}
