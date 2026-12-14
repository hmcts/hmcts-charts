{{/* Raw-string include names in environment values survive the dependency's
     tpl ($val | quote) evaluation. Keep the logical environment independent. */}}
{{- define "opal.envSuffix" -}}
{{- (.Values.global | default dict).opalEnvSuffix | default "" -}}
{{- end -}}
