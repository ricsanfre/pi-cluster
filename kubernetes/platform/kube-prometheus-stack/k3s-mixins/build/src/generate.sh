#!/bin/sh

set -e # Exit on any error
set -u # Treat unset variables as an error

# Define paths
MIXINS_DIR="./templates"

# Do NOT escape {{ }} in the generated rules.
#
# The kube-prometheus-stack chart escapes them because its rules are embedded in
# Helm templates; these files are applied directly by Flux/Kustomize, so the
# escaping survives into the PrometheusRule and Prometheus then renders the
# literal "{{ $labels.instance }}" instead of the label value (the rules kustomization
# disables Flux post-build substitution instead).

# Clean the templates directory
echo "Cleaning templates directory..."
rm -rf ${MIXINS_DIR}/*
echo "Templates directory cleaned."

# Convert Jsonnet to YAML
echo "Converting Jsonnet to YAML..."
jsonnet main.jsonnet -J vendor -m ${MIXINS_DIR} | xargs -I{} sh -c 'cat {} | gojsontoyaml > {}.yaml' -- {}
echo "Jsonnet conversion completed."

# Remove all non-YAML files
echo "Removing non-YAML files..."
find ${MIXINS_DIR} -type f ! -name "*.yaml" -exec rm {} +
echo "Non-YAML files removed."

echo "Processing completed successfully!"
