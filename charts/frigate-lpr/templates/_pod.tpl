{{/*
Shared pod-spec fragments for the app workloads (monolith / web / ingest /
migrate / retention). Keeps image, env wiring, volumes and security identical.
*/}}

{{/* envFrom: the non-secret ConfigMap + the app Secret. */}}
{{- define "frigate-lpr.envFrom" -}}
- configMapRef:
    name: {{ include "frigate-lpr.fullname" . }}
- secretRef:
    name: {{ include "frigate-lpr.secretName" . }}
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
{{- end }}

{{/* VolumeMounts matching the volumes above. */}}
{{- define "frigate-lpr.volumeMounts" -}}
- name: data
  mountPath: /data
- name: tmp
  mountPath: /tmp
{{- end }}

{{/* Image pull secrets block. */}}
{{- define "frigate-lpr.imagePullSecrets" -}}
{{- with .Values.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}
