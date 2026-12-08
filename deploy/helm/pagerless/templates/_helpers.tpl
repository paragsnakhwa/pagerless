{{/* Labels for one component. Triage finds the checkout pods by app.kubernetes.io/name. */}}
{{- define "pagerless.labels" -}}
app.kubernetes.io/name: {{ .name }}
app.kubernetes.io/part-of: pagerless
{{- end }}

{{- define "pagerless.selector" -}}
app.kubernetes.io/name: {{ .name }}
{{- end }}

{{/* Our own images run as `nobody`, with no privilege escalation and no capabilities. */}}
{{- define "pagerless.containerSecurity" -}}
securityContext:
  runAsNonRoot: true
  runAsUser: 65534
  allowPrivilegeEscalation: false
  capabilities:
    drop: ["ALL"]
{{- end }}

{{- define "pagerless.image" -}}
pagerless-{{ .name }}:{{ .root.Values.image.tag }}
{{- end }}

{{- define "pagerless.httpProbes" -}}
readinessProbe:
  httpGet: { path: {{ .path | default "/healthz" }}, port: {{ .port }} }
  periodSeconds: 5
  failureThreshold: 3
livenessProbe:
  httpGet: { path: {{ .path | default "/healthz" }}, port: {{ .port }} }
  initialDelaySeconds: {{ .delay | default 10 }}
  periodSeconds: 10
  failureThreshold: 3
{{- end }}

{{- define "pagerless.otelEnv" -}}
{{- if .Values.otelCollector.enabled }}
- name: OTEL_EXPORTER_OTLP_ENDPOINT
  value: http://otel-collector:4318
{{- end }}
{{- end }}
