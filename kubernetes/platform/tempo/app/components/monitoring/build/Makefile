.PHONY: tempo-mixins tempo-mixins-check clean

# TEMPO_VERSION comes from src/pin.env, which is also the file Renovate rewrites.
include src/pin.env

REPO_ROOT := $(shell git rev-parse --show-toplevel)
DASHBOARDS := kubernetes/platform/tempo/app/components/monitoring/dashboards

tempo-mixins:
	docker build --no-cache --build-arg TEMPO_VERSION=$(TEMPO_VERSION) \
		--target artifacts --output out .
	cp out/tempo-*.json ../dashboards/

# Regenerate and fail if the committed dashboards differ from what the pin produces. This is the
# check upstream runs on its own compiled mixin (`make check` in operations/tempo-mixin).
tempo-mixins-check: tempo-mixins
	git -C $(REPO_ROOT) diff --exit-code -- $(DASHBOARDS) || \
		(echo "\nDashboards are stale: commit the regenerated files from '$(DASHBOARDS)'." >&2; exit 1)

clean:
	rm -rf out
