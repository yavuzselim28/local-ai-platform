{{/* What every container here may do: nothing beyond its own process. */}}
{{- define "monitoring.locked" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities: {drop: [ALL]}
{{- end }}
