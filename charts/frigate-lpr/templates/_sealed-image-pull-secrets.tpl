{{/*
Image pull secrets rendered as SealedSecrets into the release namespace.

Shared helper: the same file ships in several charts; keep the copies identical.

Renders one SealedSecret of type kubernetes.io/dockerconfigjson per
`.Values.sealedImagePullSecrets` entry (`<Secret name>: <sealed .dockerconfigjson>`).
Strict scope, so no cluster-wide annotation: the sealed-secrets controller only unseals a
value under the name and in the namespace it was sealed for. Pipe the .dockerconfigjson into

  kubeseal --raw --scope strict --namespace <release namespace> --name <Secret name> \
    --from-file=/dev/stdin

and list the Secret name under `imagePullSecrets`.

Usage: {{ include "sealedImagePullSecrets" (dict "context" $ "labels" (include "<chart>.labels" $)) }}
*/}}
{{- define "sealedImagePullSecrets" -}}
{{- $secrets := .context.Values.sealedImagePullSecrets | default dict -}}
{{- if not (kindIs "map" $secrets) -}}
{{- fail "sealedImagePullSecrets must be a map of <Secret name>: <sealed .dockerconfigjson>" -}}
{{- end -}}
{{- $namespace := .context.Release.Namespace -}}
{{- range $name, $sealed := $secrets }}
---
apiVersion: bitnami.com/v1alpha1
kind: SealedSecret
metadata:
  name: {{ $name | quote }}
  namespace: {{ $namespace | quote }}
  {{- with $.labels }}
  labels:
    {{- . | nindent 4 }}
  {{- end }}
spec:
  encryptedData:
    .dockerconfigjson: {{ required (printf "sealedImagePullSecrets.%s: set the sealed .dockerconfigjson" $name) $sealed | quote }}
  template:
    metadata:
      name: {{ $name | quote }}
      namespace: {{ $namespace | quote }}
    type: kubernetes.io/dockerconfigjson
{{- end }}
{{- end -}}
