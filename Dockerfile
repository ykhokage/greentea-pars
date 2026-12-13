FROM golang:1.26.8 AS build
WORKDIR /src
COPY go.mod ./
COPY cmd ./cmd
ENV CGO_ENABLED=0
RUN go test ./... \
 && GOEXPERIMENT=nogreenteagc go build -trimpath -o /bin/old ./cmd/server \
 && go build -trimpath -o /bin/green ./cmd/server \
 && GOEXPERIMENT=nogreenteagc go build -trimpath -o /bin/independent-old ./cmd/independent \
 && go build -trimpath -o /bin/independent-green ./cmd/independent \
 && go build -trimpath -o /bin/load ./cmd/load \
 && go build -trimpath -o /bin/diagnostic-observer ./cmd/diagnostic_observer

FROM debian:bookworm-slim
COPY --from=build /bin/old /bin/green /bin/independent-old /bin/independent-green /bin/load /bin/diagnostic-observer /usr/local/bin/
