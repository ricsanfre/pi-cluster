# Builds the Tempo mixin dashboards. Same shape as
# kubernetes/platform/kube-prometheus-stack/k3s-mixins/build/Dockerfile: everything is generated
# inside the image from the pin, and the final stage is `scratch` so `docker build --output`
# only carries the artifacts back.
FROM golang:1.27.4-alpine AS build

WORKDIR /build

COPY src/ .

RUN apk add --no-cache git jq make

# Pinned on purpose: an unpinned jsonnet would let a new upstream release change the generated
# output, which the CI drift check would then report as a dashboard change nobody made.
RUN go install github.com/google/go-jsonnet/cmd/jsonnet@v0.22.0 \
 && go install github.com/jsonnet-bundler/jsonnet-bundler/cmd/jb@v0.6.0 \
 && go install github.com/brancz/gojsontoyaml@v0.1.0

ARG TEMPO_VERSION
RUN test -n "${TEMPO_VERSION}" || (echo "TEMPO_VERSION build-arg is required" >&2; exit 1)
RUN chmod +x generate.sh && ./generate.sh "${TEMPO_VERSION}"

FROM scratch AS artifacts
COPY --from=build /out /
