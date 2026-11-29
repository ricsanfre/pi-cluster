.PHONY: tempo-mixins tempo-mixins-check clean

# TEMPO_VERSION comes from src/pin.env, which is also the file Renovate rewrites.
include src/pin.env

REPO_ROOT := $(shell git rev-parse --show-toplevel)
OUTPUTS := kubernetes/platform/tempo/app/components/monitoring/dashboards \
           kubernetes/platform/tempo/app/components/monitoring/rules

tempo-mixins:
	docker build --no-cache --build-arg TEMPO_VERSION=$(TEMPO_VERSION) \
		--target artifacts --output out .
	cp out/tempo-*.json ../dashboards/
	cp out/rules/tempo-*.yaml ../rules/

# Regenerate and fail if the committed dashboards differ from what the pin produces. This is the
# check upstream runs on its own compiled mixin (`make check` in operations/tempo-mixin).
tempo-mixins-check: tempo-mixins
	git -C $(REPO_ROOT) diff --exit-code -- $(OUTPUTS) || \
		(echo "\nGenerated output is stale: commit the regenerated files under components/monitoring/{dashboards,rules}." >&2; exit 1)

clean:
	rm -rf out
